# Unified homelab Telegram bot: existing alerts commands + Phase 1 DR commands.
FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends age ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir pyyaml

WORKDIR /app
COPY telegram-bot.py /app/telegram-bot.py
COPY global_config.py /app/global_config.py

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Europe/Madrid

CMD ["python3", "/app/telegram-bot.py"]
