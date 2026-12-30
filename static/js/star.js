const canvas = document.getElementById("canvas");
const ctx = canvas.getContext("2d");

function resize() {
    canvas.width = window.innerWidth;
    canvas.height = window.innerHeight;
}

window.addEventListener("resize", resize);
resize();

/* ================== ФИЗИКА ================== */

const GRAVITY = 0.25;
const FRICTION = 0.999;
const AIR_FORCE = 20;
const ITERATIONS = 6;
const MIN_INTERACTIONS_BEFORE_BREAK = 100;

let breakIndexSaved = null;
let restoreProgress = 0;
let isRestoring = false;

/* Точка (Verlet) */
class Point {
    constructor(x, y, pinned = false) {
        this.x = x;
        this.y = y;
        this.oldx = x;
        this.oldy = y;
        this.pinned = pinned;
    }

    update() {
        if (this.pinned) return;

        const vx = (this.x - this.oldx) * FRICTION;
        const vy = (this.y - this.oldy) * FRICTION;

        this.oldx = this.x;
        this.oldy = this.y;

        this.x += vx;
        this.y += vy + GRAVITY;
    }

    applyForce(fx, fy) {
        this.x += fx;
        this.y += fy;
    }
}

/* Сегмент (constraint) */
class Stick {
    constructor(p0, p1, length) {
        this.p0 = p0;
        this.p1 = p1;
        this.length = length;
    }

    update() {
        const dx = this.p1.x - this.p0.x;
        const dy = this.p1.y - this.p0.y;
        const dist = Math.sqrt(dx * dx + dy * dy);
        const diff = (this.length - dist) / dist * 0.5;

        const offsetX = dx * diff;
        const offsetY = dy * diff;

        if (!this.p0.pinned) {
            this.p0.x -= offsetX;
            this.p0.y -= offsetY;
        }
        if (!this.p1.pinned) {
            this.p1.x += offsetX;
            this.p1.y += offsetY;
        }
    }
}

/* ================== НИТКА ================== */

const points = [];
const sticks = [];

const segments = 5 + Math.round(LENGTH * 15);
const segmentLength = 10 + Math.round(LENGTH * 25);
const startX = canvas.width * POSITION;
const startY = 0;

for (let i = 0; i <= segments; i++) {
    points.push(new Point(
        startX,
        startY + i * segmentLength,
        i === 0
    ));
    if (i > 0) {
        sticks.push(new Stick(
            points[i - 1],
            points[i],
            segmentLength
        ));
    }
}

const starPoint = points[points.length - 1];

/* ================== ФИГУРА ================== */

// IMAGE — параметр ссылки оверлея (routers/web/overlays.py): "star" | "ball" | "heart"
// или uuid своей картинки канала. Свою картинку сервер уже проверил (владелец канала,
// флаг «Подписан») — здесь остаётся загрузить файл.
const IS_CUSTOM_IMAGE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(IMAGE);

// Кадры своей картинки ({frames, durations (мс), total}) или null, пока файл не
// загружен / не удался — тогда рисуется встроенная фигура (дефолтная звёздочка).
let sprite = null;
let spriteStartedAt = 0;
// Диагностика для front-тестов: прод-код читает только sprite (тесты ждут флаг после сбоя загрузки).
let spriteFailed = false;

async function decodeSprite(data) {
    // Анимированный WebP декодируем целиком через ImageDecoder (WebCodecs):
    // drawImage(<img>) рисует только первый кадр.
    const decoder = new ImageDecoder({data, type: "image/webp"});
    const frames = [];
    try {
        await decoder.tracks.ready;
        const track = decoder.tracks.selectedTrack;
        if (!track || !track.frameCount) throw new Error("no frames");
        const durations = [];
        for (let i = 0; i < track.frameCount; i++) {
            const {image} = await decoder.decode({frameIndex: i});
            // duration — в микросекундах; у статичного файла не задана.
            durations.push((image.duration || 100000) / 1000);
            try {
                // VideoFrame закрываем сразу — кадр переносим в ImageBitmap.
                frames.push(await createImageBitmap(image));
            } finally {
                image.close();
            }
        }
        return {frames, durations, total: durations.reduce((sum, d) => sum + d, 0)};
    } catch (error) {
        frames.forEach((frame) => frame.close()); // сбой декода — готовые кадры не нужны
        throw error;
    } finally {
        decoder.close();
    }
}

// Статичный первый кадр из уже скачанных байт (второй запрос за файлом не нужен).
async function loadStaticSprite(data) {
    const frame = await createImageBitmap(new Blob([data], {type: "image/webp"}));
    return {frames: [frame], durations: [0], total: 0};
}

async function loadSprite() {
    const response = await fetch("/files/star-images/" + IMAGE);
    if (!response.ok) throw new Error("HTTP " + response.status);
    const data = await response.arrayBuffer();
    let loaded = null;
    if (typeof ImageDecoder !== "undefined") {
        try {
            // Копия: декодер мог бы отсоединить буфер, а он ещё нужен статичному фолбэку.
            loaded = await decodeSprite(data.slice(0));
        } catch (e) {
            // Нет WebCodecs или декод не удался — статичный первый кадр.
        }
    }
    sprite = loaded || await loadStaticSprite(data);
    spriteStartedAt = performance.now();
}

if (IS_CUSTOM_IMAGE) {
    loadSprite().catch(() => {
        sprite = null;
        spriteFailed = true;
    });
}

function spriteFrame(now) {
    if (sprite.total === 0) return sprite.frames[0];
    let t = (now - spriteStartedAt) % sprite.total;
    for (let i = 0; i < sprite.durations.length; i++) {
        t -= sprite.durations[i];
        if (t < 0) return sprite.frames[i];
    }
    return sprite.frames[sprite.frames.length - 1];
}

/* ====== РАЗРЫВ НИТКИ ====== */

let isBroken = false;
let interactionsBeforeBreak = 0;

function breakString() {
    if (isBroken) return;
    isBroken = true;

    const breakIndex = 1 + Math.floor(Math.random() * (sticks.length - 2));

    // удаляем сегмент
    sticks.splice(breakIndex, 1);

    // нижняя часть отрывается
    for (let i = breakIndex + 1; i < points.length; i++) {
        points[i].pinned = false;
    }

    // импульс вниз
    for (let i = breakIndex + 1; i < points.length; i++) {
        points[i].oldy -= Math.random() * 5 + 2;
    }

    // дополнительный импульс звезде
    starPoint.oldx -= (Math.random() - 0.5) * 10;
    starPoint.oldy -= Math.random() * 10;

    breakIndexSaved = breakIndex;

    setTimeout(() => {
        startRestore();
    }, 5000 + Math.random() * 1000);
}

function startRestore() {
    if (breakIndexSaved === null) return;

    const offsetY = -segmentLength * (points.length - breakIndexSaved);

    // Переносим всю нижнюю часть нитки над экран
    for (let i = breakIndexSaved + 1; i < points.length; i++) {
        const p = points[i];

        p.x = startX;
        p.y = startY + i * segmentLength + offsetY;

        // Обнуляем скорость
        p.oldx = p.x;
        p.oldy = p.y;
    }

    // Вставляем обратно порванный сегмент
    sticks.splice(
        breakIndexSaved,
        0,
        new Stick(
            points[breakIndexSaved],
            points[breakIndexSaved + 1],
            segmentLength
        )
    );

    isRestoring = true;
    restoreProgress = 0;
}

/* ================== ВЕТЕР ================== */

canvas.addEventListener("pointerdown", e => {
    const rect = canvas.getBoundingClientRect();
    const mx = e.clientX - rect.left;
    const my = e.clientY - rect.top;

    const dx = starPoint.x - mx;
    const dy = starPoint.y - my;
    const dist = Math.sqrt(dx * dx + dy * dy) || 1;

    const fx = (dx / dist) * AIR_FORCE;
    const fy = (dy / dist) * AIR_FORCE * 0.4;

    starPoint.applyForce(fx, fy);

    if (!isBroken && interactionsBeforeBreak > MIN_INTERACTIONS_BEFORE_BREAK && Math.random() < (BREAK_CHANCE / 100)) {
        breakString();
    } else {
        interactionsBeforeBreak += 1;
    }

    spawnParticles(2 + Math.random() * 5);
});

/* ================= HEAT ================= */

// Тихий репорт ачивки «Звезда с неба»: ниточку сорвал зритель (heat-клик),
// а не сам стример кликами в OBS. Секрет есть в URL только при chat_control
// (const из star.html) — без него репорт на бэке всё равно не прошёл бы.
function reportStarBreak() {
    if (typeof OVERLAY_SECRET === "undefined" || !OVERLAY_SECRET) return;
    fetch("/api/user/achievements/star-break", {
        method: "POST",
        headers: {"Content-Type": "application/json", "X-Overlay-Secret": OVERLAY_SECRET},
        body: JSON.stringify({channel_id: CHANNEL_ID})
    }).catch(() => {});
}

window.addEventListener("heat:message", (e) => {
    const data = e.detail;

    const x = data.x * window.innerWidth;
    const y = data.y * window.innerHeight;

    const rect = canvas.getBoundingClientRect();
    const mx = x - rect.left;
    const my = y - rect.top;

    const dx = starPoint.x - mx;
    const dy = starPoint.y - my;
    const dist = Math.sqrt(dx * dx + dy * dy) || 1;

    const fx = (dx / dist) * AIR_FORCE;
    const fy = (dy / dist) * AIR_FORCE * 0.4;

    starPoint.applyForce(fx, fy);

    if (!isBroken && interactionsBeforeBreak > MIN_INTERACTIONS_BEFORE_BREAK && Math.random() < (BREAK_CHANCE / 100)) {
        breakString();
        reportStarBreak();
    } else {
        interactionsBeforeBreak += 1;
    }

    spawnParticles(2 + Math.random() * 5);
});

/* ================= CHAT CONTROL ================= */

const BLOW_COMMANDS = ["!дуть", "!дунуть", "!подуть", "!фуф", "!шуш"];
const PUSH_COMMANDS = ["!толкнуть", "!толкать"];

window.addEventListener("chat:message", (e) => {
    const text = (e.detail.text || "").toLowerCase();

    if (BLOW_COMMANDS.some(cmd => text.startsWith(cmd))) {
        starPoint.applyForce(-AIR_FORCE * 0.5, 0);
        spawnParticles(2 + Math.random() * 3);
    } else if (PUSH_COMMANDS.some(cmd => text.startsWith(cmd))) {
        starPoint.applyForce(AIR_FORCE * 1.5, 0);
        spawnParticles(3 + Math.random() * 5);
    }
});

/* ================== Патиклы =================== */

const particles = [];

class Particle {
    constructor(x, y) {
        const angle = Math.random() * Math.PI * 2;
        const speed = Math.random() * 2 + 1;

        this.x = x;
        this.y = y;
        this.vx = Math.cos(angle) * speed;
        this.vy = Math.sin(angle) * speed;
        this.life = 1;
        this.size = Math.random() * 2 + 1;
    }

    update() {
        this.vx *= 0.98;
        this.vy *= 0.98;
        this.vy += 0.05;
        this.x += this.vx;
        this.y += this.vy;
        this.life -= 0.02;
    }

    draw() {
        ctx.fillStyle = hexToRgba(COLOR, this.life);
        ctx.beginPath();
        ctx.arc(this.x, this.y, this.size, 0, Math.PI * 2);
        ctx.fill();
    }
}

function hexToRgba(hex, alpha) {
    const r = parseInt(hex.slice(1, 3), 16);
    const g = parseInt(hex.slice(3, 5), 16);
    const b = parseInt(hex.slice(5, 7), 16);
    return `rgba(${r}, ${g}, ${b}, ${alpha})`;
}

function spawnParticles(count) {
    for (let i = 0; i < count; i++) {
        particles.push(new Particle(starPoint.x, starPoint.y));
    }
}

/* ================== РЕНДЕР ================== */

// Фигура центрирована на конце нити (starPoint) и повёрнута на угол последнего
// сегмента — качается вместе с ниточкой, а не висит всегда прямо.
function figureAngle() {
    const prev = points[points.length - 2];
    // Верх фигуры — локально (0, -1), после rotate(a) он смотрит в (sin a, -cos a).
    // Чтобы верх смотрел вдоль нити к точке подвеса (prev): a = atan2(prev.x - x, y - prev.y).
    return Math.atan2(prev.x - starPoint.x, starPoint.y - prev.y);
}

function beginFigure(x, y, angle) {
    ctx.save();
    ctx.translate(x, y);
    ctx.rotate(angle);
    ctx.beginPath();
}

function fillFigure() {
    ctx.fillStyle = COLOR;
    ctx.shadowColor = COLOR;
    ctx.shadowBlur = 15;
    ctx.fill();
    ctx.restore();
}

function drawStar(x, y, r, angle) {
    beginFigure(x, y, angle);
    for (let i = 0; i < 5; i++) {
        ctx.lineTo(
            Math.cos((18 + i * 72) * Math.PI / 180) * r,
            -Math.sin((18 + i * 72) * Math.PI / 180) * r
        );
        ctx.lineTo(
            Math.cos((54 + i * 72) * Math.PI / 180) * r * 0.5,
            -Math.sin((54 + i * 72) * Math.PI / 180) * r * 0.5
        );
    }
    ctx.closePath();
    fillFigure();
}

function drawBall(x, y, r, angle) {
    beginFigure(x, y, angle);
    ctx.arc(0, 0, r, 0, Math.PI * 2);
    fillFigure();
}

// Сердце вписано в квадрат 2r×2r вокруг центра: две дуги сверху, кончик снизу.
function drawHeart(x, y, r, angle) {
    beginFigure(x, y, angle);
    ctx.moveTo(0, r);
    ctx.bezierCurveTo(-0.35 * r, 0.65 * r, -r, 0.25 * r, -r, -0.3 * r);
    ctx.bezierCurveTo(-r, -0.95 * r, -0.25 * r, -1.05 * r, 0, -0.45 * r);
    ctx.bezierCurveTo(0.25 * r, -1.05 * r, r, -0.95 * r, r, -0.3 * r);
    ctx.bezierCurveTo(r, 0.25 * r, 0.35 * r, 0.65 * r, 0, r);
    ctx.closePath();
    fillFigure();
}

function drawSprite(x, y, angle, now) {
    const frame = spriteFrame(now);
    // Как у звезды: сторона фигуры — 2×SIZE, пропорции картинки сохраняются.
    const scale = Math.min((SIZE * 2) / frame.width, (SIZE * 2) / frame.height);
    const w = frame.width * scale;
    const h = frame.height * scale;
    ctx.save();
    ctx.translate(x, y);
    ctx.rotate(angle);
    ctx.shadowColor = COLOR;
    ctx.shadowBlur = 15;
    ctx.drawImage(frame, -w / 2, -h / 2, w, h);
    ctx.restore();
}

function drawFigure(now) {
    const angle = figureAngle();
    if (sprite) {
        drawSprite(starPoint.x, starPoint.y, angle, now);
    } else if (IMAGE === "ball") {
        drawBall(starPoint.x, starPoint.y, SIZE, angle);
    } else if (IMAGE === "heart") {
        drawHeart(starPoint.x, starPoint.y, SIZE, angle);
    } else {
        drawStar(starPoint.x, starPoint.y, SIZE, angle);
    }
}

function update() {
    ctx.clearRect(0, 0, canvas.width, canvas.height);

    for (const p of points) p.update();

    for (let i = 0; i < ITERATIONS; i++) {
        for (const s of sticks) s.update();
    }
    if (isRestoring) {
        const targetY = points[breakIndexSaved].y + segmentLength;

        const p = points[breakIndexSaved + 1];

        const dy = targetY - p.y;

        // Медленно опускаем нижнюю часть
        const move = Math.min(4, Math.abs(dy)) * Math.sign(dy);

        for (let i = breakIndexSaved + 1; i < points.length; i++) {
            points[i].y += move;
            points[i].oldy += move;
        }

        spawnParticles(1);

        if (Math.abs(dy) < 2) {
            isRestoring = false;
            isBroken = false;
            breakIndexSaved = null;
            interactionsBeforeBreak = 0;
        }
    }
    /* Ниточка */
    ctx.beginPath();
    ctx.strokeStyle = "#aaa";
    ctx.lineWidth = 2;

    for (let i = 0; i < sticks.length; i++) {
        const s = sticks[i];
        ctx.moveTo(s.p0.x, s.p0.y);
        ctx.lineTo(s.p1.x, s.p1.y);
    }
    ctx.stroke();

    /* Фигура на конце ниточки */
    drawFigure(performance.now());

    for (let i = particles.length - 1; i >= 0; i--) {
        const p = particles[i];
        p.update();
        p.draw();
        if (p.life <= 0) particles.splice(i, 1);
    }

    setTimeout(() => {
        requestAnimationFrame(update);
    }, 1000 / 60);
}

update();
