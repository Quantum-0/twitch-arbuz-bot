/* Рейтинги трусов: страницы /pants (глобальная), /pants/<канал> и /pants/collection/<чаттер>.
   Одна страница = один набор DOM-контейнеров; определяем режим по data-атрибуту.
   Топы переключаются периодом (30 дней / 90 дней / всё время) — данные кэшируются.
   Имя чаттера всегда ведёт на его коллекцию (/pants/collection/<login>), а не на twitch:
   на коллекции есть кнопка перехода на twitch. */
(() => {
    "use strict";

    const el = (id) => document.getElementById(id);

    function esc(text) {
        const div = document.createElement("div");
        div.textContent = text == null ? "" : String(text);
        return div.innerHTML.replace(/"/g, "&quot;").replace(/'/g, "&#39;");
    }

    // API отдаёт naive-UTC ISO без Z — дописываем (как в balance_history.js)
    function formatDate(value) {
        if (!value) return "—";
        const s = String(value);
        const d = new Date(/Z|[+-]\d{2}:?\d{2}$/.test(s) ? s : s + "Z");
        if (isNaN(d.getTime())) return "—";
        return d.toLocaleString("ru-RU", {day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit"});
    }

    async function api(path) {
        const resp = await fetch(`/api/pants${path}`, {headers: {Accept: "application/json"}, credentials: "same-origin"});
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        return await resp.json();
    }

    function chatterLink(login, name) {
        return `<a href="/pants/collection/${esc(login)}">${esc(name)}</a>`;
    }

    function topTable(entries) {
        if (!entries || !entries.length) return `<div class="pants-empty">Пока пусто</div>`;
        const rows = entries
            .map(
                (e, i) => `<tr>
                    <td>${i + 1}.</td>
                    <td>${chatterLink(e.login, e.display_name)}</td>
                    <td class="pants-count">${esc(e.count)}</td>
                </tr>`
            )
            .join("");
        return `<table class="pants-table"><thead><tr><th></th><th>Чаттер</th><th>Трусов</th></tr></thead><tbody>${rows}</tbody></table>`;
    }

    function channelCell(c, href, text) {
        return `<span class="pants-channel-cell">${
            c.avatar_url
                ? `<img class="pants-channel-avatar" src="${esc(c.avatar_url)}" alt="" loading="lazy">`
                : ""
        }<a href="${href}">${esc(text)}</a></span>`;
    }

    // Таблицы страницы коллекции: на каких каналах / у кого чаще всего стащено.
    // firstCell собирает первую колонку (канал с аватаркой или чаттер), счёт — с луной.
    function rankedTable(rows, firstTitle, firstCell) {
        if (!rows || !rows.length) return `<div class="pants-empty">Пока пусто</div>`;
        const body = rows
            .map(
                (row, i) => `<tr>
                    <td>${i + 1}.</td>
                    <td>${firstCell(row)}</td>
                    <td class="pants-count">🌙 ${esc(row.count)}</td>
                </tr>`
            )
            .join("");
        return `<table class="pants-table"><thead><tr><th></th><th>${firstTitle}</th><th>Стырено</th></tr></thead><tbody>${body}</tbody></table>`;
    }

    // Плитка вида в коллекции: SVG собирается в браузере из int-кодов (pants_art.js).
    function collectionTile(kind, index) {
        const svg = window.PantsArt ? window.PantsArt.svg(kind.color, kind.adj, kind.noun, index) : "";
        const label = `${kind.title} — ${kind.count} шт.`;
        return `<figure class="pants-tile" role="img" aria-label="${esc(label)}" title="${esc(label)}">${svg}</figure>`;
    }

    function transfersTable(items) {
        if (!items || !items.length) return `<div class="pants-empty">Пока пусто</div>`;
        const rows = items
            .map(
                (t) => `<tr>
                    <td>${esc(formatDate(t.created_at))}</td>
                    <td>${chatterLink(t.target_login, t.target_display_name)}</td>
                    <td>${chatterLink(t.winner_login, t.winner_display_name)}</td>
                    <td class="pants-style">${esc(t.style)}</td>
                </tr>`
            )
            .join("");
        return `<table class="pants-table"><thead><tr><th>Дата</th><th>Чьи трусы</th><th>Кто забрал</th><th>Какие</th></tr></thead><tbody>${rows}</tbody></table>`;
    }

    function channelTable(rows, {withMonth}) {
        if (!rows || !rows.length) return `<div class="pants-empty">Пока пусто</div>`;
        const body = rows
            .map(
                (c) => `<tr>
                    <td>${channelCell(c, `/pants/${esc(c.login)}`, c.login)}</td>
                    <td class="pants-count">${esc(c.total != null ? c.total : c.count)}</td>
                    ${withMonth ? `<td class="pants-count">${esc(c.month)}</td>` : ""}
                </tr>`
            )
            .join("");
        return `<table class="pants-table"><thead><tr><th>Канал</th><th>Трусов</th>${
            withMonth ? "<th>За 30 дней</th>" : ""
        }</tr></thead><tbody>${body}</tbody></table>`;
    }

    // ── Топы с переключателем периода ────────────────────────────────────────

    const topCache = new Map(); // `${scope}|${period}` -> {stolen, lost}

    function renderTops(scope, period) {
        const cached = topCache.get(`${scope}|${period}`);
        if (!cached) return;
        el("pantsTopStolen").innerHTML = topTable(cached.stolen);
        el("pantsTopLost").innerHTML = topTable(cached.lost);
    }

    async function loadTops(scope, period, limit) {
        if (topCache.has(`${scope}|${period}`)) {
            renderTops(scope, period);
            return;
        }
        const query = new URLSearchParams({kind: "stolen", period, limit: String(limit)});
        try {
            const [stolen, lost] = await Promise.all([
                api(`${scope}/top?${query}`),
                api(`${scope}/top?${new URLSearchParams({kind: "lost", period, limit: String(limit)})}`),
            ]);
            topCache.set(`${scope}|${period}`, {stolen: stolen.items, lost: lost.items});
            renderTops(scope, period);
        } catch (e) {
            el("pantsTopStolen").innerHTML = `<div class="pants-empty">Не удалось загрузить</div>`;
            el("pantsTopLost").innerHTML = `<div class="pants-empty">Не удалось загрузить</div>`;
        }
    }

    function initPeriodSwitch(scope, limit) {
        const sw = el("pantsPeriodSwitch");
        if (!sw) return;
        sw.addEventListener("click", (event) => {
            const btn = event.target.closest("button[data-period]");
            if (!btn || btn.classList.contains("active")) return;
            sw.querySelectorAll("button[data-period]").forEach((b) => {
                b.classList.toggle("active", b === btn);
                b.setAttribute("aria-selected", b === btn ? "true" : "false");
            });
            loadTops(scope, btn.dataset.period, limit);
        });
        loadTops(scope, sw.querySelector("button[data-period].active").dataset.period, limit);
    }

    // ── Страницы ─────────────────────────────────────────────────────────────

    function loadChannelPage(channel) {
        const scope = `/channels/${encodeURIComponent(channel)}`;
        api(`${scope}/totals`)
            .then((totals) => {
                el("pantsChannelTotal").textContent = totals.channel_total;
                el("pantsChannelMonth").textContent = totals.channel_month;
                el("pantsGlobalTotal").textContent = totals.global_total;
            })
            .catch(() => {
                el("pantsChannelTotal").textContent = "?";
                el("pantsChannelMonth").textContent = "?";
                el("pantsGlobalTotal").textContent = "?";
            });

        api(`${scope}/recent?limit=20`)
            .then((data) => {
                el("pantsRecentLoading").hidden = true;
                if (!data.items.length) {
                    el("pantsRecentEmpty").hidden = false;
                    return;
                }
                el("pantsRecentTable").hidden = false;
                el("pantsRecentBody").innerHTML = data.items
                    .map(
                        (t) => `<tr>
                            <td>${esc(formatDate(t.created_at))}</td>
                            <td>${chatterLink(t.target_login, t.target_display_name)}</td>
                            <td>${chatterLink(t.winner_login, t.winner_display_name)}</td>
                            <td class="pants-style">${esc(t.style)}</td>
                        </tr>`
                    )
                    .join("");
            })
            .catch(() => {
                el("pantsRecentLoading").hidden = true;
                el("pantsRecentEmpty").hidden = false;
                el("pantsRecentEmpty").textContent = "Не удалось загрузить.";
            });

        initPeriodSwitch(scope, 10);

        if (el("pantsMeSection")) {
            api(`/me?channel=${encodeURIComponent(channel)}`)
                .then((data) => {
                    el("pantsMeSelfWins").textContent = data.self_wins;
                    el("pantsMeWon").innerHTML = transfersTable(data.won);
                    el("pantsMeLost").innerHTML = transfersTable(data.lost);
                })
                .catch(() => {
                    el("pantsMeSection").hidden = true;
                });
        }
    }

    function loadGlobalPage() {
        api("/global/totals")
            .then((data) => {
                el("pantsBigNumber").textContent = data.total;
                el("pantsGlobalMonth").textContent = data.month;
            })
            .catch(() => {
                el("pantsBigNumber").textContent = "?";
            });

        initPeriodSwitch("/global", 20);

        api("/global/collectors?limit=10")
            .then((data) => {
                el("pantsCollectorsLoading").hidden = true;
                if (!data.items.length) {
                    el("pantsCollectorsEmpty").hidden = false;
                    return;
                }
                el("pantsCollectorsTable").hidden = false;
                el("pantsCollectorsBody").innerHTML = data.items
                    .map(
                        (e, i) => `<tr>
                            <td>${i + 1}.</td>
                            <td><a href="/pants/collection/${esc(e.login)}">${esc(e.display_name)}</a></td>
                            <td class="pants-count">${esc(e.unique_kinds)}</td>
                        </tr>`
                    )
                    .join("");
            })
            .catch(() => {
                el("pantsCollectorsLoading").hidden = true;
                el("pantsCollectorsEmpty").hidden = false;
                el("pantsCollectorsEmpty").textContent = "Не удалось загрузить.";
            });

        api("/channels?limit=30")
            .then((data) => {
                el("pantsChannelsLoading").hidden = true;
                if (!data.items.length) {
                    el("pantsChannelsEmpty").hidden = false;
                    return;
                }
                el("pantsChannelsTable").hidden = false;
                el("pantsChannelsBody").innerHTML = data.items
                    .map(
                        (c) => `<tr>
                            <td>${channelCell(c, `/pants/${esc(c.login)}`, c.login)}</td>
                            <td class="pants-count">${esc(c.total)}</td>
                            <td class="pants-count">${esc(c.month)}</td>
                        </tr>`
                    )
                    .join("");
            })
            .catch(() => {
                el("pantsChannelsLoading").hidden = true;
                el("pantsChannelsEmpty").hidden = false;
                el("pantsChannelsEmpty").textContent = "Не удалось загрузить.";
            });

        if (el("pantsMeSection")) {
            api("/me/channels")
                .then((data) => {
                    el("pantsMeWon").innerHTML = channelTable(data.won, {withMonth: false});
                    el("pantsMeLost").innerHTML = channelTable(data.lost, {withMonth: false});
                })
                .catch(() => {
                    // Прячем только таблицы: кнопка «Моя коллекция» от /me/channels не зависит
                    el("pantsMeTables").hidden = true;
                });
        }
    }

    function loadCollectionPage(login) {
        api(`/collection/${encodeURIComponent(login)}`)
            .then((data) => {
                el("pantsCollectionTotal").textContent = data.total;
                el("pantsCollectionKinds").textContent = data.unique_kinds;
                el("pantsCollectionViewers").textContent = data.unique_targets;
                el("pantsCollectionStreamers").textContent = data.streamers_pants;
                el("pantsCollectionStolen").innerHTML = rankedTable(data.channels_stolen, "Канал", (c) =>
                    channelCell(c, `/pants/${esc(c.login)}`, c.login)
                );
                el("pantsCollectionTargets").innerHTML = rankedTable(data.targets, "Чаттер", (t) =>
                    chatterLink(t.login, t.display_name)
                );
                const kinds = data.kinds || [];
                el("pantsCollectionGrid").innerHTML = kinds.map(collectionTile).join("");
                el("pantsCollectionEmpty").hidden = kinds.length > 0;
            })
            .catch(() => {
                el("pantsCollectionTotal").textContent = "?";
                for (const id of ["pantsCollectionKinds", "pantsCollectionViewers", "pantsCollectionStreamers"]) {
                    el(id).textContent = "?";
                }
                el("pantsCollectionStolen").innerHTML = `<div class="pants-empty">Не удалось загрузить</div>`;
                el("pantsCollectionTargets").innerHTML = `<div class="pants-empty">Не удалось загрузить</div>`;
                el("pantsCollectionEmpty").hidden = false;
                el("pantsCollectionEmpty").textContent = "Не удалось загрузить.";
            });
    }

    function init() {
        const page = document.querySelector(".pants-page");
        if (!page) return;
        if (page.dataset.global) {
            loadGlobalPage();
        } else if (page.dataset.channel) {
            loadChannelPage(page.dataset.channel);
        } else if (page.dataset.collection) {
            loadCollectionPage(page.dataset.collection);
        }
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", init);
    } else {
        init();
    }
})();
