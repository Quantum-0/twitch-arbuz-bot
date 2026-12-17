/* История загрузки клипов в Telegram: таблица с курсорной пагинацией (/clips-history). */
(() => {
    "use strict";

    const PAGE_SIZE = 30;

    const STATUS_LABELS = {
        pending: "В очереди",
        sent: "Отправляется…",
        success: "Загружено",
        failed: "Не доставлено",
    };

    // Длина тихой строки с ошибкой под бейджем: полный текст остаётся в title.
    const ERROR_PREVIEW_LENGTH = 80;

    const el = (id) => document.getElementById(id);

    function esc(text) {
        const div = document.createElement("div");
        div.textContent = text == null ? "" : String(text);
        // innerHTML сериализует только & < > — кавычки экранируем отдельно:
        // результат подставляется в HTML-атрибуты (title="...")
        return div.innerHTML.replace(/"/g, "&quot;").replace(/'/g, "&#39;");
    }

    // API отдаёт naive-UTC ISO без суффикса Z; new Date() парсит такое как
    // локальное время — дописываем Z (как в balance_history.js).
    function parseUtc(value) {
        if (!value) return null;
        const s = String(value);
        const d = new Date(/Z|[+-]\d{2}:?\d{2}$/.test(s) ? s : s + "Z");
        return isNaN(d.getTime()) ? null : d;
    }

    function formatDate(value) {
        const d = parseUtc(value);
        if (!d) return "—";
        return d.toLocaleString("ru-RU", {
            day: "2-digit", month: "2-digit", year: "2-digit", hour: "2-digit", minute: "2-digit",
        });
    }

    // Ссылками рендерим только https — http-строки и прочий мусор остаются текстом.
    function isHttpsLink(value) {
        return typeof value === "string" && value.startsWith("https://") && value.length > 8;
    }

    function externalLink(href, inner) {
        return `<a href="${esc(href)}" target="_blank" rel="noopener">${inner}</a>`;
    }

    function titleCell(row) {
        const note = row.kind === "highlight" ? `<div class="clips-kind-note">Яркий момент</div>` : "";
        if (isHttpsLink(row.url)) {
            return `${externalLink(row.url, esc(row.title))}${note}`;
        }
        return `${esc(row.title)}${note}`;
    }

    function previewCell(row) {
        if (isHttpsLink(row.thumbnail_url)) {
            return (
                `<img class="clips-preview" src="${esc(row.thumbnail_url)}" loading="lazy" `
                + `referrerpolicy="no-referrer" alt="">`
            );
        }
        return `<div class="clips-preview-placeholder" aria-hidden="true"></div>`;
    }

    function uploadedCell(row) {
        if (!row.uploaded_at) return "—";
        if (isHttpsLink(row.message_link)) {
            return externalLink(row.message_link, esc(formatDate(row.uploaded_at)));
        }
        return esc(formatDate(row.uploaded_at));
    }

    function truncate(text) {
        return text.length > ERROR_PREVIEW_LENGTH ? `${text.slice(0, ERROR_PREVIEW_LENGTH)}…` : text;
    }

    function statusCell(row) {
        const label = STATUS_LABELS[row.status] || row.status;
        let html = `<span class="clips-type-badge ${esc(row.status)}">${esc(label)}</span>`;
        if (row.status === "failed" && row.error) {
            const error = String(row.error);
            html += `<div class="clips-status-details" title="${esc(error)}">${esc(truncate(error))}</div>`;
        }
        if (row.status === "pending") {
            if (row.attempts > 1) {
                html += `<div class="clips-status-details">Попытка ${Number(row.attempts)}</div>`;
            }
            const retry = parseUtc(row.next_attempt_at);
            // «Повтор» показываем только пока он реально в будущем: прошло — строку
            // уже забрал поллер, и «Повтор: … вчера» только путал бы.
            if (retry && retry.getTime() > Date.now()) {
                html += `<div class="clips-status-details">Повтор: ${esc(formatDate(row.next_attempt_at))}</div>`;
            }
        }
        return html;
    }

    function renderRow(row) {
        return `<tr>
            <td>${previewCell(row)}</td>
            <td>${titleCell(row)}</td>
            <td>${esc(row.creator_name || "—")}</td>
            <td>${esc(formatDate(row.twitch_created_at))}</td>
            <td>${uploadedCell(row)}</td>
            <td>${statusCell(row)}</td>
        </tr>`;
    }

    let nextCursor = null;
    let loading = false;

    async function loadPage() {
        if (loading) return; // двойной клик не должен дублировать страницу
        loading = true;
        el("clipsMore").disabled = true;
        // Что-то уже показано? Тогда ошибка следующей страницы не должна прятать таблицу.
        const hasRows = el("clipsTableBody").children.length > 0;
        const params = new URLSearchParams({limit: String(PAGE_SIZE)});
        if (nextCursor) params.set("before_id", String(nextCursor));
        try {
            const resp = await fetch(`/api/user/telegram/clips?${params}`, {
                headers: {Accept: "application/json"},
                credentials: "same-origin",
            });
            if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
            const data = await resp.json();

            el("clipsLoading").hidden = true;
            el("clipsError").hidden = true;
            el("clipsTable").hidden = false;
            el("clipsTableBody").insertAdjacentHTML("beforeend", data.items.map(renderRow).join(""));
            el("clipsEmpty").hidden = data.items.length > 0 || el("clipsTableBody").children.length > 0;
            nextCursor = data.next_cursor;
            el("clipsMore").hidden = nextCursor == null;
        } catch (e) {
            el("clipsLoading").hidden = true;
            if (hasRows) {
                // Строки остаются на месте, ошибка — отдельно; «Показать ещё» (курсор не
                // сдвинулся) даёт повторить.
                el("clipsError").textContent = "Не удалось загрузить следующую страницу. Нажмите «Показать ещё», чтобы повторить.";
                el("clipsError").hidden = false;
            } else {
                el("clipsEmpty").hidden = false;
                el("clipsEmpty").textContent = "Не удалось загрузить историю.";
            }
        } finally {
            loading = false;
            el("clipsMore").disabled = false;
        }
    }

    function init() {
        el("clipsMore").addEventListener("click", loadPage);
        loadPage();
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", init);
    } else {
        init();
    }
})();
