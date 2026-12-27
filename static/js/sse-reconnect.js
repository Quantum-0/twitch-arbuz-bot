'use strict';

/* ==========================================================================
   SSE-соединение, переживающее HTTP-ошибку (docs/overlays.md, «SSE-инфраструктура»).

   EventSource сам переподключается после обрыва сети, но на ответ не 200
   (502 от прокси, пока сервис перезапускается) браузер закрывает соединение
   насовсем (readyState = CLOSED) и новых попыток не делает — оверлей в OBS
   замолкает до перезагрузки источника, а награды возвращают баллы. Такое
   соединение пересоздаём сами, с нарастающей паузой.

   Классический скрипт (не модуль): страницы оверлеев — инлайн-скрипты шаблонов
   и другие классические скрипты (halloween-overlay.js) — зовут глобал
   connectEventSource:

       const sse = connectEventSource(url, {
           onopen: () => {},        // соединение открыто (и после переподключения)
           onmessage: (event) => {},
       });
       sse.close();                // закрыть и отменить отложенное переподключение
   ========================================================================== */

function connectEventSource(url, handlers) {
  const onopen = (handlers && handlers.onopen) || null;
  const onmessage = (handlers && handlers.onmessage) || null;

  let current = null; // действующее соединение: колбэки остальных игнорируем
  let step = 0; // индекс паузы в connectEventSource.delays
  let timer = 0; // отложенное переподключение
  let closed = false; // close() вызван — больше не подключаемся

  // Отложенная попытка: пауза растёт с каждой ошибкой до потолка, на open сбрасывается.
  function scheduleReconnect() {
    const delay = connectEventSource.delays[Math.min(step, connectEventSource.delays.length - 1)];
    timer = setTimeout(connect, delay * 1000);
    step = Math.min(step + 1, connectEventSource.delays.length - 1);
    return delay;
  }

  function connect() {
    if (closed) return;
    let es;
    try {
      es = new EventSource(url);
    } catch (err) {
      // Некорректный адрес (схема, синтаксис) браузер отвергает синхронно: без обработки
      // исключение оборвало бы переподключения и осталось бы без лога. Только имя ошибки:
      // в адресе может быть ключ доступа.
      console.error(`[sse-reconnect] соединение не открыто (${err && err.name ? err.name : "Error"}), повтор через ${scheduleReconnect()} с`);
      return;
    }
    current = es;

    es.onopen = () => {
      if (closed || es !== current) return;
      step = 0;
      if (onopen) onopen();
    };

    es.onmessage = (event) => {
      if (closed || es !== current) return;
      if (onmessage) onmessage(event);
    };

    es.onerror = () => {
      // CONNECTING — браузер переподключается сам; CLOSED — только мы.
      if (closed || es !== current || es.readyState !== EventSource.CLOSED) return;
      es.close();
      // Повторная ошибка того же соединения уже ничего не запланирует.
      current = null;
      // Адрес в лог не пишем: в ссылке канала может быть ключ доступа.
      console.warn(`[sse-reconnect] соединение закрыто браузером, повтор через ${scheduleReconnect()} с`);
    };
  }

  connect();

  return {
    close() {
      closed = true;
      clearTimeout(timer);
      if (current) current.close();
    },
  };
}

// Явно в window: страницы оверлеев зовут глобал по имени, а прод-сборка обфусцирует
// этот файл отдельно от них — имя не должно зависеть от настроек обфускатора.
window.connectEventSource = connectEventSource;

// Пауза перед переподключением, секунды: каждая следующая ошибка ждёт дольше,
// после открытия соединения счётчик сбрасывается. Потолок 15 с: пока оверлей
// не подключён, сервер не проводит награды и возвращает баллы, поэтому долго
// ждать нельзя; попытка — один дешёвый HTTP-запрос.
connectEventSource.delays = [2, 4, 8, 15];
