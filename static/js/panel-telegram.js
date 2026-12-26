/**
 * Логика секции Telegram-интеграции на /panel (вынесена из инлайн-скрипта
 * templates/panel/telegram.html).
 *
 * Загрузка/сохранение настроек, подключение/отключение чатов. Каждый блок
 * (стрим/клипы/стикеры) опционален: у не-бета пользователей блока клипов нет —
 * отсутствующие элементы просто пропускаются, а не роняют всю инициализацию
 * (так вёл себя старый инлайн-скрипт: TypeError внутри try глотался, и
 * остальные контролы оставались мёртвыми).
 *
 * Тумблеры — q0ui-switch, радио и шаблоны — нативные элементы.
 *
 * Кнопки под постом о начале стрима и под сообщением об окончании — поля-списки
 * «Текст | ссылка»; они идут в запрос только кнопкой «Сохранить шаблоны и кнопки» и только
 * если поле меняли: тумблеры и радио не должны срываться из-за недописанного черновика списка.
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

// Значения полей кнопок на момент загрузки (id поля → показанное значение): пока поле не меняли,
// в запрос его не кладём.
const buttonsShown = new Map();

const byId = (id) => document.getElementById(id);

/** Название подключённого чата или статус «не подключён». */
function chatTitle(data, prefix) {
    return data[`${prefix}_chat_title`] || (data[`${prefix}_chat_id`] ? "подключён" : "не подключён");
}

/** Заполнить строку чата и кнопки подключения/отключения одной секции. */
function applyChatSection(prefix, data) {
    const chatLabel = byId(`tg-${prefix}-chat`);
    if (chatLabel) chatLabel.textContent = chatTitle(data, prefix);

    const connectBtns = byId(`tg-${prefix}-connect-btns`);
    if (connectBtns) connectBtns.hidden = Boolean(data[`${prefix}_chat_id`]);

    const disconnectBtn = byId(`tg-${prefix}-disconnect-btn`);
    if (disconnectBtn) disconnectBtn.hidden = !data[`${prefix}_chat_id`];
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
}

/** Значение шаблона к отправке: undefined, если совпадает с дефолтом. */
function templatePayload(id, fallback) {
    const field = byId(id);
    if (!field) return undefined;
    const value = field.value;
    return value === undefined || value.trim() === fallback.trim() ? undefined : value;
}

/** `withButtons` — сохранение кнопкой «Сохранить шаблоны и кнопки»: поле кнопок меняли — оно уходит в запрос. */
async function saveSettings(withButtons = false) {
    const checkedOf = (id) => {
        const el = byId(id);
        return el ? el.checked : undefined;
    };
    const radioValue = (name) => document.querySelector(`input[name="${name}"]:checked`)?.value;

    const body = {};
    const streamEnabled = checkedOf("tg-stream-notif-toggle");
    const linkPreviewEnabled = checkedOf("tg-link-preview-toggle");
    const clipsEnabled = checkedOf("tg-clips-toggle");
    const stickersEnabled = checkedOf("tg-stickers-toggle");
    if (streamEnabled !== undefined) body.stream_notification_enabled = streamEnabled;
    if (linkPreviewEnabled !== undefined) body.stream_link_preview_enabled = linkPreviewEnabled;
    if (clipsEnabled !== undefined) body.clips_enabled = clipsEnabled;
    if (stickersEnabled !== undefined) body.stickers_enabled = stickersEnabled;

    const offlineBehavior = radioValue("tg-offline-behavior");
    const restartBehavior = radioValue("tg-restart-behavior");
    const clipsDelivery = radioValue("tg-clips-delivery");
    const clipsOrientation = radioValue("tg-clips-orientation");
    const stickersMode = radioValue("tg-stickers-mode");
    if (offlineBehavior) body.stream_offline_behavior = offlineBehavior;
    if (restartBehavior) body.stream_restart_behavior = restartBehavior;
    if (clipsDelivery) body.clips_delivery = clipsDelivery;
    if (clipsOrientation) body.clips_orientation = clipsOrientation;
    if (stickersMode) body.stickers_mode = stickersMode;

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
        showNotification(result.title, result.message, !resp.ok);
        if (resp.ok) {
            // Сохранённые списки снова «нетронутые» — пока поле не поменяют.
            for (const { id, setting } of TG_BUTTON_FIELDS) {
                if (body[setting] !== undefined) buttonsShown.set(id, body[setting]);
            }
        }
    } catch (e) {
        showNotification("Ошибка", "Не удалось сохранить настройки", true);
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

function initTelegramSection() {
    // Страницы разделов панели грузят этот модуль все вместе — без TG-секции
    // выходим сразу, не дёргая settings-API впустую.
    if (!document.getElementById("telegram-panel")) return;

    // Тумблеры и радио автосохраняются, шаблоны и кнопки — кнопкой «Сохранить шаблоны и кнопки».
    document.querySelectorAll("#telegram-panel q0ui-switch").forEach((control) => {
        control.addEventListener("change", () => void saveSettings());
    });
    document.querySelectorAll("#telegram-panel input[type='radio']").forEach((radio) => {
        radio.addEventListener("change", () => void saveSettings());
    });

    document.querySelectorAll("[data-tg-connect]").forEach((btn) => {
        btn.addEventListener("click", () => void connectChat(btn.dataset.tgConnect, btn.dataset.tgChat));
    });
    document.querySelectorAll("[data-tg-disconnect]").forEach((btn) => {
        btn.addEventListener("click", () => void disconnectChat(btn.dataset.tgDisconnect));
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
