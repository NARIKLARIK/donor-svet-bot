# donor-svet-bot
Telegram-бот «Донор Света» для координации волонтёрской помощи пенсионерам. Aiogram 3 + Supabase + Render.
## Запуск локально

1. Склонировать репозиторий
2. pip install -r requirements.txt
3. Создать файл .env с переменными:
   BOT_TOKEN=токен_от_BotFather
   DATABASE_URL=postgresql://...
   ADMIN_ID=твой_telegram_id
   TIMEZONE=Europe/Moscow
4. python bot.py
