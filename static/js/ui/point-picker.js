/**
 * <q0ui-point-picker> — прямоугольник-«экран» с выбором точки на нём.
 *
 * Атрибуты:
 *  x, y     — положение точки: доли ширины и высоты прямоугольника (0..1);
 *  snap     — привязка к краям: точка ставится на ближайший край прямоугольника;
 *  line     — рисовать вертикальную линию от верхней рамки до точки (значение
 *             «top»); предпросмотр линии появляется вместе с точкой при наведении;
 *  step     — шаг округления координат (по умолчанию 0.01);
 *  label    — подпись; если задана, рисуется строка «подпись — x, y»;
 *  disabled — блокировка.
 *
 * События: input (detail {x, y}) — каждое изменение (клик, перетаскивание,
 * клавиатура), change (detail {x, y}) — фиксация (отпускание указателя,
 * нажатие клавиши).
 *
 * Доступность: role="slider", стрелки двигают точку на step (с Shift — на 10
 * шагов), aria-valuetext читает обе координаты; с привязкой к краям стрелка вдоль
 * края двигает по нему, стрелка от края переносит на противоположный.
 * Указатель: Pointer Events + setPointerCapture — работает мышью и тачем.
 * Кастомизация: ::part(area|dot|ghost|thread|thread-ghost|value); фон прямоугольника —
 * переменная --q0ui-point-picker-bg, рамка, точки и линии — --color-primary сайта.
 */
import { Q0Element, defineElement } from "./base.js";
import { clamp, decimalsOf } from "./utils.js";

const CSS = `
:host { display: block; }
.wrap { display: flex; flex-direction: column; gap: 6px; }
.header { display: flex; justify-content: space-between; align-items: center; gap: 8px; font-size: 13px; }
.header:empty { display: none; }
.label { opacity: 0.85; }
.value {
    font-weight: 600;
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    background: rgba(128, 128, 128, 0.15);
    padding: 1px 6px;
    border-radius: 4px;
    white-space: nowrap;
}
.area {
    position: relative;
    width: 100%;
    aspect-ratio: 16 / 9;
    background: var(--q0ui-point-picker-bg, #2b2b30);
    border: 2px solid var(--color-primary, #4CAF50);
    border-radius: 6px;
    cursor: crosshair;
    touch-action: none;
    user-select: none;
}
.dot, .ghost {
    position: absolute;
    width: 14px;
    height: 14px;
    margin: -7px 0 0 -7px;
    border-radius: 50%;
    pointer-events: none;
}
.dot {
    background: var(--color-primary, #4CAF50);
    box-shadow: 0 0 0 2px rgba(0, 0, 0, 0.35);
}
.ghost {
    background: rgba(76, 175, 80, 0.45);
    background: color-mix(in srgb, var(--color-primary, #4CAF50) 45%, transparent);
    opacity: 0;
}
.ghost.visible { opacity: 1; }
.thread, .thread-ghost {
    position: absolute;
    top: 0;
    width: 2px;
    margin-left: -1px;
    display: none;
    pointer-events: none;
}
.thread {
    background: rgba(76, 175, 80, 0.7);
    background: color-mix(in srgb, var(--color-primary, #4CAF50) 70%, transparent);
}
.thread-ghost {
    background: rgba(76, 175, 80, 0.4);
    background: color-mix(in srgb, var(--color-primary, #4CAF50) 40%, transparent);
}
:host([line]) .thread { display: block; }
:host([line]) .thread-ghost.visible { display: block; }
:host([disabled]) { opacity: 0.5; }
:host([disabled]) .area { cursor: not-allowed; pointer-events: none; }
:host(:focus-visible) .area { outline: 2px solid var(--color-primary, #4CAF50); outline-offset: 2px; }
`;

export class Q0PointPicker extends Q0Element {
    static observedAttributes = ["x", "y", "snap", "line", "step", "label", "disabled"];

    constructor() {
        super();
        const root = this.attachStyles(CSS);
        root.innerHTML = `
            <div class="wrap">
                <div class="header"><span class="label"></span><span class="value" part="value"></span></div>
                <div class="area" part="area">
                    <div class="thread-ghost" part="thread-ghost"></div>
                    <div class="thread" part="thread"></div>
                    <div class="ghost" part="ghost"></div>
                    <div class="dot" part="dot"></div>
                </div>
            </div>`;
        this._els = {
            header: root.querySelector(".header"),
            label: root.querySelector(".label"),
            value: root.querySelector(".value"),
            area: root.querySelector(".area"),
            ghost: root.querySelector(".ghost"),
            dot: root.querySelector(".dot"),
            thread: root.querySelector(".thread"),
            threadGhost: root.querySelector(".thread-ghost"),
        };
        this._x = 0.5;
        this._y = 0.5;
        this._step = 0.01;
        this._decimals = 2;
        this._dragging = false;

        this._els.area.addEventListener("pointerdown", (event) => {
            if (this.disabled || event.button !== 0) return;
            event.preventDefault();
            this._dragging = true;
            try {
                this._els.area.setPointerCapture(event.pointerId);
            } catch {
                /* указатель уже не активен — тянем без capture */
            }
            this._setPoint(...this._pointFromEvent(event), true);
        });
        this._els.area.addEventListener("pointermove", (event) => {
            if (this.disabled) return;
            const point = this._pointFromEvent(event);
            this._placeGhost(point);
            if (this._dragging) this._setPoint(...point, true);
        });
        const release = () => {
            if (!this._dragging) return;
            this._dragging = false;
            // После capture pointerleave может не прийти — сверяемся с реальным наведением.
            if (!this._els.area.matches(":hover")) this._placeGhost(null);
            this.emit("change", { x: this.x, y: this.y });
        };
        this._els.area.addEventListener("pointerup", release);
        this._els.area.addEventListener("pointercancel", release);
        this._els.area.addEventListener("pointerleave", () => this._placeGhost(null));

        this.addEventListener("keydown", (event) => {
            if (this.disabled) return;
            const delta = this._step * (event.shiftKey ? 10 : 1);
            let dx = 0;
            let dy = 0;
            switch (event.key) {
                case "ArrowLeft":
                    dx = -delta;
                    break;
                case "ArrowRight":
                    dx = delta;
                    break;
                case "ArrowUp":
                    dy = -delta;
                    break;
                case "ArrowDown":
                    dy = delta;
                    break;
                default:
                    return;
            }
            event.preventDefault();
            this._setPoint(...this._keyboardPoint(dx, dy), true);
            this.emit("change", { x: this.x, y: this.y });
        });
    }

    connectedCallback() {
        this._readConfig();
        this.setAttribute("role", "slider");
        this.setAttribute("tabindex", this.disabled ? "-1" : "0");
        this.setAttribute("aria-valuemin", "0");
        this.setAttribute("aria-valuemax", "1");
        this._render();
    }

    attributeChangedCallback(name, oldValue, newValue) {
        if (oldValue === newValue) return;
        this._readConfig();
        if (name === "disabled") this.setAttribute("tabindex", this.disabled ? "-1" : "0");
        if (this._els) this._render();
    }

    get x() {
        return this._x;
    }

    set x(v) {
        this._setPoint(Number(v), this._y, false);
    }

    get y() {
        return this._y;
    }

    set y(v) {
        this._setPoint(this._x, Number(v), false);
    }

    get snap() {
        return this.hasAttribute("snap");
    }

    set snap(v) {
        this.toggleAttribute("snap", Boolean(v));
    }

    get disabled() {
        return this.hasAttribute("disabled");
    }

    set disabled(v) {
        this.toggleAttribute("disabled", Boolean(v));
    }

    _readConfig() {
        this._step = Math.abs(this.numAttr("step", 0.01)) || 0.01;
        this._decimals = decimalsOf(this._step);
        this._x = this._round(this.numAttr("x", 0.5));
        this._y = this._round(this.numAttr("y", 0.5));
    }

    /** Округление к шагу с клампом 0..1; не-число (мусор в localStorage) оставляет точку на месте. */
    _round(v, fallback = 0.5) {
        const n = Number(v);
        return Number.isFinite(n) ? Number(clamp(n, 0, 1).toFixed(this._decimals)) : fallback;
    }

    /** Привязка к краям: точка уходит на ближайший край, координата вдоль края сохраняется. */
    _snapPoint(x, y) {
        if (this.snap) {
            const distances = [y, 1 - y, x, 1 - x]; // верх, низ, лево, право
            const nearest = distances.indexOf(Math.min(...distances));
            if (nearest === 0) y = 0;
            else if (nearest === 1) y = 1;
            else if (nearest === 2) x = 0;
            else x = 1;
        }
        return [this._round(x), this._round(y)];
    }

    /**
     * Шаг стрелками. Без привязки — просто сдвиг. С привязкой стрелка вдоль края
     * двигает по нему, а стрелка от края (шаг «внутрь» прижался бы обратно)
     * переносит на противоположный край — иначе с края клавиатурой не уйти.
     */
    _keyboardPoint(dx, dy) {
        const [x, y] = this._snapPoint(this._x + dx, this._y + dy);
        if (!this.snap || x !== this._x || y !== this._y) return [x, y];
        if (dy !== 0) return [this._x, dy > 0 ? 1 : 0];
        return [dx > 0 ? 1 : 0, this._y];
    }

    _pointFromEvent(event) {
        const rect = this._els.area.getBoundingClientRect();
        const x = clamp((event.clientX - rect.left) / Math.max(1, rect.width), 0, 1);
        const y = clamp((event.clientY - rect.top) / Math.max(1, rect.height), 0, 1);
        return this._snapPoint(x, y);
    }

    /**
     * Позиция центра точки по долям x/y. Координаты указателя считаются от внешнего
     * box (getBoundingClientRect включает рамку), а absolute-дети позиционируются
     * от padding-box (рамка 2px снаружи) — поэтому +2px и сдвиг на центр рамки:
     * точка x=0 стоит ровно на левой рамке, а не прижата изнутри.
     */
    _posCss(x, y) {
        return {
            left: `calc(${this._span(x)} - 1px)`,
            top: `calc(${this._span(y)} - 1px)`,
        };
    }

    _span(v) {
        return `${v} * (100% + 2px)`;
    }

    /** Ставит точку и её «ниточку»: линия идёт от верхней рамки до центра точки. */
    _place(el, thread, x, y) {
        const pos = this._posCss(x, y);
        Object.assign(el.style, pos);
        thread.style.cssText = `left: ${pos.left}; height: max(0px, ${this._span(y)} - 1px);`;
    }

    /** point === null — спрятать точку-предпросмотр (указатель ушёл с прямоугольника). */
    _placeGhost(point) {
        const shown = point !== null;
        this._els.ghost.classList.toggle("visible", shown);
        this._els.threadGhost.classList.toggle("visible", shown);
        if (point) this._place(this._els.ghost, this._els.threadGhost, point[0], point[1]);
    }

    _setPoint(x, y, emitInput) {
        x = this._round(x, this._x);
        y = this._round(y, this._y);
        if (x === this._x && y === this._y) {
            this._render();
            return;
        }
        // Атрибуты — источник состояния: их запись обновит _x/_y в attributeChangedCallback.
        this.setAttribute("x", String(x));
        this.setAttribute("y", String(y));
        this._render();
        if (emitInput) this.emit("input", { x: this.x, y: this.y });
    }

    _format(v) {
        return v.toFixed(this._decimals);
    }

    _render() {
        if (!this._els) return;

        const coords = `x ${this._format(this._x)}, y ${this._format(this._y)}`;
        this._els.value.textContent = `${this._format(this._x)}, ${this._format(this._y)}`;
        this._place(this._els.dot, this._els.thread, this._x, this._y);

        const label = this.getAttribute("label");
        this._els.label.textContent = label ?? "";
        this._els.header.style.display = label ? "" : "none";

        this.setAttribute("aria-valuenow", String(this._x));
        this.setAttribute("aria-valuetext", coords);
        if (label) this.setAttribute("aria-label", label);
    }
}

defineElement("q0ui-point-picker", Q0PointPicker);
