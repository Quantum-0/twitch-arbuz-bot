/* Админ-панель (/admin): бета-тестеры + пополнение баланса стримера + сброс кэша Redis. */
(() => {
    "use strict";

    const el = (id) => document.getElementById(id);

    async function addToBetaTest() {
        const input = el("twitchLoginInput");
        const status = el("statusMessage");
        const twitchLogin = input.value.trim();

        if (!twitchLogin) {
            status.textContent = "Пожалуйста, введите Twitch логин.";
            status.style.color = "orange";
            return;
        }

        try {
            const response = await fetch(`/api/admin/add_to_beta_test?twitch_login=${encodeURIComponent(twitchLogin)}`, {
                method: "POST",
            });

            const data = await response.json();

            if (data.success === 1) {
                status.textContent = `Пользователь "${twitchLogin}" успешно добавлен в бета-тестеры.`;
                status.style.color = "green";
                input.value = "";
            } else {
                status.textContent = `Не удалось добавить пользователя "${twitchLogin}".`;
                status.style.color = "red";
            }
        } catch (error) {
            status.textContent = "Ошибка при выполнении запроса.";
            status.style.color = "red";
            console.error(error);
        }
    }

    async function showBalance(login) {
        const status = el("depositStatus");
        try {
            const response = await fetch(`/api/admin/balance?twitch_login=${encodeURIComponent(login)}`);
            if (!response.ok) {
                status.textContent = "";
                return;
            }
            const data = await response.json();
            status.style.color = "";
            status.textContent = `Текущий баланс ${data.twitch_login}: ${data.balance}`;
        } catch (error) {
            console.error(error);
        }
    }

    async function depositBalance() {
        const login = el("depositLoginInput").value.trim().replace(/^@/, "");
        const amount = Number(el("depositAmount").value);
        const status = el("depositStatus");

        if (!login) {
            status.textContent = "Укажите логин стримера.";
            status.style.color = "orange";
            return;
        }
        if (!Number.isFinite(amount) || amount <= 0 || amount > 500) {
            status.textContent = "Укажите сумму числом от 1 до 500.";
            status.style.color = "orange";
            return;
        }

        try {
            const response = await fetch("/api/admin/balance/deposit", {
                method: "POST",
                headers: {"Content-Type": "application/json"},
                body: JSON.stringify({twitch_login: login, amount}),
            });
            const data = await response.json();
            if (!response.ok) {
                // 422 отдаёт detail массивом объектов ошибках валидации
                const detail = Array.isArray(data.detail)
                    ? "Некорректные данные: проверьте логин и сумму (1–500)."
                    : data.detail;
                status.textContent = detail || "Не удалось пополнить баланс.";
                status.style.color = "red";
                return;
            }
            if (Number(data.deposited) === 0) {
                status.style.color = "orange";
                status.textContent = `Ничего не начислено: баланс ${data.twitch_login} уже на максимуме (или сумма превышает лимит). Баланс: ${data.balance}`;
            } else {
                status.style.color = "green";
                status.textContent = `Пополнено ${data.deposited}, новый баланс ${data.twitch_login}: ${data.balance}`;
                el("depositAmount").value = "";
            }
        } catch (error) {
            status.textContent = "Ошибка при выполнении запроса.";
            status.style.color = "red";
            console.error(error);
        }
    }

    // ── Сброс кэша и стейта Redis ──────────────────────────────────────────
    // Группы и их названия рендерит сервер из реестра services/cache_reset.py.

    // Логин канала и twitch ID/логин пользователя сводятся к одному алфавиту
    const SCOPE_PATTERN = /^[a-z0-9_]{1,64}$/;
    let statsTimer = null;

    function scopeValue(id) {
        const value = el(id).value.trim().replace(/^@/, "").toLowerCase();
        return SCOPE_PATTERN.test(value) ? value : "";
    }

    function formatCount(count) {
        return count.toLocaleString("ru-RU");
    }

    async function loadCacheStats() {
        const params = new URLSearchParams();
        const channel = scopeValue("cacheResetChannel");
        const user = scopeValue("cacheResetUser");
        if (channel) params.set("channel", channel);
        if (user) params.set("user", user);
        const query = params.toString();
        let stats = null;
        try {
            const response = await fetch(`/api/admin/cache/stats${query ? `?${query}` : ""}`, {credentials: "same-origin"});
            stats = await response.json().catch(() => null);
        } catch (error) {
            console.error(error);
        }
        if (!stats || !Array.isArray(stats.groups)) {
            document.querySelectorAll(".admin-cache-count").forEach((counter) => {
                counter.textContent = "—";
            });
            el("cacheResetStats").textContent = "";
            return;
        }
        for (const group of stats.groups) {
            el(`cacheCount-${group.id}`).textContent = group.count === null ? "—" : formatCount(group.count);
        }
        el("cacheResetStats").textContent =
            ` Всего ключей в Redis: ${formatCount(stats.total_keys)}` +
            `, из них вне сбрасываемых групп: ${formatCount(stats.other_keys)}.`;
    }

    function scheduleCacheStats() {
        clearTimeout(statsTimer);
        statsTimer = setTimeout(loadCacheStats, 300);
    }

    function selectedCacheGroups() {
        return [...document.querySelectorAll("#cacheResetGroups input:checked")].map((input) => ({
            id: input.value,
            title: input.dataset.title,
            scope: input.dataset.scope,
        }));
    }

    async function resetCache() {
        const btn = el("cacheResetBtn");
        const selected = selectedCacheGroups();
        if (selected.length === 0) {
            showNotification("Нечего сбрасывать", "Отметьте хотя бы одну группу.", true);
            return;
        }
        const channel = scopeValue("cacheResetChannel");
        const user = scopeValue("cacheResetUser");
        if (selected.some((group) => group.scope === "channel") && !channel) {
            showNotification("Не задан канал", "Укажите логин Twitch канала в поле «Канал».", true);
            return;
        }
        if (selected.some((group) => group.scope === "user") && !user) {
            showNotification("Не задан пользователь", "Укажите twitch ID или логин пользователя в поле «Пользователь».", true);
            return;
        }
        const scopeLabel = (group) =>
            group.scope === "channel" ? ` — канал ${channel}` : group.scope === "user" ? ` — ${user}` : "";
        if (!confirm(`Сбросить выбранное?\n\n${selected.map((group) => `• ${group.title}${scopeLabel(group)}`).join("\n")}`)) {
            return;
        }

        btn.disabled = true;
        try {
            const response = await fetch("/api/admin/cache/reset", {
                method: "POST",
                headers: {"Content-Type": "application/json"},
                credentials: "same-origin",
                body: JSON.stringify({groups: selected.map((group) => group.id), channel: channel || null, user: user || null}),
            });
            const data = await response.json().catch(() => null);
            if (!response.ok) {
                // 422 отдаёт detail массивом объектов ошибок валидации
                const detail = data && Array.isArray(data.detail)
                    ? "Некорректные данные: проверьте логин канала и пользователя."
                    : data && data.detail;
                showNotification("Не удалось сбросить кэш", detail || "Ошибка при выполнении запроса.", true);
                return;
            }
            showNotification(data.title, data.message);
            document.querySelectorAll("#cacheResetGroups input:checked").forEach((input) => {
                input.checked = false;
            });
        } catch (error) {
            showNotification("Не удалось сбросить кэш", "Ошибка при выполнении запроса.", true);
            console.error(error);
        } finally {
            btn.disabled = false;
        }
        await loadCacheStats();
    }

    function initCacheReset() {
        el("cacheResetBtn").addEventListener("click", resetCache);
        el("cacheResetChannel").addEventListener("input", scheduleCacheStats);
        el("cacheResetUser").addEventListener("input", scheduleCacheStats);
        loadCacheStats();
    }

    function init() {
        el("betaTestBtn").addEventListener("click", addToBetaTest);
        el("depositBtn").addEventListener("click", depositBalance);
        // Подсказки пользователей для пополнения (без исключений — админ может всем)
        if (window.UserSuggest) {
            window.UserSuggest.attach(el("depositLoginInput"), {
                context: "deposit",
                onSelect: (item) => showBalance(item.value),
            });
        }
        initCacheReset();
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", init);
    } else {
        init();
    }
})();
