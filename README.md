# FunPay помощник

Render: Web Service. Build: `pip install -r requirements.txt`. Start: `python funpay_lot_bot.py`.

## Environment
- BOT_TOKEN, OWNER_ID, GOLDEN_KEY, DATABASE_URL (Supabase Session pooler)
- DEEPSEEK_API_KEY: ключ посредника
- DEEPSEEK_URL: его Base URL
- DEEPSEEK_MODEL: не обязательно (по умолчанию deepseek-flash)

Команды: /start, /ai, /funpay, /stats, /fields, /save, /templates, /del.
Ключи в репозиторий не загружайте. Сообщения покупателей проходят через посредника ИИ.
