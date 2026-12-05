/**
 * Приватный оверлей «Вода» (templates/overlays/water.html, docs/overlays.md).
 *
 * Симуляция жидкости перенесена из демо-страницы автора фичи без изменений
 * (WebGL: частицы → сетка скоростей → давление → рендер с бликами и пузырьками).
 * Отличия от демо:
 *  - страница стартует прозрачной и не тратит GPU: кадры рендерятся только
 *    во время анимации;
 *  - заливка запускается событием из SSE-канала reward с совпавшим reward_id;
 *    SSE-соединение переживает и обрыв, и HTTP-ошибку прокси (браузер закрывает
 *    такое насовсем — пересоздаём сами, с паузой);
 *  - пока вода наливается или стоит, повторный запуск игнорируется (вода не
 *    «мигнёт»), во время стекания — перезапуск;
 *  - изменение размера окна сбрасывает анимацию; потеря WebGL-контекста
 *    (долгая сессия OBS) переживается восстановлением.
 *
 * Константы REWARD_ID, WATER_COLOR, WATER_X, WATER_Y и SSE_URL объявляет шаблон
 * до подключения этого файла.
 */
(() => {
    "use strict";

    const cv = document.getElementById("c");

    // ── Константы симуляции ───────────────────────────────────────────────
    const R = 0.3, PINV = 1 / (2.2 * R), GRAV = -80, DT = 1 / 60, REST = 3.0, MAXB = 900;
    const EPS = 1e-6;
    const rnd = Math.random;
    const cl = (x, a, b) => (x < a ? a : x > b ? b : x);
    const ss = (x) => {
        x = cl(x, 0, 1);
        return x * x * (3 - 2 * x);
    };

    // Гарантирует, что хотя бы одна координата равна 0 или 1 (иначе прижимает
    // к ближайшей границе): изнутри экрана вода не льётся.
    function snap(x, y) {
        x = cl(+x, 0, 1);
        y = cl(+y, 0, 1);
        if (!(x > 0 && x < 1) || !(y > 0 && y < 1)) return { x, y };
        const d = [x, 1 - x, y, 1 - y], m = d.indexOf(Math.min(...d));
        return m < 2 ? { x: m ? 1 : 0, y } : { x, y: m - 2 ? 1 : 0 };
    }

    const cfg = { ...snap(WATER_X, WATER_Y), color: WATER_COLOR };

    // ── WebGL ─────────────────────────────────────────────────────────────
    const HP = "#ifdef GL_FRAGMENT_PRECISION_HIGH\nprecision highp float;\n#else\nprecision mediump float;\n#endif\n";
    const VS_SPLAT = `attribute vec3 a;uniform vec2 uS;uniform float uPx;varying float vS;void main(){gl_Position=vec4((a.xy-3.0)/uS*2.0-1.0,0,1);gl_PointSize=uPx;vS=a.z;}`;
    const FS_SPLAT = `varying float vS;void main(){vec2 c=gl_PointCoord-.5;float d=dot(c,c)*4.0;if(d>1.0)discard;float w=exp(-d*2.5)*.55;gl_FragColor=vec4(w,w*vS*.4,0,0);}`;
    const VS_COMP = `attribute vec2 a;varying vec2 uv;void main(){uv=a*.5+.5;gl_Position=vec4(a,0,1);}`;
    const FS_COMP = `varying vec2 uv;uniform sampler2D t;uniform vec2 px;uniform float uA,uT;uniform vec3 uC;
void main(){vec4 s=texture2D(t,uv);float m=smoothstep(.38,.55,s.r);if(m<.003){gl_FragColor=vec4(0);return;}
float dx=texture2D(t,uv+vec2(px.x*2.,0.)).r-texture2D(t,uv-vec2(px.x*2.,0.)).r;
float dy=texture2D(t,uv+vec2(0.,px.y*2.)).r-texture2D(t,uv-vec2(0.,px.y*2.)).r;
vec3 n=normalize(vec3(-dx*2.,-dy*2.,.35));vec3 L=normalize(vec3(-.4,.7,.6));
float dif=clamp(dot(n,L),0.,1.);float spec=pow(clamp(dot(reflect(-L,n),vec3(0.,0.,1.)),0.,1.),40.);float rim=1.-n.z;
vec3 tn=mix(uC,vec3(1.),.6);vec3 c=mix(uC*.3,uC,uv.y*.8+.12*dif);
vec2 q=uv*vec2(px.y/px.x,1.)*6.;
float ca=sin(q.x*2.+uT*.7+sin(q.y*3.+uT*.5)*1.5)*sin(q.y*2.3-uT*.6+sin(q.x*2.7+uT*.4)*1.5);
c+=pow(max(ca,0.),3.)*.16*tn;
c+=rim*tn*.7+spec*.9;
c=mix(c,mix(vec3(1.),uC,.12),smoothstep(.3,1.1,s.g)*.55);
float a=m*.95*uA;gl_FragColor=vec4(c*a,a);}`;
    const VS_BUB = `attribute vec3 a;uniform vec2 uS;uniform float uK;void main(){gl_Position=vec4((a.xy-3.0)/uS*2.0-1.0,0,1);gl_PointSize=max(a.z*2.0*uK*1.15,3.0);}`;
    const FS_BUB = `uniform float uA;uniform vec3 uC;void main(){vec2 c=gl_PointCoord-.5;float r=length(c)*2.;if(r>1.)discard;
float rim=smoothstep(.55,.92,r)*(1.-smoothstep(.92,1.,r));float hl=smoothstep(.17,.0,length(c-vec2(-.2,-.2)));
float a=(.1+rim*.55+hl*.8)*uA;gl_FragColor=vec4(mix(vec3(1.),uC,.18)*a,a);}`;

    let gl, pSplat, pComp, pBub, pbuf, bbuf, qbuf, tex, fbo;
    const U = (p, name) => gl.getUniformLocation(p, name);

    /** Создаёт GL-объекты; вызывается на старте и после восстановления контекста. */
    function initGL() {
        gl = cv.getContext("webgl", { alpha: true, premultipliedAlpha: true, antialias: false });
        if (!gl) return false;
        const mk = (vs, fs) => {
            const p = gl.createProgram();
            for (const [t, src] of [[gl.VERTEX_SHADER, vs], [gl.FRAGMENT_SHADER, HP + fs]]) {
                const h = gl.createShader(t);
                gl.shaderSource(h, src);
                gl.compileShader(h);
                gl.attachShader(p, h);
            }
            gl.bindAttribLocation(p, 0, "a");
            gl.linkProgram(p);
            return p;
        };
        pSplat = mk(VS_SPLAT, FS_SPLAT);
        pComp = mk(VS_COMP, FS_COMP);
        pBub = mk(VS_BUB, FS_BUB);
        pbuf = gl.createBuffer();
        bbuf = gl.createBuffer();
        qbuf = gl.createBuffer();
        tex = gl.createTexture();
        fbo = gl.createFramebuffer();
        gl.bindBuffer(gl.ARRAY_BUFFER, qbuf);
        gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 1, -1, -1, 1, 1, 1]), gl.STATIC_DRAW);
        gl.bindBuffer(gl.ARRAY_BUFFER, bbuf);
        gl.bufferData(gl.ARRAY_BUFFER, MAXB * 12, gl.DYNAMIC_DRAW);
        return true;
    }

    if (!initGL()) {
        console.warn("[water] WebGL недоступен — оверлей не может рисовать");
        return;
    }

    // ── Состояние симуляции ───────────────────────────────────────────────
    let EM, W, Hh, tw, th, cellPx, nx, ny, n, N;
    let u, v, pu, pv, du, dv, dens, s, ct, pos, vel, pc, ids, cnt, pnx, pny, pn, rb;
    let np, bn, maxP, T, T1, T2, acc, phase, alpha, acE;
    const bb = new Float32Array(3 * MAXB), bs = new Float32Array(MAXB);

    function setupEm() {
        const vw = nx - 6, vh = ny - 6, X = cfg.x, Y = cfg.y, e = { px: 3 + X * vw, py: ny - 3 - Y * vh, tilt: 0 };
        if (Y < EPS || Y > 1 - EPS) {
            e.ax = 0;
            e.ay = Y < EPS ? -1 : 1;
            e.tx = 1;
            e.ty = 0;
            e.sp = Y < EPS ? 35 : 60;
            e.len = vw;
            e.lo = 3 - e.px;
            e.hi = nx - 3 - e.px;
            e.tilt = (X < EPS ? 1 : X > 1 - EPS ? -1 : 0) * e.sp * 0.5;
        } else {
            e.ax = X < EPS ? 1 : -1;
            e.ay = 0;
            e.tx = 0;
            e.ty = 1;
            e.sp = 45;
            e.len = vh;
            e.lo = 3 - e.py;
            e.hi = ny - 3 - e.py;
        }
        e.wmax = e.len * 0.7;
        EM = e;
        cfg.rgb = [0, 2, 4].map((i) => parseInt(cfg.color.substr(i, 2), 16) / 255);
    }

    /** Пересоздаёт сетку и буферы под текущий размер окна и начинает наливание (фаза 0). */
    function init() {
        const dpr = Math.min(devicePixelRatio || 1, 1.5);
        W = cv.width = Math.max(2, (innerWidth * dpr) | 0);
        Hh = cv.height = Math.max(2, (innerHeight * dpr) | 0);
        cellPx = Hh / 60;
        nx = Math.ceil(W / cellPx) + 6;
        ny = 66;
        n = ny;
        N = nx * ny;
        u = new Float32Array(N);
        v = new Float32Array(N);
        pu = new Float32Array(N);
        pv = new Float32Array(N);
        du = new Float32Array(N);
        dv = new Float32Array(N);
        dens = new Float32Array(N);
        s = new Float32Array(N);
        ct = new Uint8Array(N);
        for (let i = 0; i < nx; i++) {
            for (let j = 0; j < ny; j++) s[i * n + j] = i === 0 || j === 0 || i === nx - 1 || j === ny - 1 ? 0 : 1;
        }
        maxP = Math.floor((nx - 2) * (ny - 2) * REST * 1.1);
        pos = new Float32Array(2 * maxP);
        vel = new Float32Array(2 * maxP);
        pc = new Int32Array(maxP);
        ids = new Int32Array(maxP);
        pnx = Math.floor(nx * PINV) + 1;
        pny = Math.floor(ny * PINV) + 1;
        pn = pnx * pny;
        cnt = new Int32Array(pn + 1);
        rb = new Float32Array(3 * maxP);
        gl.bindBuffer(gl.ARRAY_BUFFER, pbuf);
        gl.bufferData(gl.ARRAY_BUFFER, rb.byteLength, gl.DYNAMIC_DRAW);
        tw = W >> 1;
        th = Hh >> 1;
        gl.bindTexture(gl.TEXTURE_2D, tex);
        gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, tw, th, 0, gl.RGBA, gl.UNSIGNED_BYTE, null);
        for (const [k, val] of [
            [gl.TEXTURE_MIN_FILTER, gl.LINEAR],
            [gl.TEXTURE_MAG_FILTER, gl.LINEAR],
            [gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE],
            [gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE],
        ]) {
            gl.texParameteri(gl.TEXTURE_2D, k, val);
        }
        gl.bindFramebuffer(gl.FRAMEBUFFER, fbo);
        gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, gl.TEXTURE_2D, tex, 0);
        gl.bindFramebuffer(gl.FRAMEBUFFER, null);
        np = 0;
        bn = 0;
        T = 0;
        acc = 0;
        phase = 0;
        alpha = 1;
        acE = 0;
        setupEm();
    }

    function emit() {
        if (np >= maxP) return;
        const e = EM, w = Math.min(8 + (e.wmax - 8) * ss(T / 5), e.len), a = Math.max(e.lo, -w / 2), b = Math.min(e.hi, w / 2);
        const sp = e.sp;
        acE += (b - a) * sp * DT * REST * 0.9;
        while (acE >= 1 && np < maxP) {
            acE--;
            const k = np++, o = a + rnd() * (b - a), dd = -0.5 + rnd() * 2;
            pos[2 * k] = cl(e.px + e.tx * o - e.ax * dd, 1.3, nx - 1.3);
            pos[2 * k + 1] = cl(e.py + e.ty * o - e.ay * dd, 1.3, ny - 1.3);
            vel[2 * k] = e.ax * sp + e.tilt + (rnd() - 0.5) * 3;
            vel[2 * k + 1] = e.ay * sp + (rnd() - 0.5) * 3;
            if (bn < MAXB && rnd() < 0.02) addB(pos[2 * k], pos[2 * k + 1]);
        }
    }

    function addB(x, y) {
        const i = bn++;
        bb[3 * i] = x;
        bb[3 * i + 1] = y;
        bb[3 * i + 2] = 0.08 + rnd() * rnd() * 0.24;
        bs[i] = rnd() * 6.28;
    }

    function push() {
        cnt.fill(0);
        for (let k = 0; k < np; k++) {
            const c = Math.min((pos[2 * k] * PINV) | 0, pnx - 1) * pny + Math.min((pos[2 * k + 1] * PINV) | 0, pny - 1);
            pc[k] = c;
            cnt[c]++;
        }
        let f = 0;
        for (let c = 0; c < pn; c++) {
            f += cnt[c];
            cnt[c] = f;
        }
        cnt[pn] = f;
        for (let k = 0; k < np; k++) ids[--cnt[pc[k]]] = k;
        const m = 2 * R, m2 = m * m;
        for (let it = 0; it < 2; it++) {
            for (let k = 0; k < np; k++) {
                let px = pos[2 * k], py = pos[2 * k + 1];
                const cx = Math.min((px * PINV) | 0, pnx - 1), cy = Math.min((py * PINV) | 0, pny - 1);
                for (let xi = Math.max(cx - 1, 0); xi <= Math.min(cx + 1, pnx - 1); xi++) {
                    for (let yi = Math.max(cy - 1, 0); yi <= Math.min(cy + 1, pny - 1); yi++) {
                        const c = xi * pny + yi;
                        for (let q = cnt[c], end = cnt[c + 1]; q < end; q++) {
                            const j = ids[q];
                            if (j === k) continue;
                            let dx = pos[2 * j] - px, dy = pos[2 * j + 1] - py;
                            const d2 = dx * dx + dy * dy;
                            if (d2 > m2 || d2 === 0) continue;
                            const d = Math.sqrt(d2), sc = (0.5 * (m - d)) / d;
                            dx *= sc;
                            dy *= sc;
                            px -= dx;
                            py -= dy;
                            pos[2 * j] += dx;
                            pos[2 * j + 1] += dy;
                        }
                    }
                }
                pos[2 * k] = px;
                pos[2 * k + 1] = py;
            }
        }
    }

    function collide() {
        const lx = 1 + R, hx = nx - 1 - R, ly = 1 + R, hy = ny - 1 - R;
        for (let k = 0; k < np; k++) {
            let x = pos[2 * k], y = pos[2 * k + 1];
            if (x < lx) {
                x = lx;
                vel[2 * k] = 0;
            } else if (x > hx) {
                x = hx;
                vel[2 * k] = 0;
            }
            if (y < ly) {
                y = ly;
                vel[2 * k + 1] = 0;
            } else if (y > hy) {
                y = hy;
                vel[2 * k + 1] = 0;
            }
            pos[2 * k] = x;
            pos[2 * k + 1] = y;
        }
    }

    function toGrid() {
        pu.set(u);
        pv.set(v);
        du.fill(0);
        dv.fill(0);
        u.fill(0);
        v.fill(0);
        for (let i = 0; i < N; i++) ct[i] = s[i] === 0 ? 2 : 1;
        for (let k = 0; k < np; k++) {
            const c = cl(pos[2 * k] | 0, 0, nx - 1) * n + cl(pos[2 * k + 1] | 0, 0, ny - 1);
            if (ct[c] === 1) ct[c] = 0;
        }
        for (let c = 0; c < 2; c++) {
            const f = c ? v : u, d = c ? dv : du, dx = c ? 0.5 : 0, dy = c ? 0 : 0.5;
            for (let k = 0; k < np; k++) {
                const x = cl(pos[2 * k], 1, nx - 1), y = cl(pos[2 * k + 1], 1, ny - 1);
                const x0 = Math.min((x - dx) | 0, nx - 2), tx = x - dx - x0, x1 = Math.min(x0 + 1, nx - 2);
                const y0 = Math.min((y - dy) | 0, ny - 2), ty = y - dy - y0, y1 = Math.min(y0 + 1, ny - 2);
                const sx = 1 - tx, sy = 1 - ty, pv_ = vel[2 * k + c], a = x0 * n + y0, b = x1 * n + y0;
                const e = x1 * n + y1, g = x0 * n + y1;
                f[a] += pv_ * sx * sy;
                d[a] += sx * sy;
                f[b] += pv_ * tx * sy;
                d[b] += tx * sy;
                f[e] += pv_ * tx * ty;
                d[e] += tx * ty;
                f[g] += pv_ * sx * ty;
                d[g] += sx * ty;
            }
            for (let i = 0; i < N; i++) if (d[i] > 0) f[i] /= d[i];
        }
        for (let i = 0; i < nx; i++) {
            for (let j = 0; j < ny; j++) {
                const c = i * n + j, so = ct[c] === 2;
                if (so || (i > 0 && ct[c - n] === 2)) u[c] = pu[c];
                if (so || (j > 0 && ct[c - 1] === 2)) v[c] = pv[c];
            }
        }
    }

    function density() {
        dens.fill(0);
        for (let k = 0; k < np; k++) {
            const x = cl(pos[2 * k], 1, nx - 1), y = cl(pos[2 * k + 1], 1, ny - 1);
            const x0 = Math.min((x - 0.5) | 0, nx - 2), tx = x - 0.5 - x0, x1 = Math.min(x0 + 1, nx - 2);
            const y0 = Math.min((y - 0.5) | 0, ny - 2), ty = y - 0.5 - y0, y1 = Math.min(y0 + 1, ny - 2);
            dens[x0 * n + y0] += (1 - tx) * (1 - ty);
            dens[x1 * n + y0] += tx * (1 - ty);
            dens[x1 * n + y1] += tx * ty;
            dens[x0 * n + y1] += (1 - tx) * ty;
        }
    }

    function solve(it, dt) {
        pu.set(u);
        pv.set(v);
        for (let q = 0; q < it; q++) {
            for (let i = 1; i < nx - 1; i++) {
                for (let j = 1; j < ny - 1; j++) {
                    const c = i * n + j;
                    if (ct[c] !== 0) continue;
                    const sx0 = s[c - n], sx1 = s[c + n], sy0 = s[c - 1], sy1 = s[c + 1], sm = sx0 + sx1 + sy0 + sy1;
                    if (sm === 0) continue;
                    let div = u[c + n] - u[c] + v[c + 1] - v[c];
                    const comp = dens[c] - REST;
                    if (comp > 0) div -= comp;
                    const p = (-div / sm) * 1.9;
                    u[c] -= sx0 * p;
                    u[c + n] += sx1 * p;
                    v[c] -= sy0 * p;
                    v[c + 1] += sy1 * p;
                }
            }
        }
    }

    function fromGrid(fl) {
        for (let c = 0; c < 2; c++) {
            const f = c ? v : u, pf = c ? pv : pu, dx = c ? 0.5 : 0, dy = c ? 0 : 0.5, off = c ? 1 : n;
            for (let k = 0; k < np; k++) {
                const x = cl(pos[2 * k], 1, nx - 1), y = cl(pos[2 * k + 1], 1, ny - 1);
                const x0 = Math.min((x - dx) | 0, nx - 2), tx = x - dx - x0, x1 = Math.min(x0 + 1, nx - 2);
                const y0 = Math.min((y - dy) | 0, ny - 2), ty = y - dy - y0, y1 = Math.min(y0 + 1, ny - 2);
                const sx = 1 - tx, sy = 1 - ty, n0 = x0 * n + y0, n1 = x1 * n + y0, n2 = x1 * n + y1, n3 = x0 * n + y1;
                const w0 = ct[n0] !== 1 || ct[n0 - off] !== 1 ? sx * sy : 0;
                const w1 = ct[n1] !== 1 || ct[n1 - off] !== 1 ? tx * sy : 0;
                const w2 = ct[n2] !== 1 || ct[n2 - off] !== 1 ? tx * ty : 0;
                const w3 = ct[n3] !== 1 || ct[n3 - off] !== 1 ? sx * ty : 0;
                const d = w0 + w1 + w2 + w3;
                if (d > 0) {
                    const pic = (w0 * f[n0] + w1 * f[n1] + w2 * f[n2] + w3 * f[n3]) / d;
                    const co = (w0 * (f[n0] - pf[n0]) + w1 * (f[n1] - pf[n1]) + w2 * (f[n2] - pf[n2]) + w3 * (f[n3] - pf[n3])) / d;
                    vel[2 * k + c] = (1 - fl) * pic + fl * (vel[2 * k + c] + co);
                }
            }
        }
    }

    const bil = (f, x, y) => {
        x = cl(x, 0, nx - 1.001);
        y = cl(y, 0, ny - 1.001);
        const i = x | 0, j = y | 0, tx = x - i, ty = y - j, c = i * n + j;
        return (f[c] * (1 - tx) + f[c + n] * tx) * (1 - ty) + (f[c + 1] * (1 - tx) + f[c + n + 1] * tx) * ty;
    };

    function bubbles() {
        for (let i = 0; i < bn; ) {
            let x = bb[3 * i], y = bb[3 * i + 1];
            const r = bb[3 * i + 2];
            const vx = bil(u, x, y - 0.5), vy = bil(v, x - 0.5, y), rise = 10 + r * 60;
            x += (vx + Math.sin(T * 3 + bs[i]) * 2.5) * DT;
            y += (vy + rise) * DT;
            const ci = cl(x | 0, 0, nx - 1), cj = cl(y | 0, 0, ny - 2), c = ci * n + cj;
            if (ct[c] !== 0 || y > ny - 1.6 || (ct[c + 1] === 1 && y - cj > 0.5)) {
                bn--;
                bb[3 * i] = bb[3 * bn];
                bb[3 * i + 1] = bb[3 * bn + 1];
                bb[3 * i + 2] = bb[3 * bn + 2];
                bs[i] = bs[bn];
                continue;
            }
            bb[3 * i] = x;
            bb[3 * i + 1] = y;
            i++;
        }
        if (np > 0 && bn < MAXB) {
            for (let t = 0; t < 6; t++) {
                const k = (rnd() * np) | 0, sp = Math.hypot(vel[2 * k], vel[2 * k + 1]);
                if ((sp > 30 && rnd() < 0.5) || (pos[2 * k + 1] < ny * 0.55 && rnd() < 0.25)) addB(pos[2 * k], pos[2 * k + 1]);
            }
        }
    }

    // Фазы: 0 — наливается, 1 — стоит, 2 — стекает, 3 — простой (экран прозрачный).
    function step() {
        emit();
        for (let k = 0; k < np; k++) {
            vel[2 * k + 1] += DT * GRAV;
            pos[2 * k] += vel[2 * k] * DT;
            pos[2 * k + 1] += vel[2 * k + 1] * DT;
        }
        push();
        collide();
        toGrid();
        density();
        solve(35, DT);
        fromGrid(0.9);
        bubbles();
        T += DT;
        if (phase === 0 && (np >= maxP - 1 || T > 26)) {
            phase = 1;
            T1 = T;
        } else if (phase === 1 && T - T1 > 1.6) {
            phase = 2;
            T2 = T;
        } else if (phase === 2) {
            alpha = 1 - ss((T - T2) / 3.4);
            if (alpha <= 0) {
                alpha = 0;
                phase = 3;
            }
        }
    }

    function draw() {
        gl.viewport(0, 0, W, Hh);
        gl.bindFramebuffer(gl.FRAMEBUFFER, null);
        gl.clearColor(0, 0, 0, 0);
        gl.clear(gl.COLOR_BUFFER_BIT);
        if (alpha <= 0) return;
        for (let k = 0; k < np; k++) {
            rb[3 * k] = pos[2 * k];
            rb[3 * k + 1] = pos[2 * k + 1];
            rb[3 * k + 2] = Math.min(1, Math.hypot(vel[2 * k], vel[2 * k + 1]) / 90);
        }
        const S = [nx - 6, ny - 6];
        gl.bindFramebuffer(gl.FRAMEBUFFER, fbo);
        gl.viewport(0, 0, tw, th);
        gl.clear(gl.COLOR_BUFFER_BIT);
        gl.enable(gl.BLEND);
        gl.blendFunc(gl.ONE, gl.ONE);
        gl.useProgram(pSplat);
        gl.uniform2f(U(pSplat, "uS"), S[0], S[1]);
        gl.uniform1f(U(pSplat, "uPx"), 1.1 * cellPx);
        gl.bindBuffer(gl.ARRAY_BUFFER, pbuf);
        gl.bufferSubData(gl.ARRAY_BUFFER, 0, rb.subarray(0, 3 * np));
        gl.enableVertexAttribArray(0);
        gl.vertexAttribPointer(0, 3, gl.FLOAT, false, 0, 0);
        gl.drawArrays(gl.POINTS, 0, np);
        gl.bindFramebuffer(gl.FRAMEBUFFER, null);
        gl.viewport(0, 0, W, Hh);
        gl.blendFunc(gl.ONE, gl.ONE_MINUS_SRC_ALPHA);
        gl.useProgram(pComp);
        gl.bindTexture(gl.TEXTURE_2D, tex);
        gl.uniform1i(U(pComp, "t"), 0);
        gl.uniform2f(U(pComp, "px"), 1 / tw, 1 / th);
        gl.uniform1f(U(pComp, "uA"), alpha);
        gl.uniform1f(U(pComp, "uT"), T);
        gl.uniform3fv(U(pComp, "uC"), cfg.rgb);
        gl.bindBuffer(gl.ARRAY_BUFFER, qbuf);
        gl.vertexAttribPointer(0, 2, gl.FLOAT, false, 0, 0);
        gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
        if (bn) {
            gl.useProgram(pBub);
            gl.uniform2f(U(pBub, "uS"), S[0], S[1]);
            gl.uniform1f(U(pBub, "uK"), cellPx);
            gl.uniform1f(U(pBub, "uA"), alpha);
            gl.uniform3fv(U(pBub, "uC"), cfg.rgb);
            gl.bindBuffer(gl.ARRAY_BUFFER, bbuf);
            gl.bufferSubData(gl.ARRAY_BUFFER, 0, bb.subarray(0, 3 * bn));
            gl.vertexAttribPointer(0, 3, gl.FLOAT, false, 0, 0);
            gl.drawArrays(gl.POINTS, 0, bn);
        }
        gl.disable(gl.BLEND);
    }

    // ── Управление анимацией ──────────────────────────────────────────────
    let raf = 0, last = 0;

    // Цикл живёт только во время анимации: в простое (фаза 3) кадры не рендерятся.
    function frame(ts) {
        raf = 0;
        acc += Math.min((ts - last) / 1000, 0.05);
        last = ts;
        let c = 0;
        while (acc >= DT && c < 2) {
            if (phase < 3) step();
            acc -= DT;
            c++;
        }
        if (acc > DT) acc = 0;
        draw();
        if (phase < 3) raf = requestAnimationFrame(frame);
    }

    function start() {
        if (phase === 0 || phase === 1) return;
        init();
        if (!raf) {
            last = performance.now();
            raf = requestAnimationFrame(frame);
        }
    }

    function reset() {
        phase = 3;
        alpha = 0;
        draw();
    }

    init();
    reset();

    let rt;
    addEventListener("resize", () => {
        clearTimeout(rt);
        rt = setTimeout(() => {
            const idle = phase === 3;
            init();
            if (idle) reset();
        }, 250);
    });

    cv.addEventListener("webglcontextlost", (event) => {
        event.preventDefault();
        cancelAnimationFrame(raf);
        raf = 0;
    });
    cv.addEventListener("webglcontextrestored", () => {
        if (!initGL()) return;
        init();
        reset();
    });

    // ── События наград ────────────────────────────────────────────────────
    // Обрыв соединения EventSource переживает сам, но на HTTP-ошибку (502 от прокси, пока
    // сервис перезапускается; 403 после сброса секрета) браузер закрывает его насовсем —
    // такое соединение пересоздаём сами, с нарастающей паузой. Сервер по факту подключения
    // держит подписку «на все награды» (docs/overlays.md).
    const RECONNECT_DELAYS_S = [2, 4, 8, 16, 30];
    let es = null, reconnectStep = 0, reconnectTimer = 0;

    function connect() {
        es = new EventSource(SSE_URL);
        es.onopen = () => {
            reconnectStep = 0;
        };
        es.onmessage = (event) => {
            try {
                const data = JSON.parse(event.data);
                if (data && data.reward_id === REWARD_ID) start();
            } catch (e) {
                // Битый пакет — игнорируем.
            }
        };
        es.onerror = () => {
            // CONNECTING — браузер переподключается сам; CLOSED — только мы.
            if (es.readyState !== EventSource.CLOSED) return;
            es.close();
            clearTimeout(reconnectTimer);
            reconnectTimer = setTimeout(connect, RECONNECT_DELAYS_S[reconnectStep] * 1000);
            reconnectStep = Math.min(reconnectStep + 1, RECONNECT_DELAYS_S.length - 1);
        };
    }

    connect();
})();
