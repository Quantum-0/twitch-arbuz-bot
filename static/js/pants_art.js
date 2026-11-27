/* SVG-генератор картинки трусов по int-кодам вида из реестра utils/pants.py
   (color + adj + noun). Сервер отдаёт только коды — картинка собирается в браузере.

   window.PantsArt.svg(color, adj, noun, uid) -> строка "<svg …>…</svg>".

   `uid` обязан быть уникальным для каждого SVG на странице: он идёт в префикс
   внутренних id (gradient/pattern/clipPath/mask), иначе несколько картинок
   будут ссылаться на определения первой.

   Слои (снизу вверх): заливка цветом (для золота/радуги — градиент, для леопарда —
   пятна) → узор фасона внутри clipPath → кружевная кромка → контур → пояс и детали.
   Неизвестные коды (вид добавили в реестр, но JS ещё не обновлён) рисуются серым
   без узора, а не падают.

   Витрина всех видов для визуальной проверки: tests/front/static/pants-art.html
   (/__front/pants-art.html на дев-сервере tests.front.dev_server). */
(() => {
    "use strict";

    const SIZE = 120;

    // Код цвета (ключ PANTS_COLORS) → базовая заливка; outline — контур для цветов,
    // у которых авто-контур сливается (чёрный, белый).
    const COLORS = {
        1: {base: "#e5484d"},
        2: {base: "#26262b", outline: "#8d8d99"},
        3: {base: "#ffffff", outline: "#b4b4b4"},
        4: {base: "#ff8ac2"},
        5: {base: "#2f6fd0"},
        6: {base: "#7cc8f5"},
        7: {base: "#46b354"},
        8: {base: "#ffd93d"},
        9: {base: "#9b5de5"},
        10: {base: "#ff8a3d"},
        11: {base: "#a3a3a3"},
        12: {gold: true, tone: "#dcae3a"},
        13: {rainbow: true, tone: "#8a5fd6"},
        14: {leopard: true, tone: "#e9c47f"},
    };

    // Фасоны (ключи PANTS_ADJ) с особым кроем/деталями; остальные — узор внутри кроя.
    const ADJ = {LACE: 1, FAMILY: 2, HOME: 3, SILK: 9, SPORT: 10, VELVET: 12, HOLE: 14, WORN: 15};

    // Крой по существительному (ключи PANTS_NOUN): путь корпуса, пояс, где дырка.
    const SILHOUETTES = {
        1: {
            body: "M24 38 L96 38 C98 56 104 74 113 90 C97 101 76 101 66 92 C63 89 61.5 85 60 79"
                + " C58.5 85 57 89 54 92 C44 101 23 101 7 90 C16 74 22 56 24 38 Z",
            band: {x: 22, y: 27, w: 76, h: 13},
            hole: {cx: 38, cy: 72},
        },
        2: {
            body: "M31 54 L89 54 C93 69 100 85 111 96 C95 105 74 104 64 96 C62 93 61 90 60 87"
                + " C59 90 58 93 56 96 C46 104 25 105 9 96 C20 85 27 69 31 54 Z",
            band: {x: 29, y: 45, w: 62, h: 11},
            hole: {cx: 42, cy: 76},
            bow: true,
        },
        3: {
            body: "M20 34 L100 34 C104 50 108 72 110 104 L70 106 L60 80 L50 106 L10 104 C12 72 16 50 20 34 Z",
            band: {x: 18, y: 24, w: 84, h: 12},
            hole: {cx: 36, cy: 64},
            hems: ["M11.5 98 L49 100", "M71 100 L108.5 98"],
        },
        4: {
            body: "M34 47 L86 47 L60 101 Z",
            hole: {cx: 52, cy: 68},
            thong: true,
        },
    };

    // «Семейные» — длинные свободные штанины вместо кроя по существительному (стринги не трогаем).
    const FAMILY_SILHOUETTE = {
        body: "M18 34 L102 34 C106 52 110 80 112 113 L72 115 L60 92 L48 115 L8 113 C10 80 14 52 18 34 Z",
        band: {x: 16, y: 23, w: 88, h: 12},
        hole: {cx: 32, cy: 74},
        hems: ["M9.5 107 L47.5 109", "M72.5 109 L110.5 107"],
    };

    const RAINBOW = ["#ff595e", "#ff924c", "#ffca3a", "#8ac926", "#1982c4", "#6a4c93"];
    const PATCHES = ["#8fbcd9", "#e8a0b4", "#a9d18e", "#f2c14e", "#b39ddb"];

    const fixed = (n) => Math.round(n * 100) / 100;

    function hexToRgb(hex) {
        const n = parseInt(hex.slice(1), 16);
        return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
    }

    function rgbToHex(rgb) {
        return "#" + rgb.map((v) => Math.round(Math.max(0, Math.min(255, v))).toString(16).padStart(2, "0")).join("");
    }

    // amount > 0 — к белому, < 0 — к чёрному
    function shade(hex, amount) {
        const target = amount > 0 ? 255 : 0;
        const k = Math.abs(amount);
        return rgbToHex(hexToRgb(hex).map((v) => v + (target - v) * k));
    }

    function desaturate(hex, k) {
        const [r, g, b] = hexToRgb(hex);
        const luma = 0.299 * r + 0.587 * g + 0.114 * b;
        return rgbToHex([r, g, b].map((v) => v + (luma - v) * k));
    }

    function isDark(hex) {
        const [r, g, b] = hexToRgb(hex).map((v) => {
            const s = v / 255;
            return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
        });
        return 0.2126 * r + 0.7152 * g + 0.0722 * b < 0.22;
    }

    function heart(cx, cy, s) {
        return `M${cx} ${cy + s * 0.75} C${cx - s * 1.1} ${cy - s * 0.1} ${cx - s * 0.6} ${cy - s} ${cx} ${cy - s * 0.35}`
            + ` C${cx + s * 0.6} ${cy - s} ${cx + s * 1.1} ${cy - s * 0.1} ${cx} ${cy + s * 0.75} Z`;
    }

    // Пояс с кружевным нижним краем: снизу ряд полукругов («волан»).
    function scallopBand({x, y, w, h}, depth) {
        const n = Math.max(3, Math.round(w / (2 * depth)));
        const step = fixed(w / n);
        let d = `M${x} ${y} H${x + w} V${y + h}`;
        for (let i = 0; i < n; i++) d += ` a${fixed(step / 2)} ${depth} 0 0 1 ${-step} 0`;
        return {d: `${d} V${y} Z`, step};
    }

    // ── Узоры фасонов: definitions + слой внутри clipPath ─────────────────────

    function patternDefs(pid, adj, ink, stripe) {
        switch (adj) {
            case 4: // в сердечки
                return `<pattern id="${pid}p" width="16" height="16" patternUnits="userSpaceOnUse">`
                    + `<path d="${heart(4, 4, 2.4)} ${heart(12, 12, 2.4)}" fill="${ink}"/></pattern>`;
            case 5: // в горошек
                return `<pattern id="${pid}p" width="13" height="13" patternUnits="userSpaceOnUse">`
                    + `<circle cx="3.25" cy="3.25" r="2.4" fill="${ink}"/>`
                    + `<circle cx="9.75" cy="9.75" r="2.4" fill="${ink}"/></pattern>`;
            case 6: // в клеточку
                return `<pattern id="${pid}p" width="12" height="12" patternUnits="userSpaceOnUse">`
                    + `<rect width="12" height="5" fill="${ink}"/><rect width="5" height="12" fill="${ink}"/></pattern>`;
            case 7: // в сеточку
                return `<pattern id="${pid}p" width="8" height="8" patternUnits="userSpaceOnUse">`
                    + `<path d="M0 0 L8 8 M8 0 L0 8" stroke="${ink}" stroke-width="1.1"/></pattern>`;
            case 8: // полосатые
                return `<pattern id="${pid}p" width="20" height="20" patternUnits="userSpaceOnUse">`
                    + `<rect width="10" height="20" fill="${stripe}"/></pattern>`;
            case 11: // махровые
                return `<pattern id="${pid}p" width="5" height="5" patternUnits="userSpaceOnUse">`
                    + `<circle cx="1.5" cy="1.5" r="0.9" fill="${ink}"/><circle cx="4" cy="4" r="0.9" fill="${ink}"/></pattern>`;
            case 13: // вязаные: ряды «галочек» со сдвигом на половину петли
                return `<pattern id="${pid}p" width="14" height="10" patternUnits="userSpaceOnUse">`
                    + `<path d="M0 2 L3.5 7 L7 2 M7 2 L10.5 7 L14 2 M-3.5 7 L0 12 L3.5 7 M3.5 7 L7 12 L10.5 7 M10.5 7 L14 12 L17.5 7"`
                    + ` fill="none" stroke="${ink}" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/></pattern>`;
            default:
                return "";
        }
    }

    function patternLayer(pid, adj) {
        const tiled = [4, 5, 6, 7, 8, 11, 13].includes(adj);
        return tiled
            ? `<rect width="${SIZE}" height="${SIZE}" fill="url(#${pid}p)"/>`
            : "";
    }

    // ── Сборка ────────────────────────────────────────────────────────────────

    function svg(color, adj, noun, uid) {
        const pid = `pa-${uid}-`;
        const c = COLORS[color] || {base: "#9a9a9a"};
        const worn = adj === ADJ.WORN;
        const lace = adj === ADJ.LACE;
        const special = Boolean(c.gold || c.rainbow || c.leopard);

        let base = c.base || c.tone;
        if (worn && !special) base = shade(desaturate(base, 0.55), 0.12);

        const dark = isDark(base);
        const ink = dark ? "rgba(255,255,255,0.82)" : "rgba(0,0,0,0.38)";
        const soft = dark ? "rgba(255,255,255,0.5)" : "rgba(0,0,0,0.22)";
        const outline = c.outline || shade(base, dark ? 0.4 : -0.42);
        const bandFill = special ? shade(c.tone, -0.12) : shade(base, dark ? 0.18 : -0.2);
        const stripe = special ? "rgba(255,255,255,0.45)" : shade(base, dark ? 0.3 : -0.28);
        const trim = base.toUpperCase() === "#FFFFFF" ? "rgba(0,0,0,0.45)" : "#ffffff";

        let s = SILHOUETTES[noun] || SILHOUETTES[1];
        if (adj === ADJ.FAMILY && !s.thong) s = FAMILY_SILHOUETTE;
        const thong = Boolean(s.thong);

        // ── defs ──
        let defs = `<clipPath id="${pid}c"><path d="${s.body}"/></clipPath>`;
        if (c.gold) {
            defs += `<linearGradient id="${pid}g" x1="0" y1="0" x2="1" y2="1">`
                + `<stop offset="0" stop-color="#fbe98a"/><stop offset="0.45" stop-color="#e3b23c"/>`
                + `<stop offset="0.7" stop-color="#c98f1b"/><stop offset="1" stop-color="#f6d365"/></linearGradient>`;
        }
        if (c.rainbow) {
            defs += `<linearGradient id="${pid}r" x1="0" y1="0" x2="1" y2="0">`
                + RAINBOW.map((hex, i) => `<stop offset="${fixed(i / (RAINBOW.length - 1))}" stop-color="${hex}"/>`).join("")
                + `</linearGradient>`;
        }
        if (c.leopard) {
            // Розетки: три тёмных пятна дугой + рыжеватая середина
            const rosette = (cx, cy) => `<g fill="#4a2c14">`
                + `<circle cx="${cx}" cy="${cy}" r="2.2"/><circle cx="${cx + 3}" cy="${cy - 1.5}" r="1.8"/>`
                + `<circle cx="${cx + 2.5}" cy="${cy + 2.5}" r="1.8"/></g>`
                + `<circle cx="${cx + 1.8}" cy="${cy + 0.3}" r="1.4" fill="#c98a3b"/>`;
            // Свой id: узор фасона дальше занимает `${pid}p`
            defs += `<pattern id="${pid}leo" width="22" height="22" patternUnits="userSpaceOnUse">`
                + rosette(4, 5) + rosette(15, 16) + `</pattern>`;
        }
        if (adj === ADJ.VELVET) {
            // Бархат: тёмные бокы, мягкий блик по центру
            defs += `<linearGradient id="${pid}v" x1="0" y1="0" x2="1" y2="0">`
                + `<stop offset="0" stop-color="#000" stop-opacity="0.5"/><stop offset="0.32" stop-color="#000" stop-opacity="0"/>`
                + `<stop offset="0.5" stop-color="#fff" stop-opacity="0.2"/><stop offset="0.68" stop-color="#000" stop-opacity="0"/>`
                + `<stop offset="1" stop-color="#000" stop-opacity="0.5"/></linearGradient>`;
        }
        defs += patternDefs(pid, adj, ink, stripe);
        const hole = adj === ADJ.HOLE ? s.hole : null;
        if (hole) {
            defs += `<mask id="${pid}h"><rect width="${SIZE}" height="${SIZE}" fill="#fff"/>`
                + `<ellipse cx="${hole.cx}" cy="${hole.cy}" rx="7.5" ry="5" transform="rotate(-18 ${hole.cx} ${hole.cy})" fill="#000"/></mask>`;
        }

        // ── корпус: заливка цветом (или градиентом/пятнами) ──
        const fabric = c.gold
            ? `url(#${pid}g)`
            : c.rainbow
                ? `url(#${pid}r)`
                : base;
        let art = `<g${hole ? ` mask="url(#${pid}h)"` : ""}>`
            + `<path d="${s.body}" fill="${fabric}"/>`
            + (c.leopard ? `<rect width="${SIZE}" height="${SIZE}" fill="url(#${pid}leo)" clip-path="url(#${pid}c)"/>` : "")
            + `<g clip-path="url(#${pid}c)">`;

        // ── узор фасона ──
        art += patternLayer(pid, adj);
        if (c.gold) {
            art += `<path d="M-10 44 L34 0 M-6 78 L72 0 M8 112 L112 8 M44 118 L118 44" stroke="#fff" stroke-width="6"
                stroke-opacity="0.22" stroke-linecap="round"/>`;
        }
        if (adj === ADJ.SILK) {
            art += `<path d="M6 84 L56 22 L70 22 L20 84 Z" fill="#fff" opacity="0.3"/>`
                + `<path d="M26 96 L84 26 L90 26 L32 96 Z" fill="#fff" opacity="0.16"/>`;
        }
        if (adj === ADJ.VELVET) art += `<rect width="${SIZE}" height="${SIZE}" fill="url(#${pid}v)"/>`;
        if (adj === ADJ.SPORT && !thong) {
            art += `<rect x="10" width="6" height="${SIZE}" fill="#fff"/><rect x="17" width="3" height="${SIZE}" fill="${ink}"/>`
                + `<rect x="104" width="6" height="${SIZE}" fill="#fff"/><rect x="100" width="3" height="${SIZE}" fill="${ink}"/>`;
        }
        if (worn) {
            const patch = PATCHES[(color * 7) % PATCHES.length];
            art += `<ellipse cx="72" cy="88" rx="9" ry="6" fill="#7a5230" opacity="0.22"/>`
                + `<ellipse cx="46" cy="52" rx="6" ry="4" fill="#7a5230" opacity="0.16"/>`
                + `<g transform="rotate(-8 76 64)"><rect x="66" y="56" width="20" height="16" rx="2" fill="${patch}"/>`
                + `<rect x="67.5" y="57.5" width="17" height="13" rx="1" fill="none" stroke="${soft}" stroke-width="1.2"
                    stroke-dasharray="2 1.6"/></g>`;
        }
        art += `</g>`; // clip-path

        // Контур и кружевная кромка (кромка поверх контура — «пико» по краю)
        art += `<path d="${s.body}" fill="none" stroke="${outline}" stroke-width="1.6" stroke-linejoin="round"/>`;
        if (lace) {
            art += `<path d="${s.body}" fill="none" stroke="${trim}" stroke-width="4.4" stroke-dasharray="0.1 4.2"
                stroke-linecap="round"/>`;
        }
        art += `</g>`; // mask

        // ── детали поверх ──
        if (s.hems) {
            art += `<path d="${s.hems.join(" ")}" fill="none" stroke="${soft}" stroke-width="1.4" stroke-linecap="round"/>`;
        }
        if (thong) {
            const string = special ? "rgba(0,0,0,0.5)" : shade(base, dark ? 0.35 : -0.3);
            art += `<path d="M34 47 L11 30 M86 47 L109 30" stroke="${string}" stroke-width="2.4" stroke-linecap="round"/>`
                + `<circle cx="11" cy="30" r="2.2" fill="${string}"/><circle cx="109" cy="30" r="2.2" fill="${string}"/>`;
        }
        if (s.band) {
            if (lace) {
                const scallops = scallopBand(s.band, 4);
                let eyelets = "";
                for (let x = s.band.x + scallops.step; x < s.band.x + s.band.w - 1; x += scallops.step) {
                    eyelets += `<circle cx="${fixed(x)}" cy="${s.band.y + s.band.h}" r="0.9" fill="${soft}"/>`;
                }
                art += `<path d="${scallops.d}" fill="${bandFill}"/>` + eyelets;
            } else {
                const b = s.band;
                art += `<rect x="${b.x}" y="${b.y}" width="${b.w}" height="${b.h}" rx="2.5" fill="${bandFill}"/>`
                    + `<path d="M${b.x + 3} ${b.y + b.h - 2.5} H${b.x + b.w - 3}" stroke="${soft}" stroke-width="1"/>`;
            }
        }
        if (s.bow) {
            const by = s.band.y + s.band.h / 2;
            art += `<g fill="${bandFill}" stroke="${soft}" stroke-width="0.8">`
                + `<path d="M60 ${by} l-7 -4 v8 Z"/><path d="M60 ${by} l7 -4 v8 Z"/><circle cx="60" cy="${by}" r="1.9"/></g>`;
        }
        if (adj === ADJ.HOME && s.band) {
            const by = s.band.y + s.band.h - 1;
            art += `<path d="M60 ${by} q-5 5 -7 13 M60 ${by} q5 5 7 13" fill="none" stroke="${soft}" stroke-width="1.7"
                stroke-linecap="round"/>`
                + `<circle cx="53" cy="${by + 13}" r="1.6" fill="${soft}"/><circle cx="67" cy="${by + 13}" r="1.6" fill="${soft}"/>`;
        }
        if (!thong && s.band) {
            const flyTop = s.band.y + s.band.h;
            art += `<path d="M60 ${flyTop} q-3 7 0 13" fill="none" stroke="${soft}" stroke-width="1.2"/>`;
        }
        if (hole) {
            // Рваный край дырки
            art += `<ellipse cx="${hole.cx}" cy="${hole.cy}" rx="7.5" ry="5" transform="rotate(-18 ${hole.cx} ${hole.cy})"
                fill="none" stroke="${soft}" stroke-width="1.3" stroke-dasharray="1.6 2.1"/>`;
        }

        return `<svg viewBox="0 0 ${SIZE} ${SIZE}" aria-hidden="true" focusable="false" xmlns="http://www.w3.org/2000/svg">`
            + `<defs>${defs}</defs>${art}</svg>`;
    }

    window.PantsArt = {svg};
})();
