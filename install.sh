#!/usr/bin/env bash
set -euo pipefail

APP_DIR="/opt/power_bot"
SERVICE_NAME="power-bot"

if [ "$(id -u)" -ne 0 ]; then
    echo "Запусти от root: sudo bash install.sh"
    exit 1
fi

if [ ! -d "./power_bot" ]; then
    echo "Ошибка: рядом нет папки power_bot. Распакуй архив и запусти install.sh из его папки."
    exit 1
fi

echo "[1/6] Ставлю Python и venv..."
apt-get update
apt-get install -y python3 python3-venv python3-pip

echo "[2/6] Создаю пользователя powerbot..."
if ! id -u powerbot >/dev/null 2>&1; then
    useradd --system --home "$APP_DIR" --shell /usr/sbin/nologin powerbot
fi

echo "[3/6] Копирую файлы в $APP_DIR..."
mkdir -p "$APP_DIR"
cp -r ./power_bot "$APP_DIR/"
cp ./requirements.txt "$APP_DIR/"

echo "[4/6] Ставлю зависимости..."
python3 -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install --upgrade pip
"$APP_DIR/venv/bin/pip" install -r "$APP_DIR/requirements.txt"

echo "[5/6] Готовлю .env и права..."
if [ ! -f "$APP_DIR/power_bot/.env" ]; then
    printf 'POWER_BOT_TOKEN=\n' > "$APP_DIR/power_bot/.env"
fi
chmod 600 "$APP_DIR/power_bot/.env"
chown -R powerbot:powerbot "$APP_DIR"

echo "[6/6] Включаю автозапуск..."
cp ./power-bot.service /etc/systemd/system/power-bot.service
systemctl daemon-reload
systemctl enable "$SERVICE_NAME"

echo
echo "Готово."
echo "Теперь вставь токен:"
echo "  sudo nano $APP_DIR/power_bot/.env"
echo "Потом запусти:"
echo "  sudo systemctl start $SERVICE_NAME"
echo "  sudo systemctl status $SERVICE_NAME"
echo "Логи:"
echo "  sudo journalctl -u $SERVICE_NAME -f"
