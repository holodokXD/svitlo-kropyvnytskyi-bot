# ⚡ СвітлоBot на сервере

Этот архив — бот для запуска не на твоём ПК. Внутри уже есть всё нужное, кроме токена.

## Вариант 1. Бесплатная панель для Telegram-ботов (без карты)

Подходит, если не хочешь разбираться с Linux и картой. Примеры панелей: FadeHost, Lunafy и подобные. У них бесплатные тарифы часто требуют ручного продления раз в несколько дней — это надо делать, иначе бот остановят.

Что делать:

1. Зарегистрируйся на панели.
2. Создай Python-бота / Background Worker (не Web Service — бот работает через long polling).
3. Загрузи этот архив или подключи GitHub-репозиторий.
4. Укажи Python 3.11–3.14 и команду запуска:
   `python -m power_bot.bot`
5. Добавь переменную окружения:
   `POWER_BOT_TOKEN=твой_токен`
6. Запусти. В логах должно быть:
   `Бот @svet_krop_alert_bot запущений`

Важно: если панель усыпляет бесплатные сервисы или требует продления — бот будет останавливаться. Для стабильной работы лучше вариант 2.

## Вариант 2. Бесплатный VPS (нужна карта для проверки)

Самые нормальные бесплатные VPS:

- **Oracle Cloud Always Free** — 2 ARM CPU / 12 ГБ RAM или 2 маленькие AMD VM, 200 ГБ диска. Карта нужна только для верификации, списаний нет. Иногда пишет «out of capacity» — пробуй другой availability domain или позже.
- **Google Cloud Free Tier** — одна e2-micro VM в us-west1 / us-central1 / us-east1, 30 ГБ диска. Карта для верификации.

Для бота хватит самой слабой VM: ему нужно ~100 МБ RAM.

### Установка на Ubuntu VPS

1. Создай VM с Ubuntu 22.04/24.04 и подключись по SSH.
2. Загрузи архив на сервер:
   ```bash
   scp power_bot_server.zip ubuntu@IP_СЕРВЕРА:/home/ubuntu/
   ```
3. На сервере:
   ```bash
   sudo apt update
   sudo apt install -y unzip
   unzip power_bot_server.zip -d power_bot_server
   cd power_bot_server
   sudo bash install.sh
   ```
4. Вставь токен:
   ```bash
   sudo nano /opt/power_bot/power_bot/.env
   ```
   Строка:
   ```env
   POWER_BOT_TOKEN=123456789:AA...
   ```
5. Запусти:
   ```bash
   sudo systemctl start power-bot
   sudo systemctl status power-bot
   sudo journalctl -u power-bot -f
   ```

Бот будет запускаться сам после перезагрузки сервера.

### Важно перед запуском на сервере

Останови бота на своём ПК. Два экземпляра с одним токеном конфликтуют:
`Conflict: terminated by other getUpdates request`.

Закрой окно с ботом на ПК или заверши процесс Python.

### Обновление бота

Загрузи новую версию архива, распакуй поверх, снова выполни:
```bash
sudo bash install.sh
sudo systemctl restart power-bot
```
База подписок лежит в `/opt/power_bot/power_bot/data/power_bot.sqlite3` и при обновлении не удаляется.

### Docker (если на VPS есть Docker)

```bash
unzip power_bot_server.zip -d power_bot_server
cd power_bot_server
echo "POWER_BOT_TOKEN=твой_токен" > .env
docker compose up -d --build
docker compose logs -f
```

## Что важно знать

- Бот работает, пока сервер включён. Если бесплатный хостинг усыпит сервис — уведомления не придут.
- SQLite-база хранится на диске сервера. На бесплатных PaaS без постоянного диска подписки могут сбрасываться при перезапуске.
- Токен не публикуй и не коммить в GitHub.
