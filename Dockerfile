########################################
# Stage 1 — JS obfuscation
########################################
FROM node:20-alpine AS js-builder

WORKDIR /app

RUN npm install -g javascript-obfuscator

COPY static/js ./static/js

# water.js — симуляция жидкости на горячем цикле: control-flow-flattening и
# dead-code-injection превращают её в слайд-шоу. Секретов в файле нет — отдаём как есть.
# sse-reconnect.js объявляет глобал connectEventSource для скриптов страниц оверлеев —
# этими флагами он сохраняется; renameGlobals включать нельзя.
RUN mkdir -p static_dist/js && \
    for f in static/js/*.js; do \
        if [ "$(basename "$f")" = "water.js" ]; then continue; fi; \
        javascript-obfuscator "$f" \
          --output "static_dist/js/$(basename "$f")" \
          --compact true \
          --control-flow-flattening true \
          --dead-code-injection true \
          --string-array true \
          --string-array-encoding base64 ; \
    done && \
    cp static/js/water.js static_dist/js/water.js

########################################
# Stage 2 — Python runtime
########################################
FROM python:3.11

WORKDIR /app

# Качаем нужные зависимости для запуска нейронки
RUN apt-get update && apt-get install -y --no-install-recommends \
    wget \
    libgl1 \
    libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

# Устанавливаем Poetry
RUN pip install --no-cache-dir poetry

# Копируем файлы конфигурации Poetry
COPY pyproject.toml poetry.lock ./

# Устанавливаем зависимости глобально, без виртуального окружения, с флагом --no-root
RUN poetry config virtualenvs.create false \
    && poetry install --no-root --no-interaction --no-ansi

# Создаем папку, куда rembg по умолчанию сохраняет модели (.u2net в домашней директории)
RUN mkdir -p /root/.u2net

# Копируем остальной код проекта
COPY . .

# Подменяем JS
COPY --from=js-builder /app/static_dist/js /app/static/js

# Миграции накатываются при старте контейнера (runtime, когда доступна сеть internal-net)
# RUN alembic upgrade head

# Запускаем Uvicorn
CMD alembic upgrade head && exec uvicorn main:app --host 0.0.0.0 --port 8000 --ws websockets --timeout-keep-alive 600 --proxy-headers --forwarded-allow-ips "*"
