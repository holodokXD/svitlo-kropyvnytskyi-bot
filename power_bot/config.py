"""Налаштування бота: шляхи, токен і читання .env."""

from __future__ import annotations

import os
import re
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
ROOT_DIR = BASE_DIR.parent
#: На хостингу з постійним диском сюди можна вказати окремий шлях (наприклад, /data).
DATA_DIR = Path(os.getenv("POWER_BOT_DATA_DIR") or (BASE_DIR / "data"))
DB_PATH = DATA_DIR / "power_bot.sqlite3"
ENV_PATH = BASE_DIR / ".env"

#: Лише Кропивницький (Кіровоградобленерго). Id не міняти — він у базі підписок.
CITY_OPERATOR_ID = os.getenv("POWER_BOT_OPERATOR", "kirovohrad-oe").strip() or "kirovohrad-oe"
CITY_CHANNEL = "SvitloKropyvnytskyiMisto"

#: Токен від @BotFather: 123456789:AA... (довжина секретної частини буває різною).
TOKEN_RE = re.compile(r"^\d{5,12}:[A-Za-z0-9_-]{30,}$")
TOKEN_KEYS = ("POWER_BOT_TOKEN", "TELEGRAM_BOT_TOKEN", "BOT_TOKEN")


def ensure_data_dir() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)


def _parse_env(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def load_token() -> str | None:
    """Токен зі змінних середовища або .env. Ніколи не друкує його."""

    for key in TOKEN_KEYS:
        value = (os.getenv(key) or "").strip()
        if TOKEN_RE.fullmatch(value):
            return value

    for path in (ENV_PATH, ROOT_DIR / ".env"):
        try:
            values = _parse_env(path.read_text(encoding="utf-8-sig"))
        except OSError:
            continue
        for key in TOKEN_KEYS:
            value = (values.get(key) or "").strip()
            if TOKEN_RE.fullmatch(value):
                return value
    return None


def save_token(token: str) -> None:
    """Зберегти токен у power_bot/.env, не чіпаючи інші рядки."""

    token = token.strip()
    if not TOKEN_RE.fullmatch(token):
        raise ValueError("Токен не схожий на токен Telegram-бота.")

    existing = ""
    try:
        existing = ENV_PATH.read_text(encoding="utf-8-sig")
    except OSError:
        pass

    lines = existing.splitlines()
    replaced = False
    for index, raw_line in enumerate(lines):
        if raw_line.strip().startswith("POWER_BOT_TOKEN="):
            lines[index] = f"POWER_BOT_TOKEN={token}"
            replaced = True
            break
    if not replaced:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append("# Токен від @BotFather")
        lines.append(f"POWER_BOT_TOKEN={token}")

    ENV_PATH.parent.mkdir(parents=True, exist_ok=True)
    ENV_PATH.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    try:
        os.chmod(ENV_PATH, 0o600)
    except OSError:
        pass


def listen_port() -> int | None:
    """Порт HTTP. На Koyeb / Render / Fly / Railway задається сам як PORT."""

    raw = (os.getenv("PORT") or "").strip()
    if not raw:
        return None
    try:
        port = int(raw)
    except ValueError:
        return None
    return port if 1 <= port <= 65535 else None


def public_base_url() -> str | None:
    """Публічний HTTPS для webhook. Якщо порожньо — бот працює через long polling."""

    for key in ("WEBHOOK_URL", "POWER_BOT_WEBHOOK_URL"):
        value = (os.getenv(key) or "").strip().rstrip("/")
        if value.startswith("https://"):
            return value
    render = (os.getenv("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
    if render.startswith("https://"):
        return render
    koyeb = (os.getenv("KOYEB_PUBLIC_DOMAIN") or "").strip().lstrip("/")
    if koyeb:
        return koyeb if koyeb.startswith("https://") else f"https://{koyeb}"
    railway = (os.getenv("RAILWAY_PUBLIC_DOMAIN") or "").strip()
    if railway:
        return railway if railway.startswith("https://") else f"https://{railway}"
    fly = (os.getenv("FLY_APP_NAME") or "").strip()
    if fly:
        return f"https://{fly}.fly.dev"
    return None


def webhook_secret() -> str | None:
    value = (os.getenv("WEBHOOK_SECRET") or "").strip()
    return value or None

def load_admin_id() -> int:
    """ID власника бота: зі змінних середовища, інакше з .env. 0 = /admin вимкнена.

    Ніколи не друкує саме число в логи.
    """

    keys = ("ADMIN_ID", "POWER_BOT_ADMIN_ID")
    for key in keys:
        value = (os.getenv(key) or "").strip()
        if value.isdigit() and int(value) > 0:
            return int(value)
    for path in (ENV_PATH, ROOT_DIR / ".env"):
        try:
            values = _parse_env(path.read_text(encoding="utf-8-sig"))
        except OSError:
            continue
        for key in keys:
            value = (values.get(key) or "").strip()
            if value.isdigit() and int(value) > 0:
                return int(value)
    return 0


#: ID адміна (твій Telegram ID). Тільки він бачить /admin — для решти команда не існує.
ADMIN_ID = load_admin_id()

#: Файл с пользовательскими командами (добавляются через админ-панель).
CUSTOM_CMDS_PATH = DATA_DIR / "custom_commands.json"

