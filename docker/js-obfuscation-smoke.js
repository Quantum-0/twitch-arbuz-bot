'use strict';

// Smoke-проверка обфусцированных скриптов на стадии js-builder (Dockerfile).
//
// Страницы оверлеев (ИИ-стикеры, TTS, Halloween) зовут глобал connectEventSource из
// static/js/sse-reconnect.js, а обфускатор получает файлы по одному. Если новая версия
// обфускатора спрячет глобал или сломает модуль, узнали бы только на проде — оверлеи
// молчали бы после каждого переката. Поэтому модуль в обфусцированном виде грузится в
// изолированный контекст с заглушкой EventSource, и его сценарий прогоняется целиком:
// сборка падает здесь, а не на проде.
//
//     node js-obfuscation-smoke.js <каталог с обфусцированными скриптами>

const fs = require('fs');
const path = require('path');
const vm = require('vm');

const scriptsDir = process.argv[2];
const created = []; // все созданные заглушкой соединения, по порядку
const timers = []; // отложенные вызовы setTimeout: { fn, ms }

const sandbox = {
    console: { warn() {}, error() {} },
    EventSource: class {
        static CONNECTING = 0;
        static OPEN = 1;
        static CLOSED = 2;

        constructor(url) {
            this.url = url;
            this.readyState = 0;
            this.closed = false;
            created.push(this);
        }

        close() {
            this.readyState = 2;
            this.closed = true;
        }
    },
    setTimeout(fn, ms) {
        timers.push({ fn, ms });
        return timers.length;
    },
    clearTimeout() {},
};
sandbox.window = sandbox; // в странице window — это глобальный объект
vm.createContext(sandbox);

function fail(message) {
    console.error(`js-obfuscation-smoke: ${message}`);
    process.exit(1);
}

let source;
try {
    source = fs.readFileSync(path.join(scriptsDir, 'sse-reconnect.js'), 'utf8');
} catch (error) {
    fail(`в каталоге ${scriptsDir} нет sse-reconnect.js: ${error && error.message ? error.message : error}`);
}
try {
    vm.runInContext(source, sandbox, { filename: 'sse-reconnect.js' });
} catch (error) {
    fail(`sse-reconnect.js не исполняется: ${error && error.message ? error.message : error}`);
}

const connect = sandbox.window.connectEventSource;
if (typeof connect !== 'function') fail('глобал connectEventSource не виден другим скриптам страницы');
const delays = connect.delays;
if (!Array.isArray(delays) || delays.length === 0 || !delays.every((delay) => delay > 0)) {
    fail('connectEventSource.delays — не непустой список положительных пауз');
}

const SSE_URL = '/sse/1/test';
const events = [];
const handle = connect(SSE_URL, {
    onopen: () => events.push('open'),
    onmessage: (event) => events.push(event.data),
});

if (created.length !== 1 || created[0].url !== SSE_URL) fail('соединение при старте не создано');

// Обрыв сети (CONNECTING): браузер переподключается сам — модуль бездействует.
created[0].readyState = 0;
created[0].onerror();
if (timers.length !== 0) fail('на обрыв сети (CONNECTING) модуль сам запланировал переподключение');

// HTTP-ошибка (CLOSED): мёртвое соединение закрыто, новая попытка — через первую паузу.
created[0].readyState = 2;
created[0].onerror();
if (timers.length !== 1) fail('на HTTP-ошибку (CLOSED) не запланировано ровно одно переподключение');
if (created[0].closed !== true) fail('мёртвое соединение не закрыто через close()');
if (timers[0].ms !== delays[0] * 1000) fail(`первая пауза ${timers[0].ms} мс вместо ${delays[0] * 1000} мс`);

timers[0].fn(); // таймер сработал
if (created.length !== 2 || created[1].url !== SSE_URL) fail('после паузы соединение не пересоздано');

// Колбэки старого соединения глушатся, нового — работают.
created[0].onmessage({ data: 'старое' });
created[0].onopen();
created[1].onopen();
created[1].onmessage({ data: 'новое' });
if (events.join(',') !== 'open,новое') fail(`события пришли не только от действующего соединения: ${events.join(',')}`);

// close() закрывает соединение; ошибка после него ничего не переподключает.
handle.close();
created[1].readyState = 2;
created[1].onerror();
if (created[1].closed !== true) fail('close() не закрыл действующее соединение');
if (timers.length !== 1 || created.length !== 2) fail('после close() запланировано переподключение');

console.log(`js-obfuscation-smoke: sse-reconnect.js после обфускации работает (паузы ${delays.join('/')} с)`);
