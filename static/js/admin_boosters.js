/**
 * Бустеры Boosty (/admin/boosters): ручной реестр платящих пользователей —
 * таблица с тумблерами, добавление, правка и удаление (docs/boosty.md).
 *
 * Данные — /api/admin/boosters (HTTP Basic: браузер сам шлёт учётные данные,
 * сохранённые при входе на страницу). Строку адресует `user_id` — он же первичный
 * ключ таблицы. Тумблеры таблицы сохраняются сразу (bindSettingSwitches), ошибка
 * возвращает тумблер в прежнее положение. Поиск и фильтр «Подписан» — на клиенте:
 * реестр целиком приходит одним списком.
 * Инициализация защищена от отсутствия элементов: tests/front/test_js_syntax.py
 * импортирует модуль на пустой странице.
 */
import { bindSettingSwitches } from "./ui/bindings.js";

const API = "/api/admin/boosters";
const JSON_HEADERS = { "Content-Type": "application/json" };
const FLAG_LABELS = { is_subscribed: "Подписан", water_bundle: "Бандл «Вода»" };
const el = (id) => document.getElementById(id);

// Строки реестра в порядке сервера (свежие сверху). Сохранённый тумблер обновляет
// свою строку на месте — таблица не пересортировывается под рукой; порядок с сервера
// возвращается при перезагрузке реестра.
let boosters = [];
// user_id строки, открытой в форме правки; null — форма добавляет.
let editingUserId = null;

// API отдаёт naive-UTC ISO без суффикса Z; new Date() парсит такое как
// локальное время — дописываем Z, иначе время сдвинуто на таймзону браузера.
function parseDate(value) {
    if (!value) return null;
    const s = String(value);
    return new Date(/Z|[+-]\d{2}:?\d{2}$/.test(s) ? s : s + "Z");
}

function formatDate(value) {
    const d = parseDate(value);
    if (!d || isNaN(d.getTime())) return "—";
    return d.toLocaleString("ru-RU", { day: "2-digit", month: "2-digit", year: "2-digit", hour: "2-digit", minute: "2-digit" });
}

/** fetch → JSON; на неудачном ответе и обрыве сети — Error с текстом для уведомления. */
async function request(path, options) {
    let response;
    try {
        response = await fetch(`${API}${path}`, { credentials: "same-origin", headers: JSON_HEADERS, ...options });
    } catch (error) {
        console.error(error);
        throw new Error("Сервер не отвечает.");
    }
    const data = await response.json().catch(() => null);
    if (!response.ok) {
        // 422 отдаёт detail массивом объектов ошибок валидации
        const detail = Array.isArray(data && data.detail) ? "Некорректные данные: проверьте поля формы." : data && data.detail;
        throw new Error(detail || "Ошибка при выполнении запроса.");
    }
    return data;
}

// ── Таблица ────────────────────────────────────────────────────────────────

function matches(booster) {
    if (el("boostersOnlySubscribed").checked && !booster.is_subscribed) return false;
    const query = el("boostersSearch").value.trim().toLowerCase();
    if (!query) return true;
    return [booster.user.login, booster.boosty_name].some((value) => value && value.toLowerCase().includes(query));
}

function textCell(value, className) {
    const td = document.createElement("td");
    if (value) {
        td.textContent = value;
        if (className) td.className = className;
        return td;
    }
    const dash = document.createElement("span");
    dash.className = "boosters-muted";
    dash.textContent = "—";
    td.append(dash);
    return td;
}

function userCell(booster) {
    const td = document.createElement("td");
    const wrap = document.createElement("div");
    wrap.className = "boosters-user";
    const avatar = document.createElement("img");
    avatar.src = booster.user.avatar_url;
    avatar.alt = "";
    avatar.className = "boosters-avatar";
    avatar.loading = "lazy";
    const link = document.createElement("a");
    link.href = `/profile/${encodeURIComponent(booster.user.login)}`;
    link.target = "_blank";
    link.rel = "noopener";
    link.textContent = booster.user.login;
    wrap.append(avatar, link);
    td.append(wrap);
    return td;
}

function flagCell(booster, name) {
    const td = document.createElement("td");
    const control = document.createElement("q0ui-switch");
    // name у q0ui-switch — только геттер, поэтому атрибутами
    control.setAttribute("name", name);
    control.setAttribute("aria-label", FLAG_LABELS[name]);
    control.setAttribute("title", FLAG_LABELS[name]);
    control.dataset.userId = String(booster.user_id);
    control.checked = Boolean(booster[name]);
    td.append(control);
    return td;
}

function actionsCell(booster) {
    const td = document.createElement("td");
    td.className = "boosters-actions";
    const edit = document.createElement("button");
    edit.type = "button";
    edit.className = "secondary small";
    edit.textContent = "Изменить";
    edit.addEventListener("click", () => startEdit(booster.user_id));
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "danger small";
    remove.textContent = "Удалить";
    remove.addEventListener("click", () => removeBooster(booster.user_id, remove));
    td.append(edit, remove);
    return td;
}

function buildRow(booster) {
    const row = document.createElement("tr");
    row.dataset.userId = String(booster.user_id);
    row.append(
        userCell(booster),
        textCell(booster.boosty_name),
        flagCell(booster, "is_subscribed"),
        flagCell(booster, "water_bundle"),
        textCell(booster.note, "boosters-note"),
        textCell(formatDate(booster.updated_at), "boosters-updated"),
        actionsCell(booster),
    );
    return row;
}

function render() {
    const rows = boosters.filter(matches);
    el("boostersTableBody").replaceChildren(...rows.map(buildRow));
    el("boostersTable").hidden = rows.length === 0;
    const state = el("boostersState");
    state.hidden = rows.length > 0;
    state.textContent =
        boosters.length === 0 ? "В реестре пока никого нет — добавьте первого бустера формой выше." : "Ничего не найдено.";
    el("boostersCount").textContent =
        boosters.length === 0
            ? ""
            : rows.length === boosters.length
              ? `Записей: ${boosters.length}`
              : `Показано: ${rows.length} из ${boosters.length}`;
}

async function load() {
    const state = el("boostersState");
    state.classList.remove("boosters-error");
    state.textContent = "Загрузка…";
    // Перечитывание после правки: старые строки остаются на месте, подпись под ними не нужна
    state.hidden = boosters.length > 0;
    try {
        boosters = await request("");
        render();
    } catch (error) {
        el("boostersTable").hidden = true;
        state.hidden = false;
        state.classList.add("boosters-error");
        state.textContent = `Не удалось загрузить реестр: ${error.message}`;
    }
}

/** Тумблер таблицы: сохраняется сразу, одним флагом; ошибка возвращает его назад. */
async function saveFlag(name, checked, control) {
    const userId = Number(control.dataset.userId);
    control.disabled = true;
    try {
        const saved = await request(`/${userId}`, { method: "POST", body: JSON.stringify({ [name]: checked }) });
        boosters = boosters.map((booster) => (booster.user_id === userId ? saved : booster));
        if (editingUserId === userId) syncFormFlags(saved);
        // Строку обновляем целиком («обновлено» изменилось): фокус возвращаем в новый тумблер
        const refocus = document.activeElement === control;
        render();
        if (refocus) {
            el("boostersTableBody").querySelector(`q0ui-switch[data-user-id="${userId}"][name="${name}"]`)?.focus();
        }
        showNotification("Сохранено", `${saved.user.login}: «${FLAG_LABELS[name]}» — ${checked ? "включён" : "выключен"}.`);
    } catch (error) {
        control.checked = !checked;
        showNotification("Не удалось сохранить", error.message, true);
    } finally {
        control.disabled = false;
    }
}

async function removeBooster(userId, button) {
    const booster = boosters.find((b) => b.user_id === userId);
    if (!booster) return;
    if (!confirm(`Удалить ${booster.user.login} из реестра бустеров?\n\nПлатные функции для него выключатся.`)) return;
    button.disabled = true;
    try {
        await request(`/${userId}`, { method: "DELETE" });
        boosters = boosters.filter((b) => b.user_id !== userId);
        if (editingUserId === userId) resetForm();
        render();
        showNotification("Бустер удалён", `${booster.user.login} больше не в реестре.`);
    } catch (error) {
        showNotification("Не удалось удалить", error.message, true);
    } finally {
        button.disabled = false;
    }
}

// ── Форма: добавление и правка ─────────────────────────────────────────────

function setLoginHint(text) {
    const hint = el("boosterLoginHint");
    hint.textContent = text;
    hint.hidden = !text;
}

function syncFormFlags(booster) {
    el("boosterSubscribed").checked = booster.is_subscribed;
    el("boosterWater").checked = booster.water_bundle;
}

function resetForm() {
    editingUserId = null;
    el("boosterForm").classList.remove("editing");
    el("boosterForm").reset();
    el("boosterFormTitle").textContent = "Добавить бустера";
    el("boosterLoginField").hidden = false;
    el("boosterLogin").disabled = false;
    el("boosterSubmit").textContent = "Добавить";
    el("boosterCancel").hidden = true;
    // q0ui-switch — не элемент формы, reset() его не трогает
    syncFormFlags({ is_subscribed: false, water_bundle: false });
    setLoginHint("");
}

function startEdit(userId) {
    const booster = boosters.find((b) => b.user_id === userId);
    if (!booster) return;
    editingUserId = userId;
    el("boosterForm").classList.add("editing");
    el("boosterFormTitle").textContent = `Изменить: ${booster.user.login}`;
    // Пользователя у строки не меняют — поле логина скрыто и не участвует в отправке
    el("boosterLoginField").hidden = true;
    el("boosterLogin").disabled = true;
    el("boosterName").value = booster.boosty_name ?? "";
    el("boosterNote").value = booster.note ?? "";
    syncFormFlags(booster);
    el("boosterSubmit").textContent = "Сохранить";
    el("boosterCancel").hidden = false;
    el("boosterName").focus();
}

async function submitForm(event) {
    event.preventDefault();
    const values = {
        boosty_name: el("boosterName").value.trim() || null,
        is_subscribed: el("boosterSubscribed").checked,
        water_bundle: el("boosterWater").checked,
        note: el("boosterNote").value.trim() || null,
    };
    const button = el("boosterSubmit");
    button.disabled = true;
    try {
        if (editingUserId === null) {
            const login = el("boosterLogin").value.trim().replace(/^@/, "");
            if (!login) {
                showNotification("Добавление бустера", "Укажите логин пользователя сайта.", true);
                el("boosterLogin").focus();
                return;
            }
            const created = await request("", { method: "POST", body: JSON.stringify({ twitch_login: login, ...values }) });
            showNotification("Бустер добавлен", `${created.user.login} теперь в реестре.`);
        } else {
            await request(`/${editingUserId}`, { method: "POST", body: JSON.stringify(values) });
            showNotification("Сохранено", "Изменения внесены в реестр.");
        }
        resetForm();
        await load();
    } catch (error) {
        showNotification("Не удалось сохранить", error.message, true);
    } finally {
        button.disabled = false;
    }
}

// ── Инициализация ──────────────────────────────────────────────────────────

function init() {
    el("boosterForm").addEventListener("submit", submitForm);
    el("boosterCancel").addEventListener("click", resetForm);
    el("boostersSearch").addEventListener("input", render);
    el("boostersOnlySubscribed").addEventListener("change", render);
    // Слушатель на tbody — делегирование: строки пересобираются без переподвешивания.
    // Корень — только таблица: тумблеры формы уходят одним запросом при отправке.
    bindSettingSwitches(el("boostersTableBody"), saveFlag);
    // Текст рядом с тумблером формы переключает его (q0ui-switch — не labelable-элемент)
    document.querySelectorAll(".booster-flag").forEach((row) => {
        row.addEventListener("click", (event) => {
            if (event.target.closest("q0ui-switch")) return;
            row.querySelector("q0ui-switch")?.click();
        });
    });
    // Подсказки логина: пользователи сайта, без исключений (админ может всем)
    if (window.UserSuggest) {
        window.UserSuggest.attach(el("boosterLogin"), {
            context: "generic",
            onSelect: (item) => {
                const taken = boosters.some((booster) => booster.user.login.toLowerCase() === item.value.toLowerCase());
                setLoginHint(taken ? `${item.value} уже есть в реестре.` : "");
            },
        });
    }
    el("boosterLogin").addEventListener("input", () => setLoginHint(""));
    load();
}

if (el("boosterForm")) init();
