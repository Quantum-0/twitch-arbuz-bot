/* Рейтинги трусов: страницы /pants (глобальная) и /pants/<канал>.
   Одна страница = один набор DOM-контейнеров; определяем режим по data-атрибуту. */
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

    function topTable(entries) {
        if (!entries || !entries.length) return `<div class="pants-empty">Пока пусто</div>`;
        const rows = entries
            .map(
                (e, i) => `<tr>
                    <td>${i + 1}.</td>
                    <td><a href="https://twitch.tv/${esc(e.login)}" target="_blank" rel="noopener">${esc(e.display_name)}</a></td>
                    <td class="pants-count">${esc(e.count)}</td>
                </tr>`
            )
            .join("");
        return `<table class="pants-table"><thead><tr><th></th><th>Чаттер</th><th>Трусов</th></tr></thead><tbody>${rows}</tbody></table>`;
    }

    function transfersTable(items) {
        if (!items || !items.length) return `<div class="pants-empty">Пока пусто</div>`;
        const rows = items
            .map(
                (t) => `<tr>
                    <td>${esc(formatDate(t.created_at))}</td>
                    <td><a href="https://twitch.tv/${esc(t.target_login)}" target="_blank" rel="noopener">${esc(t.target_display_name)}</a></td>
                    <td><a href="https://twitch.tv/${esc(t.winner_login)}" target="_blank" rel="noopener">${esc(t.winner_display_name)}</a></td>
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
                    <td><span class="pants-channel-cell">${
                        c.avatar_url
                            ? `<img class="pants-channel-avatar" src="${esc(c.avatar_url)}" alt="" loading="lazy">`
                            : ""
                    }<a href="/pants/${esc(c.login)}">${esc(c.login)}</a></span></td>
                    <td class="pants-count">${esc(c.total != null ? c.total : c.count)}</td>
                    ${withMonth ? `<td class="pants-count">${esc(c.month)}</td>` : ""}
                </tr>`
            )
            .join("");
        return `<table class="pants-table"><thead><tr><th>Канал</th><th>Трусов</th>${
            withMonth ? "<th>За 30 дней</th>" : ""
        }</tr></thead><tbody>${body}</tbody></table>`;
    }

    async function loadTop(containerId, params) {
        const query = new URLSearchParams({kind: params.kind, period: params.period, limit: String(params.limit || 10)});
        const scope = params.channel ? `/channels/${encodeURIComponent(params.channel)}` : "/global";
        try {
            const data = await api(`${scope}/top?${query}`);
            el(containerId).innerHTML = topTable(data.items);
        } catch (e) {
            el(containerId).innerHTML = `<div class="pants-empty">Не удалось загрузить</div>`;
        }
    }

    async function loadChannelPage(channel) {
        api(`/channels/${encodeURIComponent(channel)}/totals`)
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

        api(`/channels/${encodeURIComponent(channel)}/recent?limit=20`)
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
                            <td><a href="https://twitch.tv/${esc(t.target_login)}" target="_blank" rel="noopener">${esc(t.target_display_name)}</a></td>
                            <td><a href="https://twitch.tv/${esc(t.winner_login)}" target="_blank" rel="noopener">${esc(t.winner_display_name)}</a></td>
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

        loadTop("pantsTopStolenMonth", {channel, kind: "stolen", period: "month"}).catch(() => {});
        loadTop("pantsTopStolenAll", {channel, kind: "stolen", period: "all"}).catch(() => {});
        loadTop("pantsTopLostMonth", {channel, kind: "lost", period: "month"}).catch(() => {});
        loadTop("pantsTopLostAll", {channel, kind: "lost", period: "all"}).catch(() => {});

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

    async function loadGlobalPage() {
        api("/global/totals")
            .then((data) => {
                el("pantsBigNumber").textContent = data.total;
                el("pantsGlobalMonth").textContent = data.month;
            })
            .catch(() => {
                el("pantsBigNumber").textContent = "?";
            });

        const tops = [
            ["pantsTopStolenMonth", "stolen", "month"],
            ["pantsTopStolen90d", "stolen", "90d"],
            ["pantsTopStolenAll", "stolen", "all"],
            ["pantsTopLostMonth", "lost", "month"],
            ["pantsTopLost90d", "lost", "90d"],
            ["pantsTopLostAll", "lost", "all"],
        ];
        for (const [id, kind, period] of tops) {
            loadTop(id, {kind, period, limit: 20}).catch(() => {});
        }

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
                            <td><span class="pants-channel-cell">${
                                c.avatar_url
                                    ? `<img class="pants-channel-avatar" src="${esc(c.avatar_url)}" alt="" loading="lazy">`
                                    : ""
                            }<a href="/pants/${esc(c.login)}">${esc(c.login)}</a></span></td>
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
                    el("pantsMeSection").hidden = true;
                });
        }
    }

    function init() {
        const page = document.querySelector(".pants-page");
        if (!page) return;
        if (page.dataset.global) {
            loadGlobalPage();
        } else if (page.dataset.channel) {
            loadChannelPage(page.dataset.channel);
        }
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", init);
    } else {
        init();
    }
})();
