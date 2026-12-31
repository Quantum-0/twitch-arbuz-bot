/**
 * Логика секции Telegram-интеграции на /panel (вынесена из инлайн-скрипта
 * templates/panel/telegram.html).
 *
 * Загрузка/сохранение настроек, подключение/отключение чатов. Каждый блок
 * (стрим/клипы/стикеры) опционален: отсутствующие элементы просто пропускаются,
 * а не роняют всю инициализацию (так вёл себя старый инлайн-скрипт: TypeError
 * внутри try глотался, и остальные контролы оставались мёртвыми).
 *
 * Раздел клипов — платная функция (подписка Boosty): без неё сервер рендерит блок
 * с атрибутом `data-locked` (sectionLocked) — управление выключено, настройки раздела
 * в запрос не попадают, подключение чата и тест клипа недоступны; остаются
 * отключение чата и ссылка на историю загрузки.
 *
 * Тумблеры — q0ui-switch, радио и шаблоны — нативные элементы.
 *
 * Кнопки под постом о начале стрима и под сообщением об окончании — поля-списки
 * «Текст | ссылка»; они идут в запрос только кнопкой «Сохранить шаблоны и кнопки» и только
 * если поле меняли: тумблеры и радио не должны срываться из-за недописанного черновика списка.
 *
 * Тестовые события («Проверить в Telegram») — то же сообщение, что уйдёт в чат, но
 * по кнопке стримера: сначала форма сохраняется, затем событие отправляется, и строка
 * статуса ждёт результат доставки (GET /api/user/telegram/test_event).
 */

const TG_DEFAULT_TEMPLATE = "🔴 {streamer} начинает стрим!\n{title}\n{category}\n\n{link}";
// Дефолты шаблонов и списков повторяют Python (services/stream_notifications.py,
// services/stream_buttons.py) — свереняется unit-тестами: панель не должна показывать
// один текст, когда в Telegram уйдёт другой.
const TG_DEFAULT_OFFLINE_TEMPLATE = "Стрим {title} завершён.\nДлительность: {length}.";
const TG_DEFAULT_RESTART_TEMPLATE = "🟠 Стрим упал, но был перезапущен.";
// Кнопки под постами о стриме: правила те же, что в services/stream_buttons.py —
// панель показывает ошибку сразу, API отказывает тем же текстом.
const TG_DEFAULT_STREAM_BUTTONS = "Смотреть | {link}";
const TG_DEFAULT_OFFLINE_BUTTONS = "Канал | {link}";
const TG_BUTTONS_MAX = 8;
const TG_BUTTON_TEXT_LIMIT = 64;
const TG_BUTTON_URL_LIMIT = 255;
const TG_BUTTON_RAW_LIMIT = 4096;
const TG_BUTTON_SCHEMES = ["http://", "https://", "tg://"];
const TG_BUTTON_PLACEHOLDERS = ["streamer", "login", "title", "category", "link"];
const TG_PLACEHOLDER_RE = /\{([A-Za-z_][A-Za-z0-9_]*)\}/g;
const TG_LINE_BREAK_RE = /\r\n|\r|\n/;
// Края строки срезаются как trim(), плюс \x1c-\x1f и \x85 — Python считает их пробелами.
const TG_EDGE_RE = /^[\s\x1c-\x1f\x85]+|[\s\x1c-\x1f\x85]+$/g;
const TG_URL_WHITESPACE_RE = /[\s\x1c-\x1f\x85]/;
// Управляющие символы в тексте; в ссылке — ещё и форматные (BOM, невидимые пробелы).
const TG_TEXT_FORBIDDEN_RE = /[\p{Cc}\p{Cs}]/u;
const TG_URL_FORBIDDEN_RE = /[\p{Cc}\p{Cf}\p{Cs}]/u;
// http(s) — с непустым хостом, tg:// — с непустой целью: иначе Telegram не примет кнопку.
const TG_HTTP_URL_RE = /^https?:\/\/[^\s/?#]+/i;
const TG_TG_URL_RE = /^tg:\/\/[^\s/?#]/i;

// Поля-списки кнопок: под каким постом, в какую настройку уходят и что писать при пустом списке.
const TG_BUTTON_FIELDS = [
    { id: "tg-stream-buttons", setting: "stream_buttons", empty: "Пост выйдет без кнопок", fallback: TG_DEFAULT_STREAM_BUTTONS },
    { id: "tg-offline-buttons", setting: "stream_offline_buttons", empty: "Сообщение выйдет без кнопок", fallback: TG_DEFAULT_OFFLINE_BUTTONS },
];

// ── Тестовые события («Проверить в Telegram») ──────────────────────────────
// Строка статуса — одна на раздел; у стрима два события, показываем последнее отправленное.
const TG_TEST_ROWS = [
    { status: "tg-test-status-stream", row: "tg-stream-test-row", scope: "stream", kinds: ["stream_online", "stream_offline"] },
    { status: "tg-test-status-clip", row: "tg-clips-test-row", scope: "clips", kinds: ["clip"] },
];
const TG_TEST_ROW_BY_SCOPE = Object.fromEntries(TG_TEST_ROWS.map((spec) => [spec.scope, spec.row]));
// Что сделает тест «окончание» при выбранном поведении; при «Ничего не делать» кнопка не нужна.
const TG_TEST_OFFLINE_HINTS = {
    message: "«Тест: окончание» придёт в чат отдельным сообщением.",
    edit: "«Тест: окончание» заменит текст тестового поста о начале — сначала отправите его.",
    delete: "«Тест: окончание» удалит тестовый пост о начале — сначала отправите его.",
    keep: "При поведении «Ничего не делать» сообщение об окончании не отправляется.",
};
const TG_TEST_WHAT = { stream_online: "пост о начале стрима", stream_offline: "текст об окончании", clip: "клип" };
// Видео клипа загружается дольше текста: опрос статуса идёт до минуты.
const TG_TEST_POLL_INTERVAL_MS = 1500;
const TG_TEST_POLL_TIMEOUT_MS = 60000;
const testStatusTimers = new Map(); // id строки статуса → таймер опроса

// Значения полей кнопок на момент загрузки (id поля → показанное значение): пока поле не меняли,
// в запрос его не кладём.
const buttonsShown = new Map();

const byId = (id) => document.getElementById(id);

/** Раздел закрыт без подписки Boosty (сервер ставит атрибут `data-locked` на блок `tg-<scope>-block`). */
function sectionLocked(prefix) {
    return byId(`tg-${prefix}-block`)?.hasAttribute("data-locked") ?? false;
}

/** Название подключённого чата или статус «не подключён». */
function chatTitle(data, prefix) {
    return data[`${prefix}_chat_title`] || (data[`${prefix}_chat_id`] ? "подключён" : "не подключён");
}

/** Заполнить строку чата и кнопки подключения/отключения одной секции. */
function applyChatSection(prefix, data) {
    const chatLabel = byId(`tg-${prefix}-chat`);
    if (chatLabel) chatLabel.textContent = chatTitle(data, prefix);

    // В закрытом разделе чат не подключают и тесты не отправляют — даже если чат остался привязан.
    const locked = sectionLocked(prefix);
    const connectBtns = byId(`tg-${prefix}-connect-btns`);
    if (connectBtns) connectBtns.hidden = locked || Boolean(data[`${prefix}_chat_id`]);

    // Отключить чат можно и без подписки.
    const disconnectBtn = byId(`tg-${prefix}-disconnect-btn`);
    if (disconnectBtn) disconnectBtn.hidden = !data[`${prefix}_chat_id`];

    // Кнопки тестовых событий нужны только с подключённым чатом.
    const testRow = byId(TG_TEST_ROW_BY_SCOPE[prefix]);
    if (testRow) testRow.hidden = locked || !data[`${prefix}_chat_id`];
}

function applySwitch(id, checked) {
    const control = byId(id);
    if (control) control.checked = checked;
}

function setRadio(name, value) {
    const input = document.querySelector(`input[name="${name}"][value="${value}"]`);
    if (input) input.checked = true;
}

function setTemplate(id, value, fallback) {
    const field = byId(id);
    if (field) field.value = value || fallback;
}

/** Разобрать поле кнопок: {buttons: [{text, url}], error} — error — текст первой ошибки или null. */
function parseStreamButtons(raw) {
    if (raw.length > TG_BUTTON_RAW_LIMIT) {
        return { buttons: [], error: `Список кнопок длиннее ${TG_BUTTON_RAW_LIMIT} символов` };
    }
    const buttons = [];
    const lines = raw.split(TG_LINE_BREAK_RE);
    for (let i = 0; i < lines.length; i++) {
        const number = i + 1;
        const line = lines[i].replace(TG_EDGE_RE, "");
        if (!line) continue;
        if (buttons.length >= TG_BUTTONS_MAX) {
            return { buttons: [], error: `Строка ${number}: кнопок не больше ${TG_BUTTONS_MAX}` };
        }
        const bar = line.indexOf("|");
        if (bar === -1 || line.indexOf("|", bar + 1) !== -1) {
            return { buttons: [], error: `Строка ${number}: ожидается «Текст | ссылка»` };
        }
        const text = line.slice(0, bar).replace(TG_EDGE_RE, "");
        const url = line.slice(bar + 1).replace(TG_EDGE_RE, "");
        if (!text) return { buttons: [], error: `Строка ${number}: не заполнен текст кнопки` };
        if (!url) return { buttons: [], error: `Строка ${number}: не заполнена ссылка` };
        if (text.length > TG_BUTTON_TEXT_LIMIT) {
            return { buttons: [], error: `Строка ${number}: текст кнопки длиннее ${TG_BUTTON_TEXT_LIMIT} символов` };
        }
        if (TG_TEXT_FORBIDDEN_RE.test(text)) {
            return { buttons: [], error: `Строка ${number}: в тексте кнопки есть управляющий символ` };
        }
        if (url.length > TG_BUTTON_URL_LIMIT) {
            return { buttons: [], error: `Строка ${number}: ссылка длиннее ${TG_BUTTON_URL_LIMIT} символов` };
        }
        if (TG_URL_FORBIDDEN_RE.test(url)) {
            return { buttons: [], error: `Строка ${number}: в ссылке есть невидимый или управляющий символ` };
        }
        // Порядок как в API: BOM и управляющие — раньше пробелов, иначе текст ошибки расходится.
        if (TG_URL_WHITESPACE_RE.test(url)) {
            return { buttons: [], error: `Строка ${number}: в ссылке не должно быть пробелов` };
        }
        // Ссылка из {link} разворачивается в адрес стрима — для проверки схемы подставим его.
        const schemeProbe = url.startsWith("{link}") ? url.replace("{link}", "https://twitch.tv") : url;
        if (!TG_BUTTON_SCHEMES.some((scheme) => schemeProbe.toLowerCase().startsWith(scheme))) {
            return { buttons: [], error: `Строка ${number}: ссылка должна начинаться с ${TG_BUTTON_SCHEMES.join(" или ")}` };
        }
        if (!TG_HTTP_URL_RE.test(schemeProbe) && !TG_TG_URL_RE.test(schemeProbe)) {
            return { buttons: [], error: `Строка ${number}: в ссылке не заполнен адрес после ${schemeProbe.split("://", 1)[0]}://` };
        }
        const names = [...`${text} ${url}`.matchAll(TG_PLACEHOLDER_RE)].map((match) => match[1]);
        const unknown = names.find((name) => !TG_BUTTON_PLACEHOLDERS.includes(name));
        if (unknown) {
            const known = TG_BUTTON_PLACEHOLDERS.map((name) => `{${name}}`).join(", ");
            return { buttons: [], error: `Строка ${number}: неизвестный плейсхолдер {${unknown}} — доступны ${known}` };
        }
        buttons.push({ text, url });
    }
    return { buttons, error: null };
}

/** Плейсхолдеры для предпросмотра: ник и ссылка — реальные, название и категория — примером. */
function streamButtonPreviewValues() {
    const login = window.__panel?.channel_name || "login";
    return {
        streamer: login,
        login,
        title: "Название стрима",
        category: "Название категории",
        link: `https://twitch.tv/${login}`,
    };
}

/** Те же значения для проверки ссылки: ник, название и категория — с пробелом,
    как в реальных значениях бывает почти всегда. */
function streamButtonProbeValues() {
    return { ...streamButtonPreviewValues(), streamer: "Ник стримера" };
}

function substitutePlaceholders(value, values) {
    return value.replace(TG_PLACEHOLDER_RE, (match, name) => (name in values ? values[name] : match));
}

/** Почему ссылка после подстановки не годится для Telegram (null — годится).
    Правила — как в services/stream_buttons.py. */
function streamButtonUrlProblem(url) {
    if (!url) return "пустая ссылка";
    if (TG_URL_WHITESPACE_RE.test(url)) return "в ссылке после подстановки пробелы";
    if (TG_URL_FORBIDDEN_RE.test(url)) return "в ссылке невидимый символ";
    if (url.length > TG_BUTTON_URL_LIMIT) return `ссылка после подстановки длиннее ${TG_BUTTON_URL_LIMIT}`;
    if (!TG_BUTTON_SCHEMES.some((scheme) => url.toLowerCase().startsWith(scheme))) return "ссылка не на http(s) или tg://";
    if (!TG_HTTP_URL_RE.test(url) && !TG_TG_URL_RE.test(url)) return "в ссылке не заполнен адрес";
    return null;
}

/** Предпросмотр кнопок «как в Telegram» и строка состояния: сколько кнопок, какая будет
    пропущена после подстановки, либо первая ошибка. `fieldId` — id поля списка. */
function renderStreamButtonsPreview(fieldId) {
    const spec = TG_BUTTON_FIELDS.find((item) => item.id === fieldId) ?? TG_BUTTON_FIELDS[0];
    const field = byId(spec.id);
    const preview = byId(`${spec.id}-preview`);
    const status = byId(`${spec.id}-status`);
    if (!field || !preview || !status) return;

    const { buttons, error } = parseStreamButtons(field.value);
    const values = streamButtonPreviewValues();
    const probe = streamButtonProbeValues();
    let broken = 0;
    preview.replaceChildren(
        ...buttons.map(({ text, url }) => {
            const pill = document.createElement("span");
            pill.className = "tg-button-pill";
            pill.textContent = substitutePlaceholders(text, values);
            const pillUrl = substitutePlaceholders(url, values);
            pill.title = pillUrl;
            // Ссылка с {title}, {category} или {streamer} почти всегда ломается на реальном значении:
            // бот пропустит такую кнопку — показываем это сразу, а не после стрима.
            const problem = streamButtonUrlProblem(substitutePlaceholders(url, probe));
            if (problem) {
                broken += 1;
                pill.classList.add("tg-button-pill-broken");
                pill.title = `Будет пропущена: ${problem}. ${pillUrl}`;
            }
            return pill;
        }),
    );
    preview.hidden = buttons.length === 0;
    status.classList.toggle("error", Boolean(error));
    const count = `Кнопок: ${buttons.length} из ${TG_BUTTONS_MAX}`;
    const skipped = broken === 1 ? "1 будет пропущена после подстановки" : `${broken} будут пропущены после подстановки`;
    status.textContent = error || (buttons.length === 0 ? spec.empty : broken ? `${count}, ${skipped}` : count);
}

async function loadSettings() {
    let data;
    try {
        const resp = await fetch("/api/user/telegram/settings", { credentials: "same-origin" });
        if (!resp.ok) return;
        data = await resp.json();
    } catch (e) {
        console.error("telegram loadSettings error:", e);
        return;
    }

    const main = byId("telegram-main");
    if (main) main.hidden = false;

    // ── Чаты: выводим название, не айдишник ──
    applyChatSection("stream", data);
    applyChatSection("clips", data);
    applyChatSection("stickers", data);

    // ── Тумблеры ──
    applySwitch("tg-stream-notif-toggle", Boolean(data.stream_notification_enabled));
    applySwitch("tg-link-preview-toggle", data.stream_link_preview_enabled !== false);
    applySwitch("tg-clips-toggle", Boolean(data.clips_enabled));
    applySwitch("tg-stickers-toggle", Boolean(data.stickers_enabled));

    // ── Radio-группы ──
    setRadio("tg-offline-behavior", data.stream_offline_behavior || "keep");
    setRadio("tg-restart-behavior", data.stream_restart_behavior || "edit");
    setRadio("tg-clips-delivery", data.clips_delivery || "link");
    setRadio("tg-clips-orientation", data.clips_orientation || "landscape");
    setRadio("tg-stickers-mode", data.stickers_mode || "photo");

    // ── Шаблоны текста ──
    setTemplate("tg-stream-template", data.stream_message_template, TG_DEFAULT_TEMPLATE);
    setTemplate("tg-offline-template", data.stream_offline_message_template, TG_DEFAULT_OFFLINE_TEMPLATE);
    setTemplate("tg-restart-template", data.stream_restart_message_template, TG_DEFAULT_RESTART_TEMPLATE);

    // ── Кнопки: под постом о начале и под сообщением об окончании ──
    // Настройки нет (null) — показываем список по умолчанию прямо в поле; пустая строка —
    // это уже решение «без кнопок», поле остаётся пустым.
    for (const { id, setting, fallback } of TG_BUTTON_FIELDS) {
        const field = byId(id);
        if (!field) continue;
        field.value = data[setting] ?? fallback;
        buttonsShown.set(id, field.value);
        renderStreamButtonsPreview(id);
    }

    applyOfflineTest();
    await restoreTestStatuses();
}

/** Значение шаблона к отправке: undefined, если совпадает с дефолтом. */
function templatePayload(id, fallback) {
    const field = byId(id);
    if (!field) return undefined;
    const value = field.value;
    return value === undefined || value.trim() === fallback.trim() ? undefined : value;
}

/**
 * `withButtons` — сохранение кнопкой «Сохранить шаблоны и кнопки»: поле кнопок меняли — оно уходит в запрос.
 * `silent` — без тоста об успехе (так сохраняет кнопка тестового события: у неё свой ответ).
 * Возвращает true, если настройки сохранились.
 */
async function saveSettings(withButtons = false, { silent = false } = {}) {
    const checkedOf = (id) => {
        const el = byId(id);
        return el ? el.checked : undefined;
    };
    const radioValue = (name) => document.querySelector(`input[name="${name}"]:checked`)?.value;

    const body = {};
    const streamEnabled = checkedOf("tg-stream-notif-toggle");
    const linkPreviewEnabled = checkedOf("tg-link-preview-toggle");
    const stickersEnabled = checkedOf("tg-stickers-toggle");
    if (streamEnabled !== undefined) body.stream_notification_enabled = streamEnabled;
    if (linkPreviewEnabled !== undefined) body.stream_link_preview_enabled = linkPreviewEnabled;
    if (stickersEnabled !== undefined) body.stickers_enabled = stickersEnabled;

    const offlineBehavior = radioValue("tg-offline-behavior");
    const restartBehavior = radioValue("tg-restart-behavior");
    const stickersMode = radioValue("tg-stickers-mode");
    if (offlineBehavior) body.stream_offline_behavior = offlineBehavior;
    if (restartBehavior) body.stream_restart_behavior = restartBehavior;
    if (stickersMode) body.stickers_mode = stickersMode;

    // Закрытый раздел клипов не отправляем: его тумблер читался бы включённым (например, у бывшего
    // тестировщика), API отвечал бы 403 на каждый запрос настроек — и прочие изменения не сохранялись бы.
    if (!sectionLocked("clips")) {
        const clipsEnabled = checkedOf("tg-clips-toggle");
        const clipsDelivery = radioValue("tg-clips-delivery");
        const clipsOrientation = radioValue("tg-clips-orientation");
        if (clipsEnabled !== undefined) body.clips_enabled = clipsEnabled;
        if (clipsDelivery) body.clips_delivery = clipsDelivery;
        if (clipsOrientation) body.clips_orientation = clipsOrientation;
    }

    const streamTemplate = templatePayload("tg-stream-template", TG_DEFAULT_TEMPLATE);
    const offlineTemplate = templatePayload("tg-offline-template", TG_DEFAULT_OFFLINE_TEMPLATE);
    const restartTemplate = templatePayload("tg-restart-template", TG_DEFAULT_RESTART_TEMPLATE);
    if (streamTemplate !== undefined) body.stream_message_template = streamTemplate;
    if (offlineTemplate !== undefined) body.stream_offline_message_template = offlineTemplate;
    if (restartTemplate !== undefined) body.stream_restart_message_template = restartTemplate;

    if (withButtons) {
        for (const { id, setting } of TG_BUTTON_FIELDS) {
            const field = byId(id);
            if (field && field.value !== buttonsShown.get(id)) body[setting] = field.value;
        }
    }

    try {
        const resp = await fetch("/api/user/telegram/settings", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(body),
            credentials: "same-origin",
        });
        const result = await resp.json();
        // Инфраструктурные ответы (503 от лимита и т.п.) приходят без title/message — только detail.
        if (!silent || !resp.ok) {
            showNotification(result.title || "Ошибка", result.message || result.detail || "Не удалось сохранить настройки", !resp.ok);
        }
        if (resp.ok) {
            // Сохранённые списки снова «нетронутые» — пока поле не поменяют.
            for (const { id, setting } of TG_BUTTON_FIELDS) {
                if (body[setting] !== undefined) buttonsShown.set(id, body[setting]);
            }
        }
        return resp.ok;
    } catch (e) {
        showNotification("Ошибка", "Не удалось сохранить настройки", true);
        return false;
    }
}

async function connectChat(scope, chatType) {
    try {
        const resp = await fetch("/api/user/telegram/connect", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ scope, chat_type: chatType }),
            credentials: "same-origin",
        });
        const data = await resp.json();
        if (resp.ok && data.url) {
            window.open(data.url, "_blank");
        } else {
            showNotification(data.title || "Ошибка", data.message || "Не удалось создать ссылку подключения", true);
        }
    } catch (e) {
        showNotification("Ошибка", "Не удалось создать ссылку подключения", true);
    }
}

async function disconnectChat(scope) {
    if (!confirm(`Вы уверены, что хотите отключить чат для «${scope}»? Бот покинет чат.`)) return;
    try {
        const resp = await fetch(`/api/user/telegram/disconnect/${scope}`, {
            method: "POST",
            credentials: "same-origin",
        });
        const data = await resp.json();
        showNotification(data.title, data.message, !resp.ok);
        await loadSettings();
    } catch (e) {
        showNotification("Ошибка", "Не удалось отключить чат", true);
    }
}

// ── Тестовые события («Проверить в Telegram») ──────────────────────────────

function offlineBehavior() {
    return document.querySelector("input[name='tg-offline-behavior']:checked")?.value || "keep";
}

/** Вид теста «окончание» по выбранному поведению: при «Ничего не делать» кнопки нет. */
function applyOfflineTest() {
    const behavior = offlineBehavior();
    const btn = byId("tg-test-offline-btn");
    if (btn) btn.hidden = behavior === "keep";
    const hint = byId("tg-test-offline-hint");
    if (hint) hint.textContent = TG_TEST_OFFLINE_HINTS[behavior];
}

function testRowFor(kind) {
    return TG_TEST_ROWS.find((spec) => spec.kinds.includes(kind));
}

function fetchTestStates() {
    return fetch("/api/user/telegram/test_event", { credentials: "same-origin" })
        .then((resp) => (resp.ok ? resp.json() : null))
        .catch(() => null);
}

/** Показать состояние события в строке его раздела. `status: "timeout"` — локальный: результат не пришёл. */
function renderTestStatus(kind, state) {
    const spec = testRowFor(kind);
    const status = spec && byId(spec.status);
    if (!status) return;
    // Итог получен — опрос больше не нужен; «отправляем…» таймер не трогает: опрос мог идти по другому событию.
    if (state.status !== "sent") clearTimeout(testStatusTimers.get(spec.status));

    const text = document.createElement("span");
    if (state.status === "sent") {
        text.textContent = "Отправляем…";
    } else if (state.status === "failed") {
        text.textContent = `Не доставлено: ${state.error || "неизвестная ошибка"}`;
    } else if (state.status === "timeout") {
        text.textContent = "Проверьте чат: результат доставки не пришёл за минуту.";
    } else if (kind === "stream_offline" && offlineBehavior() === "delete") {
        text.textContent = "Доставлено: тестовый пост о начале удалён.";
    } else {
        text.textContent = `Доставлено — ${TG_TEST_WHAT[kind]} уже в чате.`;
    }
    status.replaceChildren(text);
    const removed = kind === "stream_offline" && offlineBehavior() === "delete";
    if (state.status === "success" && !removed && /^https?:\/\//.test(state.message_link || "")) {
        const link = document.createElement("a");
        link.href = state.message_link;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        link.textContent = "Открыть пост";
        status.append(" ", link);
    }
    status.className = `tg-test-status ${state.status === "success" ? "ok" : state.status === "failed" ? "error" : ""}`.trim();
}

/** Обновить строку статуса события и вернуть его статус; null — состояния нет или запрос не удался. */
async function refreshTestStatus(kind) {
    // Нет состояния (оно истеклось) и сбой запроса — как «результата ещё нет»: null, опрос продолжается.
    const state = (await fetchTestStates())?.[kind];
    if (!state || state.status === "none") return null;
    renderTestStatus(kind, state);
    return state.status;
}

/** Дождаться результата доставки: опрос, пока событие «в полёте», не дольше минуты. */
function pollTestStatus(kind, { timeoutMs = TG_TEST_POLL_TIMEOUT_MS } = {}) {
    const spec = testRowFor(kind);
    if (!spec) return;
    clearTimeout(testStatusTimers.get(spec.status));
    const startedAt = Date.now();
    const tick = async () => {
        const status = await refreshTestStatus(kind);
        if (status && status !== "sent") return; // итог показан; null — состояния ещё нет, ждём дальше
        if (Date.now() - startedAt >= timeoutMs) {
            renderTestStatus(kind, { status: "timeout" });
            return;
        }
        testStatusTimers.set(spec.status, setTimeout(() => void tick(), TG_TEST_POLL_INTERVAL_MS));
    };
    void tick();
}

async function sendTestEvent(kind, btn) {
    btn.disabled = true;
    try {
        // В чат уходит только сохранённое. Шаблоны и списки кнопок сохраняются отдельной кнопкой —
        // перед тестом стрима форма сохраняется; у клипа всё и так автосохраняется (радио и тумблеры).
        if (kind !== "clip" && !(await saveSettings(true, { silent: true }))) return;
        const resp = await fetch(`/api/user/telegram/test_event/${kind}`, { method: "POST", credentials: "same-origin" });
        const data = await resp.json();
        if (!resp.ok) {
            showNotification(data.title || "Ошибка", data.message || "Не удалось отправить тестовое событие", true);
            // Причина отказа могла остаться в состоянии (нет клипов, сервис недоступен) — показать её в строке.
            // А событие могло уйти, пока ответ не дошёл (сбой сети, шлюза): состояние «в полёте» — ждём результат.
            if ((await refreshTestStatus(kind)) === "sent") pollTestStatus(kind);
            return;
        }
        showNotification(data.title, data.message, false);
        renderTestStatus(kind, { status: "sent" });
        pollTestStatus(kind);
    } catch (e) {
        showNotification("Ошибка", "Не удалось отправить тестовое событие", true);
    } finally {
        btn.disabled = false;
    }
}

/** После загрузки страницы вернуть в строки последний итог, а «в полёте» — продолжить ждать. */
async function restoreTestStatuses() {
    const states = await fetchTestStates();
    if (!states) return;
    for (const spec of TG_TEST_ROWS) {
        const sent = spec.kinds.filter((kind) => states[kind] && states[kind].status !== "none");
        if (!sent.length) continue;
        // Моменты приходят ISO-строками одного формата — сортируются как текст.
        const latest = sent.sort((a, b) => String(states[b].at).localeCompare(String(states[a].at)))[0];
        renderTestStatus(latest, states[latest]);
        if (states[latest].status === "sent") pollTestStatus(latest);
    }
}

function initTelegramSection() {
    // Страницы разделов панели грузят этот модуль все вместе — без TG-секции
    // выходим сразу, не дёргая settings-API впустую.
    if (!document.getElementById("telegram-panel")) return;

    // Тумблеры и радио автосохраняются, шаблоны и кнопки — кнопкой «Сохранить шаблоны и кнопки».
    document.querySelectorAll("#telegram-panel q0ui-switch").forEach((control) => {
        control.addEventListener("change", () => void saveSettings());
    });
    document.querySelectorAll("#telegram-panel input[type='radio']").forEach((radio) => {
        radio.addEventListener("change", () => {
            if (radio.name === "tg-offline-behavior") applyOfflineTest();
            void saveSettings();
        });
    });

    document.querySelectorAll("[data-tg-connect]").forEach((btn) => {
        btn.addEventListener("click", () => void connectChat(btn.dataset.tgConnect, btn.dataset.tgChat));
    });
    document.querySelectorAll("[data-tg-disconnect]").forEach((btn) => {
        btn.addEventListener("click", () => void disconnectChat(btn.dataset.tgDisconnect));
    });
    document.querySelectorAll("[data-tg-test]").forEach((btn) => {
        btn.addEventListener("click", () => void sendTestEvent(btn.dataset.tgTest, btn));
    });

    const saveTemplatesBtn = byId("tg-save-templates-btn");
    if (saveTemplatesBtn) saveTemplatesBtn.addEventListener("click", () => void saveSettings(true));

    for (const { id } of TG_BUTTON_FIELDS) {
        const field = byId(id);
        if (field) field.addEventListener("input", () => renderStreamButtonsPreview(id));
    }

    void loadSettings();
}

if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initTelegramSection);
} else {
    initTelegramSection();
}
