# ⚡ Світло Кропивницький

Telegram-бот **лише для Кропивницького**. Бере офіційний графік з каналу
[Світло Кропивницький](https://t.me/SvitloKropyvnytskyiMisto) і пише:

- за N хвилин до відключення;
- коли світло має зникнути;
- коли світло має повернутися;
- коли графік змінили.

Це не датчик у розетці. Аварії поза графіком бот не бачить.

---

## Безкоштовний хостинг (ПК не потрібен)

Бот має працювати **цілодобово**. Безкоштовний Render / Vercel для цього погані:
вони засинають, і нагадування не приходять.

Нормальні безкоштовні варіанти:

1. **Koyeb** — найпростіше, процес не засинає.
2. **Fly.io** — теж ок, є безкоштовний обсяг у Варшаві.

Токен бота **не клади в Git**. На хостингу він задається як секрет
`POWER_BOT_TOKEN`.

### Koyeb

1. Залий цей проєкт на GitHub (приватний репозиторій).
2. Зайди на [koyeb.com](https://www.koyeb.com) → Create App → GitHub.
3. Docker, гілка `main`, Dockerfile з кореня проєкту.
4. Instance: **Nano**, регіон **Frankfurt** або **Warsaw**.
5. Environment:
   - `POWER_BOT_TOKEN` = токен з @BotFather
   - `PORT` = `8080`
6. Deploy. Коли з’явиться URL виду `https://xxx.koyeb.app`, додай:
   - `WEBHOOK_URL` = цей URL (без слеша в кінці)
   і зроби Redeploy.

ПК після цього можна вимикати. У Telegram натисни `/start` і обери чергу.

### Fly.io

Потрібен [flyctl](https://fly.io/docs/hands-on/install-flyctl/).

```text
fly auth login
fly apps create svitlo-kropyvnytskyi
fly volumes create svitlo_data --size 1 --region waw
fly secrets set POWER_BOT_TOKEN=123456789:AA...
fly secrets set WEBHOOK_URL=https://svitlo-kropyvnytskyi.fly.dev
fly deploy
```

---

## Локальний запуск (для перевірки)

```text
INSTALL_POWER_BOT.bat
```

У `power_bot/.env`:

```env
POWER_BOT_TOKEN=123456789:AA...
```

```text
START_POWER_BOT.bat
```

Перевірка графіка без Telegram:

```text
python -m power_bot.bot --test 1.1
```

---

## Команди

| Команда | Що робить |
|---|---|
| `/start` | Обрати чергу |
| `/schedule` | Графік на сьогодні і завтра |
| `/settings` | Нагадування |
| `/refresh` | Оновити дані |
| `/status` | Стан джерела |
| `/help` | Довідка |
| `/stop` | Відписатися |

Кожне сповіщення про зміну закінчується клікабельним джерелом
(наприклад, «Telegram SvitloKropyvnytskyiMisto») і часом оновлення.

Крім того, всі зміни пишуться в журнал `power_bot/data/changes.log`
(на хостингу — `$POWER_BOT_DATA_DIR/changes.log`), один рядок на зміну:

```text
13.12.2026 23:23 | kirovohrad-oe | 1.1 | 13.12.2026 | 🔔 Графік змінився · 13.12 | +18:00–20:00, -16:00–17:00 | Telegram SvitloKropyvnytskyiMisto https://t.me/SvitloKropyvnytskyiMisto
```

Черги: **1.1 … 6.2** (як у Кіровоградобленерго).
