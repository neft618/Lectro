#!/bin/sh
# One-time startup for the server after the operator completes the private prompt.
set -eu
cd "$(dirname "$0")/.."
while [ ! -s .env ]; do
    sleep 3
done
if [ "$(stat -c '%a' .env)" != 600 ]; then
    echo "Проверьте права на .env: ожидается 0600."
    exit 1
fi

docker compose run --rm -T --no-deps bot python - <<'PY'
import os
import sys
from lectro.bot import Telegram, TelegramError, TelegramProxyError

try:
    api = Telegram(os.environ["TELEGRAM_BOT_TOKEN"], os.environ.get("LECTRO_TELEGRAM_PROXY"))
    bot = api._call("getMe", {})
    webhook = api._call("getWebhookInfo", {})
except TelegramProxyError as error:
    sys.exit(str(error))
except TelegramError as error:
    sys.exit(f"Проверка Telegram не удалась. Код: {error.code}.")
if webhook.get("url"):
    sys.exit("У бота уже настроен webhook. Требуется выбрать способ получения обновлений.")
print(f"Telegram подтвердил бота @{bot['username']}.")
PY
docker compose up -d --no-build bot
