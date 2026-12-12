import asyncio
import html
import os
import re
import threading
import traceback
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict
from zoneinfo import ZoneInfo

import asyncpg
from aiogram import Bot, Dispatcher, F, types
from aiogram.dispatcher.middlewares.base import BaseMiddleware
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import ReplyKeyboardMarkup, KeyboardButton, InlineKeyboardMarkup, InlineKeyboardButton, ReplyKeyboardRemove
from dotenv import load_dotenv
from flask import Flask

load_dotenv()

# Список администраторов (через запятую). Можно переопределить переменной окружения ADMIN_IDS.
ADMIN_IDS = {
    int(x) for x in os.getenv('ADMIN_IDS', '1752124938,6286586555').split(',') if x.strip()
}
TZ = ZoneInfo(os.getenv('TIMEZONE', 'Europe/Moscow'))

# --- XP за помощь ---
XP_CREATE_REQUEST = 5
XP_ACCEPT_REQUEST = 10
XP_COMPLETE_REQUEST = 25

# Шкала уровней волонтёра
LEVEL_THRESHOLDS = [0, 50, 150, 300, 600, 1000]
TITLES = {
    1: "🌱 Новичок",
    2: "🤝 Помощник",
    3: "💛 Добрый сосед",
    4: "🏆 Активист",
    5: "🌟 Герой района",
    6: "👑 Легенда добра"
}

# Типы помощи
HELP_TYPES = {
    "products": "🛒 Принести продукты",
    "pharmacy": "💊 Сходить в аптеку",
    "cleaning": "🧹 Помощь по дому",
    "walk": "🚶 Прогулка/сопровождение",
    "other": "📋 Другое"
}

# Статусы заявок
STATUS_NEW = "new"
STATUS_IN_PROGRESS = "in_progress"
STATUS_DONE = "done"
STATUS_CANCELLED = "cancelled"

STATUS_EMOJI = {
    STATUS_NEW: "🆕",
    STATUS_IN_PROGRESS: "⏳",
    STATUS_DONE: "✅",
    STATUS_CANCELLED: "❌"
}

DEFAULT_TIME = "23:59"

# --- ЗАЩИТА ОТ СПАМА (логика из DeadLine Bot) ---
SPAM_WINDOW_SHORT = timedelta(minutes=5)   # скользящее окно 5 минут
SPAM_LIMIT_SHORT = 30
SPAM_WINDOW_LONG = timedelta(hours=1)      # скользящее окно 1 час
SPAM_LIMIT_LONG = 100
# Прогрессивные баны: 1-е нарушение 5 мин, 2-е 30 мин, 3-е 2 ч, 4-е — навсегда
BAN_STEPS = [timedelta(minutes=5), timedelta(minutes=30), timedelta(hours=2)]
VIOLATION_RESET = timedelta(hours=24)      # счётчик обнуляется после 24 ч без нарушений
SPAM_EXEMPT_COMMANDS = {'/start', '/help', '/register', '/cancel'}
# Команды, доступные даже без доступа к функциям (неодобренным / исключённым)
ACCESS_EXEMPT_COMMANDS = {'/delete_my_data', '/cancel'}

bot = Bot(token=os.getenv('BOT_TOKEN'))
dp = Dispatcher()
db_pool = None


# --- FSM СОСТОЯНИЯ ---

class RegisterStates(StatesGroup):
    waiting_for_name = State()
    waiting_for_role = State()
    waiting_for_phone = State()
    waiting_for_address = State()


class RequestStates(StatesGroup):
    waiting_for_type = State()
    waiting_for_description = State()


class AdminStates(StatesGroup):
    waiting_for_broadcast = State()
    waiting_for_exclude_id = State()
    waiting_for_restore_id = State()


# --- ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ---

def esc(value) -> str:
    return html.escape(str(value)) if value is not None else ""


def today_date():
    return datetime.now(TZ).date()


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def get_title(level: int) -> str:
    return TITLES.get(level, "👑 Легенда добра") if level <= 6 else "👑 Легенда добра"


def level_for_xp(xp: int) -> int:
    level = 1
    for i, threshold in enumerate(LEVEL_THRESHOLDS):
        if xp >= threshold:
            level = i + 1
    return level


def level_progress(xp: int):
    level = level_for_xp(xp)
    if level >= len(LEVEL_THRESHOLDS):
        return 100, None
    current = LEVEL_THRESHOLDS[level - 1]
    nxt = LEVEL_THRESHOLDS[level]
    return int((xp - current) * 100 / (nxt - current)), nxt - xp


def levels_scale_text() -> str:
    return "\n".join(
        f"• {i + 1} ур. — {get_title(i + 1)} — от {t} XP"
        for i, t in enumerate(LEVEL_THRESHOLDS)
    )


def level_sql_case() -> str:
    parts = [f"WHEN xp >= {t} THEN {i + 1}" for i, t in reversed(list(enumerate(LEVEL_THRESHOLDS)))]
    return "CASE " + " ".join(parts) + " END"


async def send_long(message: types.Message, text: str, **kwargs):
    chunk = ""
    for line in text.split("\n"):
        if len(chunk) + len(line) + 1 > 4000:
            await message.answer(chunk, **kwargs)
            chunk = ""
        chunk += line + "\n"
    if chunk.strip():
        await message.answer(chunk, **kwargs)


async def report_error(message: types.Message, where: str, e: Exception):
    print(f"Ошибка {where}: {e!r}")
    traceback.print_exc()
    if is_admin(message.chat.id):
        await message.answer(
            f"🛠 <b>Ошибка {where}:</b>\n<code>{esc(repr(e))[:500]}</code>",
            parse_mode="HTML"
        )


# --- БАЗА ДАННЫХ ---

async def get_db_pool():
    global db_pool
    if db_pool is None:
        try:
            db_pool = await asyncpg.create_pool(
                os.getenv('DATABASE_URL'),
                min_size=2,
                max_size=5,
                statement_cache_size=0,
            )
            print("✅ Подключено к Supabase")
        except Exception as e:
            print(f"⚠️ Ошибка подключения к БД: {e}")
    return db_pool


async def init_db():
    pool = await get_db_pool()
    if not pool:
        print("⚠️ БД недоступна, таблицы не созданы")
        return

    for attempt in range(3):
        try:
            async with pool.acquire() as conn:
                # Таблица пользователей (с полями согласия)
                await conn.execute('''
                    CREATE TABLE IF NOT EXISTS users (
                        chat_id BIGINT PRIMARY KEY,
                        username TEXT,
                        full_name TEXT,
                        phone TEXT,
                        address TEXT,
                        role TEXT,
                        is_registered BOOLEAN DEFAULT FALSE,
                        consent_given BOOLEAN DEFAULT FALSE,
                        consent_date TIMESTAMP,
                        xp INTEGER DEFAULT 0,
                        level INTEGER DEFAULT 1,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                ''')

                # Таблица заявок
                await conn.execute('''
                    CREATE TABLE IF NOT EXISTS requests (
                        id SERIAL PRIMARY KEY,
                        user_id BIGINT,
                        help_type TEXT,
                        description TEXT,
                        status TEXT DEFAULT 'new',
                        volunteer_id BIGINT,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        completed_at TIMESTAMP
                    )
                ''')

                # Таблица логов
                await conn.execute('''
                    CREATE TABLE IF NOT EXISTS activity_logs (
                        id SERIAL PRIMARY KEY,
                        chat_id BIGINT,
                        user_name TEXT,
                        action TEXT,
                        details TEXT,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                ''')

                # Таблица нарушений и банов (защита от спама)
                await conn.execute('''
                    CREATE TABLE IF NOT EXISTS user_violations (
                        chat_id BIGINT PRIMARY KEY,
                        violation_count INTEGER DEFAULT 0,
                        banned_until TIMESTAMPTZ,
                        is_permanent BOOLEAN DEFAULT FALSE,
                        last_violation TIMESTAMPTZ,
                        recent_requests TIMESTAMPTZ[] DEFAULT '{}'
                    )
                ''')

                # Миграции
                migrations = [
                    "ALTER TABLE users ADD COLUMN IF NOT EXISTS username TEXT",
                    "ALTER TABLE users ADD COLUMN IF NOT EXISTS full_name TEXT",
                    "ALTER TABLE users ADD COLUMN IF NOT EXISTS phone TEXT",
                    "ALTER TABLE users ADD COLUMN IF NOT EXISTS address TEXT",
                    "ALTER TABLE users ADD COLUMN IF NOT EXISTS role TEXT",
                    "ALTER TABLE users ADD COLUMN IF NOT EXISTS is_registered BOOLEAN DEFAULT FALSE",
                    "ALTER TABLE users ADD COLUMN IF NOT EXISTS consent_given BOOLEAN DEFAULT FALSE",
                    "ALTER TABLE users ADD COLUMN IF NOT EXISTS consent_date TIMESTAMP",
                    "ALTER TABLE users ADD COLUMN IF NOT EXISTS xp INTEGER DEFAULT 0",
                    "ALTER TABLE users ADD COLUMN IF NOT EXISTS level INTEGER DEFAULT 1",
                    "ALTER TABLE users ADD COLUMN IF NOT EXISTS created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP",
                    "ALTER TABLE requests ADD COLUMN IF NOT EXISTS pending_volunteer_id BIGINT",
                    # Модерация: существующие пользователи остаются активными и одобренными (DEFAULT TRUE
                    # заполняет старые строки), а новые волонтёры получают FALSE через SET DEFAULT.
                    "ALTER TABLE users ADD COLUMN IF NOT EXISTS is_approved BOOLEAN DEFAULT TRUE",
                    "ALTER TABLE users ALTER COLUMN is_approved SET DEFAULT FALSE",
                    "ALTER TABLE users ADD COLUMN IF NOT EXISTS is_active BOOLEAN DEFAULT TRUE",
                    "ALTER TABLE users ADD COLUMN IF NOT EXISTS deactivation_reason TEXT",
                    "ALTER TABLE requests ADD COLUMN IF NOT EXISTS user_id BIGINT",
                    "ALTER TABLE requests ADD COLUMN IF NOT EXISTS help_type TEXT",
                    "ALTER TABLE requests ADD COLUMN IF NOT EXISTS description TEXT",
                    "ALTER TABLE requests ADD COLUMN IF NOT EXISTS status TEXT DEFAULT 'new'",
                    "ALTER TABLE requests ADD COLUMN IF NOT EXISTS volunteer_id BIGINT",
                    "ALTER TABLE requests ADD COLUMN IF NOT EXISTS created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP",
                    "ALTER TABLE requests ADD COLUMN IF NOT EXISTS completed_at TIMESTAMP",
                    "ALTER TABLE activity_logs ADD COLUMN IF NOT EXISTS chat_id BIGINT",
                    "ALTER TABLE activity_logs ADD COLUMN IF NOT EXISTS user_name TEXT",
                    "ALTER TABLE activity_logs ADD COLUMN IF NOT EXISTS action TEXT",
                    "ALTER TABLE activity_logs ADD COLUMN IF NOT EXISTS details TEXT",
                    "ALTER TABLE activity_logs ADD COLUMN IF NOT EXISTS created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP",
                    "UPDATE users SET xp = 0 WHERE xp IS NULL",
                    "UPDATE users SET level = 1 WHERE level IS NULL",
                    "UPDATE users SET is_registered = FALSE WHERE is_registered IS NULL",
                    "UPDATE users SET consent_given = FALSE WHERE consent_given IS NULL",
                    f"UPDATE users SET level = {level_sql_case()}",
                ]
                for sql in migrations:
                    try:
                        await conn.execute(sql)
                    except Exception as e:
                        print(f"⚠️ Миграция не выполнена ({sql}): {e!r}")

                print("✅ Все таблицы готовы")
                return
        except Exception as e:
            print(f"⚠️ Попытка {attempt + 1} создания таблиц: {e}")
            await asyncio.sleep(2)
    print("❌ Не удалось создать таблицы после 3 попыток")


async def ensure_user(chat_id: int, username: str, full_name: str):
    pool = await get_db_pool()
    if pool:
        try:
            async with pool.acquire() as conn:
                await conn.execute(
                    "INSERT INTO users (chat_id, username, full_name) VALUES ($1, $2, $3) "
                    "ON CONFLICT (chat_id) DO UPDATE SET username = $2",
                    chat_id, username, full_name
                )
        except Exception as e:
            print(f"Ошибка ensure_user: {e}")


async def is_registered(chat_id: int) -> bool:
    pool = await get_db_pool()
    if not pool:
        return False
    try:
        async with pool.acquire() as conn:
            row = await conn.fetchrow("SELECT is_registered FROM users WHERE chat_id = $1", chat_id)
            return row['is_registered'] if row else False
    except Exception as e:
        print(f"Ошибка is_registered: {e}")
        return False


async def get_user_role(chat_id: int) -> str:
    pool = await get_db_pool()
    if not pool:
        return None
    try:
        async with pool.acquire() as conn:
            row = await conn.fetchrow("SELECT role FROM users WHERE chat_id = $1", chat_id)
            return row['role'] if row else None
    except Exception as e:
        print(f"Ошибка get_user_role: {e}")
        return None


async def get_user_info(chat_id: int):
    pool = await get_db_pool()
    if not pool:
        return None
    try:
        async with pool.acquire() as conn:
            return await conn.fetchrow(
                "SELECT full_name, username, phone, address, role, xp, level FROM users WHERE chat_id = $1",
                chat_id
            )
    except Exception as e:
        print(f"Ошибка get_user_info: {e}")
        return None


async def add_xp(chat_id: int, amount: int):
    pool = await get_db_pool()
    if not pool:
        return None
    try:
        async with pool.acquire() as conn:
            old = await conn.fetchval("SELECT xp FROM users WHERE chat_id = $1", chat_id)
            if old is None:
                return None
            row = await conn.fetchrow(
                "UPDATE users SET xp = GREATEST(0, xp + $1) WHERE chat_id = $2 RETURNING xp",
                amount, chat_id
            )
            new_xp = row['xp']
            old_level = level_for_xp(old)
            new_level = level_for_xp(new_xp)
            await conn.execute("UPDATE users SET level = $1 WHERE chat_id = $2", new_level, chat_id)
        if new_level != old_level:
            return new_level
    except Exception as e:
        print(f"Ошибка add_xp: {e}")
    return None


def xp_message(amount: int, new_level) -> str:
    if amount >= 0:
        msg = f"\n\n🎁 <b>+{amount} XP</b> получено!"
    else:
        msg = f"\n\n📉 <b>{amount} XP</b> списано!"
    if new_level:
        msg += f"\n🎉 <b>Новый уровень {new_level}!</b> {get_title(new_level)}"
    return msg


async def log_action(chat_id: int, user_name: str, action: str, details: str = ""):
    pool = await get_db_pool()
    if pool:
        try:
            async with pool.acquire() as conn:
                await conn.execute(
                    "INSERT INTO activity_logs (chat_id, user_name, action, details) VALUES ($1, $2, $3, $4)",
                    chat_id, user_name, action, details
                )
        except Exception as e:
            print(f"Ошибка log_action: {e}")


# --- ТЕКСТЫ БЛОКИРОВОК ---

DEACTIVATED_TEXT = "⛔ Ваш аккаунт деактивирован администратором."
REJECTED_TEXT = "❌ Ваша заявка отклонена администратором. Аккаунт деактивирован."
PENDING_TEXT = "⏳ Ваша заявка на рассмотрении, администратор проверит её и вы получите уведомление."
PERMANENT_BAN_TEXT = "🚫 Ваш аккаунт заблокирован навсегда за систематический спам. Обратитесь к администратору."


def fmt_duration(delta: timedelta) -> str:
    minutes = max(1, -(-int(delta.total_seconds()) // 60))  # округление вверх до минут
    hours, mins = divmod(minutes, 60)
    if hours and mins:
        return f"{hours} ч {mins} мин"
    if hours:
        return f"{hours} ч"
    return f"{mins} мин"


async def notify_user(chat_id: int, text: str, **kwargs):
    try:
        await bot.send_message(chat_id, text, **kwargs)
    except Exception as e:
        print(f"Не удалось отправить сообщение {chat_id}: {e!r}")


async def notify_admins(text: str, **kwargs):
    for admin_id in ADMIN_IDS:
        await notify_user(admin_id, text, **kwargs)


# --- МОДЕРАЦИЯ ВОЛОНТЁРОВ И ИСКЛЮЧЕНИЕ ПОЛЬЗОВАТЕЛЕЙ ---

async def get_moderation_state(chat_id: int):
    pool = await get_db_pool()
    if not pool:
        return None
    try:
        async with pool.acquire() as conn:
            return await conn.fetchrow(
                "SELECT is_registered, role, is_approved, is_active, deactivation_reason "
                "FROM users WHERE chat_id = $1",
                chat_id
            )
    except Exception as e:
        print(f"Ошибка get_moderation_state: {e!r}")
        return None


async def approve_volunteer(chat_id: int):
    """Одобряет заявку волонтёра. Возвращает имя или None, если заявки нет в ожидании."""
    pool = await get_db_pool()
    if not pool:
        return None
    try:
        async with pool.acquire() as conn:
            return await conn.fetchval(
                "UPDATE users SET is_approved = TRUE, is_active = TRUE, deactivation_reason = NULL "
                "WHERE chat_id = $1 AND role = 'volunteer' AND is_registered = TRUE "
                "AND is_approved = FALSE AND is_active = TRUE RETURNING full_name",
                chat_id
            )
    except Exception as e:
        print(f"Ошибка approve_volunteer: {e!r}")
        return None


async def reject_volunteer(chat_id: int):
    """Отклоняет заявку волонтёра и помечает аккаунт неактивным. Возвращает имя или None."""
    pool = await get_db_pool()
    if not pool:
        return None
    try:
        async with pool.acquire() as conn:
            return await conn.fetchval(
                "UPDATE users SET is_approved = FALSE, is_active = FALSE, deactivation_reason = 'rejected' "
                "WHERE chat_id = $1 AND role = 'volunteer' AND is_registered = TRUE "
                "AND is_approved = FALSE AND is_active = TRUE RETURNING full_name",
                chat_id
            )
    except Exception as e:
        print(f"Ошибка reject_volunteer: {e!r}")
        return None


async def exclude_user(chat_id: int):
    """Исключает пользователя. Данные сохраняются (is_active = FALSE). Возвращает имя или None."""
    pool = await get_db_pool()
    if not pool:
        return None
    try:
        async with pool.acquire() as conn:
            return await conn.fetchval(
                "UPDATE users SET is_active = FALSE, deactivation_reason = 'excluded' "
                "WHERE chat_id = $1 AND is_registered = TRUE AND is_active = TRUE RETURNING full_name",
                chat_id
            )
    except Exception as e:
        print(f"Ошибка exclude_user: {e!r}")
        return None


async def restore_user(chat_id: int):
    """Восстанавливает неактивного пользователя. Возвращает запись (full_name, role, is_approved) или None."""
    pool = await get_db_pool()
    if not pool:
        return None
    try:
        async with pool.acquire() as conn:
            return await conn.fetchrow(
                "UPDATE users SET is_active = TRUE, deactivation_reason = NULL "
                "WHERE chat_id = $1 AND is_registered = TRUE AND is_active = FALSE "
                "RETURNING full_name, role, is_approved",
                chat_id
            )
    except Exception as e:
        print(f"Ошибка restore_user: {e!r}")
        return None


async def get_pending_volunteers():
    pool = await get_db_pool()
    if not pool:
        return None
    try:
        async with pool.acquire() as conn:
            return await conn.fetch(
                "SELECT chat_id, username, full_name, phone, address, consent_date FROM users "
                "WHERE role = 'volunteer' AND is_registered = TRUE AND is_approved = FALSE AND is_active = TRUE "
                "ORDER BY consent_date"
            )
    except Exception as e:
        print(f"Ошибка get_pending_volunteers: {e!r}")
        return None


def admin_request_keyboard(chat_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Одобрить", callback_data=f"mod_approve:{chat_id}"),
        InlineKeyboardButton(text="❌ Отклонить", callback_data=f"mod_reject:{chat_id}"),
    ]])


# --- ЗАЩИТА ОТ СПАМА ---

async def check_spam(chat_id: int, user_name: str):
    """None — запрос пропущен. Строка — текст блокировки. При сбое БД запрос пропускается (нет ложных банов)."""
    pool = await get_db_pool()
    if not pool:
        return None

    now = datetime.now(timezone.utc)
    ban_info = None  # (count, permanent, banned_until) — заполняется только при новом бане
    try:
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT violation_count, banned_until, is_permanent, last_violation, recent_requests "
                "FROM user_violations WHERE chat_id = $1",
                chat_id
            )
            if row and row['is_permanent']:
                return PERMANENT_BAN_TEXT
            if row and row['banned_until'] and row['banned_until'] > now:
                return f"⏳ Вы временно заблокированы за спам. Осталось: {fmt_duration(row['banned_until'] - now)}."

            old_requests = row['recent_requests'] if row and row['recent_requests'] else []
            recent = [t for t in old_requests if t > now - SPAM_WINDOW_LONG]
            recent.append(now)
            short_count = sum(1 for t in recent if t > now - SPAM_WINDOW_SHORT)

            if short_count <= SPAM_LIMIT_SHORT and len(recent) <= SPAM_LIMIT_LONG:
                await conn.execute(
                    "INSERT INTO user_violations (chat_id, recent_requests) VALUES ($1, $2) "
                    "ON CONFLICT (chat_id) DO UPDATE SET recent_requests = EXCLUDED.recent_requests",
                    chat_id, recent
                )
                return None

            # Лимит превышен: считаем нарушение и обнуляем recent_requests (чтобы старые запросы не вызвали повторный бан)
            count = row['violation_count'] if row and row['violation_count'] else 0
            if row and row['last_violation'] and now - row['last_violation'] > VIOLATION_RESET:
                count = 0
            count += 1
            permanent = count > len(BAN_STEPS)
            banned_until = None if permanent else now + BAN_STEPS[count - 1]
            await conn.execute(
                "INSERT INTO user_violations (chat_id, violation_count, banned_until, is_permanent, last_violation, recent_requests) "
                "VALUES ($1, $2, $3, $4, $5, '{}') "
                "ON CONFLICT (chat_id) DO UPDATE SET violation_count = EXCLUDED.violation_count, "
                "banned_until = EXCLUDED.banned_until, is_permanent = EXCLUDED.is_permanent, "
                "last_violation = EXCLUDED.last_violation, recent_requests = '{}'",
                chat_id, count, banned_until, permanent, now
            )
            ban_info = (count, permanent)
    except Exception as e:
        print(f"Ошибка check_spam: {e!r}")
        return None

    count, permanent = ban_info
    duration = "навсегда" if permanent else fmt_duration(BAN_STEPS[count - 1])
    await log_action(chat_id, user_name, "spam_ban", f"Нарушение #{count}, бан: {duration}")

    # Волонтёр, ожидавший одобрения, получил бан за спам — заявка автоматически отклоняется
    rejected_name = await reject_volunteer(chat_id)
    if rejected_name:
        await log_action(chat_id, user_name, "auto_reject_spam", "Заявка волонтёра отклонена из-за бана за спам")
        await notify_admins(
            f"⚠️ Заявка волонтёра <b>{esc(rejected_name)}</b> (ID <code>{chat_id}</code>) "
            f"автоматически отклонена: бан за спам.",
            parse_mode="HTML"
        )

    if permanent:
        return PERMANENT_BAN_TEXT
    return f"🚫 Слишком много запросов. Вы временно заблокированы на {duration}."


async def cleanup_violations():
    """Удаляет устаревшие отметки запросов (старше часа) и сбрасывает счётчик после 24 ч без нарушений."""
    pool = await get_db_pool()
    if not pool:
        return
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE user_violations SET recent_requests = ARRAY("
                "SELECT t FROM unnest(recent_requests) AS t WHERE t > NOW() - INTERVAL '1 hour') "
                "WHERE cardinality(recent_requests) > 0"
            )
            await conn.execute(
                "UPDATE user_violations SET violation_count = 0 "
                "WHERE NOT is_permanent AND violation_count > 0 AND last_violation < NOW() - INTERVAL '24 hours'"
            )
    except Exception as e:
        print(f"Ошибка cleanup_violations: {e!r}")


async def cleanup_loop():
    """Фоновая задача: раз в час чистит старые данные о запросах."""
    while True:
        await cleanup_violations()
        await asyncio.sleep(3600)


# --- MIDDLEWARE: спам-защита и доступ по модерации ---

def get_event_chat_id(event):
    if isinstance(event, types.Message):
        return event.chat.id
    if isinstance(event, types.CallbackQuery):
        return event.from_user.id
    return None


async def notify_blocked(event, text: str):
    if isinstance(event, types.CallbackQuery):
        await event.answer(text[:200], show_alert=True)
    else:
        await event.answer(text)


class ModerationMiddleware(BaseMiddleware):
    async def __call__(
        self,
        handler: Callable[[Any, Dict[str, Any]], Awaitable[Any]],
        event: Any,
        data: Dict[str, Any]
    ) -> Any:
        chat_id = get_event_chat_id(event)
        # Администратор не проверяется
        if chat_id is None or is_admin(chat_id):
            return await handler(event, data)

        text = event.text if isinstance(event, types.Message) and event.text else ""
        command = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
        user_name = event.from_user.first_name or "anon"

        # 1. Спам-защита — для всех ролей
        if command not in SPAM_EXEMPT_COMMANDS and text != BTN_HELP:
            spam_text = await check_spam(chat_id, user_name)
            if spam_text:
                await notify_blocked(event, spam_text)
                return None

        # 2. Доступ: неодобренные волонтёры и исключённые пользователи
        if command not in ACCESS_EXEMPT_COMMANDS:
            state = await get_moderation_state(chat_id)
            if state and state['is_registered']:
                block_text = None
                if not state['is_active']:
                    block_text = REJECTED_TEXT if state['deactivation_reason'] == 'rejected' else DEACTIVATED_TEXT
                elif state['role'] == 'volunteer' and not state['is_approved']:
                    block_text = PENDING_TEXT
                if block_text:
                    await notify_blocked(event, block_text)
                    return None

        return await handler(event, data)


dp.message.outer_middleware(ModerationMiddleware())
dp.callback_query.outer_middleware(ModerationMiddleware())


# --- КЛАВИАТУРЫ ---

BTN_CREATE_REQUEST = "🆕 Создать заявку"
BTN_MY_REQUESTS = "📋 Мои заявки"
BTN_AVAILABLE = "🔍 Доступные заявки"
BTN_PROFILE = "👤 Профиль"
BTN_RATING = "🏆 Рейтинг волонтёров"
BTN_LEVELS = "🏅 Уровни"
BTN_HELP = "📖 Справка"

BTN_STATS = "📊 Статистика"
BTN_USERS = "👥 Пользователи"
BTN_LOGS = "📋 Логи"
BTN_BROADCAST = "📢 Рассылка"
BTN_PENDING = "⏳ Заявки волонтёров"
BTN_VIOLATIONS = "⚠️ Нарушения"
BTN_EXCLUDE = "🚫 Исключить"
BTN_RESTORE = "♻️ Восстановить"
BTN_BACK = "◀️ Главное меню"


def get_volunteer_keyboard():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_AVAILABLE)],
            [KeyboardButton(text=BTN_MY_REQUESTS)],
            [KeyboardButton(text=BTN_PROFILE), KeyboardButton(text=BTN_RATING)],
            [KeyboardButton(text=BTN_LEVELS)],
            [KeyboardButton(text=BTN_HELP)],
        ],
        resize_keyboard=True,
        input_field_placeholder="Меню волонтёра"
    )


def get_elderly_keyboard():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_CREATE_REQUEST)],
            [KeyboardButton(text=BTN_MY_REQUESTS)],
            [KeyboardButton(text=BTN_PROFILE)],
            [KeyboardButton(text=BTN_HELP)],
        ],
        resize_keyboard=True,
        input_field_placeholder="Меню подопечного"
    )


def get_admin_keyboard():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_STATS), KeyboardButton(text=BTN_USERS)],
            [KeyboardButton(text=BTN_PENDING), KeyboardButton(text=BTN_VIOLATIONS)],
            [KeyboardButton(text=BTN_EXCLUDE), KeyboardButton(text=BTN_RESTORE)],
            [KeyboardButton(text=BTN_LOGS), KeyboardButton(text=BTN_BROADCAST)],
            [KeyboardButton(text=BTN_BACK)],
        ],
        resize_keyboard=True,
        input_field_placeholder="Админ-панель"
    )


def get_main_keyboard(role: str):
    if role == 'volunteer':
        return get_volunteer_keyboard()
    elif role == 'elderly':
        return get_elderly_keyboard()
    return get_elderly_keyboard()


# --- ПРОВЕРКА РЕГИСТРАЦИИ ---

async def check_registered(message: types.Message) -> bool:
    if is_admin(message.chat.id):
        await ensure_user(message.chat.id, message.from_user.username or "anon", message.from_user.first_name)
        return True
    if not await is_registered(message.chat.id):
        await message.answer(
            "⚠️ <b>Сначала зарегистрируйтесь!</b>\n\n"
            "Используйте команду /register, чтобы указать имя, роль и контакты.\n"
            "После регистрации станут доступны все функции.",
            parse_mode="HTML"
        )
        return False
    return True


# --- РЕГИСТРАЦИЯ ---

@dp.message(Command('cancel'))
async def cmd_cancel(message: types.Message, state: FSMContext):
    await state.clear()
    kb = get_admin_keyboard() if is_admin(message.chat.id) else get_main_keyboard('elderly')
    await message.answer("❌ Действие отменено.", reply_markup=kb)


@dp.message(Command('register'))
async def cmd_register(message: types.Message, state: FSMContext):
    if await is_registered(message.chat.id):
        await message.answer("✅ Вы уже зарегистрированы! Используйте /profile для просмотра профиля.")
        return
    await ensure_user(message.chat.id, message.from_user.username or "anon", message.from_user.first_name)
    await message.answer(
        "📝 <b>Регистрация в «Донор Света»</b>\n\n"
        "Введите ваше имя:\n"
        "Пример: <code>Мария Ивановна</code>\n\n"
        "Отмена: /cancel",
        parse_mode="HTML"
    )
    await state.set_state(RegisterStates.waiting_for_name)


@dp.message(RegisterStates.waiting_for_name, F.text)
async def process_name(message: types.Message, state: FSMContext):
    name = message.text.strip()
    if name.startswith("/"):
        await message.answer("Введите имя текстом или отправьте /cancel для отмены.")
        return
    if len(name) < 2 or len(name) > 50:
        await message.answer("❌ Имя должно быть от 2 до 50 символов. Попробуйте ещё раз.")
        return
    await state.update_data(name=name)

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🤝 Я волонтёр (помогаю)", callback_data="role_volunteer")],
        [InlineKeyboardButton(text="👴 Я подопечный (нужна помощь)", callback_data="role_elderly")]
    ])
    await message.answer(
        f"✅ Имя сохранено: <b>{esc(name)}</b>\n\n"
        "Выберите вашу роль:",
        reply_markup=kb,
        parse_mode="HTML"
    )


@dp.callback_query(F.data == "role_volunteer")
async def process_role_volunteer(callback: types.CallbackQuery, state: FSMContext):
    await callback.answer()
    await state.update_data(role='volunteer')
    await callback.message.answer(
        "📱 Введите ваш номер телефона:\n"
        "Пример: <code>+7 (999) 123-45-67</code>\n\n"
        "Отмена: /cancel",
        parse_mode="HTML"
    )
    await state.set_state(RegisterStates.waiting_for_phone)


@dp.callback_query(F.data == "role_elderly")
async def process_role_elderly(callback: types.CallbackQuery, state: FSMContext):
    await callback.answer()
    await state.update_data(role='elderly')
    await callback.message.answer(
        "📱 Введите ваш номер телефона:\n"
        "Пример: <code>+7 (999) 123-45-67</code>\n\n"
        "Отмена: /cancel",
        parse_mode="HTML"
    )
    await state.set_state(RegisterStates.waiting_for_phone)


@dp.message(RegisterStates.waiting_for_phone, F.text)
async def process_phone(message: types.Message, state: FSMContext):
    phone = message.text.strip()
    if phone.startswith("/"):
        await message.answer("Введите номер телефона текстом или отправьте /cancel для отмены.")
        return
    if len(phone) < 10 or not any(c.isdigit() for c in phone):
        await message.answer("❌ Некорректный номер телефона. Попробуйте ещё раз.")
        return
    await state.update_data(phone=phone)
    await message.answer(
        "🏠 Введите ваш адрес:\n"
        "Пример: <code>ул. Ленина, д. 10, кв. 5</code>\n\n"
        "Отмена: /cancel",
        parse_mode="HTML"
    )
    await state.set_state(RegisterStates.waiting_for_address)


@dp.message(RegisterStates.waiting_for_address, F.text)
async def process_address(message: types.Message, state: FSMContext):
    data = await state.get_data()
    name = data.get('name')
    role = data.get('role')
    phone = data.get('phone')
    address = message.text.strip()

    if address.startswith("/"):
        await message.answer("Введите адрес текстом или отправьте /cancel для отмены.")
        return
    if len(address) < 5:
        await message.answer("❌ Адрес слишком короткий. Попробуйте ещё раз.")
        return

    # Сохраняем адрес в state, но НЕ в БД — сначала нужно согласие
    await state.update_data(address=address)

    # Показываем экран согласия на обработку ПДн (152-ФЗ)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Даю согласие на обработку персональных данных", callback_data="consent_yes")],
        [InlineKeyboardButton(text="❌ Отмена регистрации", callback_data="consent_no")]
    ])

    await message.answer(
        "📋 <b>Согласие на обработку персональных данных</b>\n\n"
        "В соответствии с Федеральным законом №152-ФЗ «О персональных данных» "
        "вы даёте согласие на обработку следующих персональных данных:\n\n"
        "• Имя\n"
        "• Номер телефона\n"
        "• Адрес проживания\n"
        "• Telegram ID\n\n"
        "<b>Цель обработки:</b> координация волонтёрской помощи, "
        "связь между волонтёрами и подопечными.\n\n"
        "<b>Срок обработки:</b> до отзыва согласия.\n\n"
        "Вы имеете право:\n"
        "• Отозвать согласие в любой момент командой /delete_my_data\n"
        "• Запросить информацию об обработке ваших данных\n\n"
        "Полный текст Политики обработки персональных данных:\n"
        "https://github.com/NARIKLARIK/donor-svet-bot/blob/main/PRIVACY_POLICY.md\n\n"
        "Нажимая «Даю согласие», вы подтверждаете, что ознакомлены с Политикой "
        "и добровольно даёте согласие на обработку персональных данных.",
        reply_markup=kb,
        parse_mode="HTML"
    )


@dp.callback_query(F.data == "consent_yes")
async def process_consent_yes(callback: types.CallbackQuery, state: FSMContext):
    await callback.answer()

    data = await state.get_data()
    name = data.get('name')
    role = data.get('role')
    phone = data.get('phone')
    address = data.get('address')

    pool = await get_db_pool()
    if not pool:
        await callback.message.answer("⚠️ База данных недоступна. Попробуйте позже.")
        await state.clear()
        return

    # Волонтёры требуют одобрения администратора; подопечные активируются сразу
    is_approved = role != 'volunteer'

    try:
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE users SET full_name = $1, phone = $2, address = $3, role = $4, "
                "is_registered = TRUE, consent_given = TRUE, consent_date = NOW(), "
                "is_approved = $5, is_active = TRUE, deactivation_reason = NULL "
                "WHERE chat_id = $6",
                name, phone, address, role, is_approved, callback.message.chat.id
            )
    except Exception as e:
        print(f"Ошибка регистрации: {e!r}")
        await callback.message.answer("❌ Не удалось сохранить данные. Попробуйте ещё раз.")
        await state.clear()
        return

    await state.clear()
    await log_action(
        callback.message.chat.id, name, "register",
        f"Роль: {role}, Согласие ПДн: дано, " + ("ожидает одобрения" if not is_approved else "активен")
    )

    role_text = "волонтёром 🤝" if role == 'volunteer' else "подопечным 👴"

    if not is_approved:
        await callback.message.answer(
            f"✅ <b>Данные сохранены, {esc(name)}!</b>\n\n"
            f"👤 Имя: {esc(name)}\n"
            f"📱 Телефон: {esc(phone)}\n"
            f"🏠 Адрес: {esc(address)}\n"
            f"🎭 Роль: {role_text}\n"
            f"📋 Согласие на обработку ПДн: дано ✅\n\n"
            f"⏳ Ваша заявка на рассмотрении, администратор проверит её и вы получите уведомление.",
            reply_markup=ReplyKeyboardRemove(),
            parse_mode="HTML"
        )
        await notify_admins(
            f"🆕 <b>Новая заявка волонтёра</b>\n\n"
            f"👤 Имя: {esc(name)}\n"
            f"📱 Телефон: {esc(phone)}\n"
            f"🏠 Адрес: {esc(address)}\n"
            f"🆔 Telegram ID: <code>{callback.message.chat.id}</code>\n"
            f"🔗 Username: @{esc(callback.from_user.username or '—')}",
            reply_markup=admin_request_keyboard(callback.message.chat.id),
            parse_mode="HTML"
        )
        return

    await callback.message.answer(
        f"✅ <b>Регистрация завершена, {esc(name)}!</b>\n\n"
        f"👤 Имя: {esc(name)}\n"
        f"📱 Телефон: {esc(phone)}\n"
        f"🏠 Адрес: {esc(address)}\n"
        f"🎭 Роль: {role_text}\n"
        f"📋 Согласие на обработку ПДн: дано ✅\n\n"
        f"Теперь вам доступны все функции!\n"
        f"Используйте /help для просмотра списка.",
        reply_markup=get_elderly_keyboard(),
        parse_mode="HTML"
    )


@dp.callback_query(F.data == "consent_no")
async def process_consent_no(callback: types.CallbackQuery, state: FSMContext):
    await callback.answer()
    await state.clear()
    await callback.message.answer(
        "❌ Регистрация отменена.\n\n"
        "Без согласия на обработку персональных данных мы не можем предоставить доступ к сервису "
        "в соответствии с 152-ФЗ.\n\n"
        "Если вы передумаете, используйте /register.",
        parse_mode="HTML"
    )


# --- МОДЕРАЦИЯ ВОЛОНТЁРОВ (решение администратора) ---

async def decide_volunteer(chat_id: int, approve: bool, admin_chat_id: int):
    """Одобряет или отклоняет волонтёра, уведомляет его и пишет лог. Возвращает имя или None."""
    name = await approve_volunteer(chat_id) if approve else await reject_volunteer(chat_id)
    if not name:
        return None
    if approve:
        await notify_user(
            chat_id,
            "🎉 <b>Ваша заявка одобрена!</b>\n\nТеперь вам доступны все функции волонтёра. Используйте /help.",
            reply_markup=get_volunteer_keyboard(),
            parse_mode="HTML"
        )
    else:
        await notify_user(chat_id, f"❌ {REJECTED_TEXT}")
    await log_action(
        admin_chat_id, "admin",
        "approve_volunteer" if approve else "reject_volunteer",
        f"ID {chat_id}: {name}"
    )
    return name


@dp.callback_query(F.data.startswith("mod_"))
async def process_moderation_callback(callback: types.CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Доступ запрещён!", show_alert=True)
        return

    action, _, raw_id = callback.data.partition(":")
    try:
        chat_id = int(raw_id)
    except ValueError:
        await callback.answer("Некорректный ID", show_alert=True)
        return
    if action not in ("mod_approve", "mod_reject"):
        await callback.answer()
        return

    approve = action == "mod_approve"
    name = await decide_volunteer(chat_id, approve, callback.from_user.id)
    if not name:
        await callback.answer("Заявка уже обработана или не найдена", show_alert=True)
        return

    status = "✅ Одобрено администратором" if approve else "❌ Отклонено администратором"
    await callback.answer(status)
    try:
        await callback.message.edit_text(
            f"{callback.message.html_text}\n\n<b>{status}</b>",
            parse_mode="HTML"
        )
    except Exception as e:
        print(f"Не удалось обновить сообщение модерации: {e!r}")


# --- УДАЛЕНИЕ ДАННЫХ (отзыв согласия) ---

@dp.message(Command('delete_my_data'))
async def cmd_delete_my_data(message: types.Message):
    pool = await get_db_pool()
    if not pool:
        await message.answer("⚠️ База данных недоступна.")
        return

    try:
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT full_name, is_registered FROM users WHERE chat_id = $1",
                message.chat.id
            )

            if not row or not row['is_registered']:
                await message.answer("ℹ️ Вы не зарегистрированы в системе.")
                return

            name = row['full_name']

            # Удаляем все данные пользователя
            await conn.execute("DELETE FROM requests WHERE user_id = $1 OR volunteer_id = $1", message.chat.id)
            await conn.execute("DELETE FROM activity_logs WHERE chat_id = $1", message.chat.id)
            await conn.execute("DELETE FROM user_violations WHERE chat_id = $1", message.chat.id)
            await conn.execute("DELETE FROM users WHERE chat_id = $1", message.chat.id)

        await message.answer(
            f"✅ <b>Ваши данные полностью удалены из системы.</b>\n\n"
            f"Имя: {esc(name)}\n"
            f"Telegram ID: {message.chat.id}\n\n"
            f"Согласие на обработку персональных данных отозвано.\n"
            f"Все заявки, логи и профиль удалены.\n\n"
            f"Если вы хотите вернуться, используйте /register.",
            parse_mode="HTML"
        )

        await log_action(message.chat.id, name, "delete_data", "Пользователь отозвал согласие и удалил данные")
    except Exception as e:
        await message.answer("❌ Произошла ошибка при удалении данных. Попробуйте позже.")
        print(f"Ошибка удаления данных: {e!r}")


# --- СОЗДАНИЕ ЗАЯВКИ ---

@dp.message(Command('create'))
@dp.message(F.text == BTN_CREATE_REQUEST)
async def cmd_create_request(message: types.Message, state: FSMContext):
    if not await check_registered(message):
        return
    role = await get_user_role(message.chat.id)
    if role != 'elderly':
        await message.answer("⚠️ Создавать заявки могут только подопечные.")
        return

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=HELP_TYPES["products"], callback_data="type_products")],
        [InlineKeyboardButton(text=HELP_TYPES["pharmacy"], callback_data="type_pharmacy")],
        [InlineKeyboardButton(text=HELP_TYPES["cleaning"], callback_data="type_cleaning")],
        [InlineKeyboardButton(text=HELP_TYPES["walk"], callback_data="type_walk")],
        [InlineKeyboardButton(text=HELP_TYPES["other"], callback_data="type_other")],
    ])
    await message.answer(
        "🆕 <b>Создание заявки на помощь</b>\n\n"
        "Выберите тип помощи:",
        reply_markup=kb,
        parse_mode="HTML"
    )
    await state.set_state(RequestStates.waiting_for_type)


@dp.callback_query(F.data.startswith("type_"), RequestStates.waiting_for_type)
async def process_help_type(callback: types.CallbackQuery, state: FSMContext):
    await callback.answer()
    help_type = callback.data.replace("type_", "")
    await state.update_data(help_type=help_type)
    await callback.message.answer(
        f"✅ Выбран тип: {HELP_TYPES[help_type]}\n\n"
        "Опишите, какая помощь нужна:\n"
        "Пример: <code>Нужно купить хлеб, молоко и лекарства от давления</code>\n\n"
        "Отмена: /cancel",
        parse_mode="HTML"
    )
    await state.set_state(RequestStates.waiting_for_description)


@dp.message(RequestStates.waiting_for_description, F.text)
async def process_description(message: types.Message, state: FSMContext):
    data = await state.get_data()
    help_type = data.get('help_type')
    description = message.text.strip()

    if description.startswith("/"):
        await message.answer("Введите описание текстом или отправьте /cancel для отмены.")
        return
    if len(description) < 5:
        await message.answer("❌ Описание слишком короткое. Попробуйте ещё раз.")
        return
    if len(description) > 500:
        await message.answer("❌ Описание слишком длинное (макс. 500 символов).")
        return

    pool = await get_db_pool()
    if not pool:
        await message.answer("⚠️ База данных недоступна.")
        return

    try:
        async with pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO requests (user_id, help_type, description, status) VALUES ($1, $2, $3, 'new')",
                message.chat.id, help_type, description
            )
    except Exception as e:
        print(f"Ошибка создания заявки: {e!r}")
        await message.answer("❌ Не удалось создать заявку.")
        return

    await state.clear()
    await log_action(message.chat.id, message.from_user.first_name, "create_request", f"Тип: {help_type}")

    await message.answer(
        f"✅ <b>Заявка создана!</b>\n\n"
        f"Тип: {HELP_TYPES[help_type]}\n"
        f"Описание: {esc(description)}\n\n"
        f"Волонтёры увидят вашу заявку и смогут откликнуться.",
        parse_mode="HTML",
        reply_markup=get_elderly_keyboard()
    )


# --- ПРОСМОТР ЗАЯВОК ---

@dp.message(Command('myrequests'))
@dp.message(F.text == BTN_MY_REQUESTS)
async def cmd_my_requests(message: types.Message):
    if not await check_registered(message):
        return

    pool = await get_db_pool()
    if not pool:
        await message.answer("⚠️ База данных недоступна.")
        return

    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT id, help_type, description, status, volunteer_id, created_at FROM requests "
                "WHERE user_id = $1 ORDER BY created_at DESC LIMIT 10",
                message.chat.id
            )

        if not rows:
            await message.answer("📭 У вас пока нет заявок.")
            return

        text = "📋 <b>Ваши заявки:</b>\n\n"
        for row in rows:
            status_emoji = STATUS_EMOJI.get(row['status'], "❓")
            text += (
                f"{status_emoji} <b>#{row['id']}</b> {HELP_TYPES.get(row['help_type'], row['help_type'])}\n"
                f"   📝 {esc(row['description'][:100])}\n"
                f"   📅 {row['created_at'].strftime('%d.%m.%Y %H:%M')}\n\n"
            )

        await send_long(message, text, parse_mode="HTML")
    except Exception as e:
        await report_error(message, "списка заявок", e)


@dp.message(Command('available'))
@dp.message(F.text == BTN_AVAILABLE)
async def cmd_available(message: types.Message):
    if not await check_registered(message):
        return
    role = await get_user_role(message.chat.id)
    if role != 'volunteer':
        await message.answer("⚠️ Просматривать доступные заявки могут только волонтёры.")
        return

    pool = await get_db_pool()
    if not pool:
        await message.answer("⚠️ База данных недоступна.")
        return

    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT r.id, r.help_type, r.description, r.created_at, u.full_name, u.address, u.phone
                FROM requests r
                JOIN users u ON r.user_id = u.chat_id
                WHERE r.status = 'new' AND u.is_active = TRUE
                ORDER BY r.created_at DESC
                LIMIT 10
            """)

        if not rows:
            await message.answer("📭 Сейчас нет доступных заявок. Загляните позже!")
            return

        text = "🔍 <b>Доступные заявки:</b>\n\n"
        for row in rows:
            text += (
                f"🆕 <b>#{row['id']}</b> {HELP_TYPES.get(row['help_type'], row['help_type'])}\n"
                f"   👤 {esc(row['full_name'])}\n"
                f"   🏠 {esc(row['address'])}\n"
                f"   📱 {esc(row['phone'])}\n"
                f"   📝 {esc(row['description'][:100])}\n"
                f"   📅 {row['created_at'].strftime('%d.%m.%Y %H:%M')}\n\n"
            )

        text += "💡 Чтобы откликнуться, используйте /accept &lt;ID заявки&gt;"
        await send_long(message, text, parse_mode="HTML")
    except Exception as e:
        await report_error(message, "доступных заявок", e)


# --- ОТКЛИК НА ЗАЯВКУ ---

@dp.message(Command('accept'))
async def cmd_accept(message: types.Message):
    if not await check_registered(message):
        return
    role = await get_user_role(message.chat.id)
    if role != 'volunteer':
        await message.answer("⚠️ Откликаться на заявки могут только волонтёры.")
        return

    args = message.text.split()
    if len(args) < 2:
        await message.answer("❌ Формат: /accept <ID заявки>\nПример: <code>/accept 5</code>", parse_mode="HTML")
        return

    try:
        request_id = int(args[1])
    except ValueError:
        await message.answer("❌ ID должен быть числом.")
        return

    pool = await get_db_pool()
    if not pool:
        await message.answer("⚠️ База данных недоступна.")
        return

    try:
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT status, user_id FROM requests WHERE id = $1", request_id
            )
            if not row:
                await message.answer("❌ Заявка не найдена.")
                return
            if row['status'] != 'new':
                await message.answer("⚠️ Эта заявка уже не доступна (в работе или выполнена).")
                return

            # Вместо сразу "in_progress" — сохраняем pending_volunteer_id
            await conn.execute(
                "UPDATE requests SET pending_volunteer_id = $1 WHERE id = $2",
                message.chat.id, request_id
            )

        # Уведомляем подопечного
        volunteer_info = await get_user_info(message.chat.id)
        volunteer_name = volunteer_info['full_name'] if volunteer_info else "Неизвестно"
        
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Принять волонтёра", callback_data=f"accept_volunteer:{request_id}"),
                InlineKeyboardButton(text="❌ Отклонить", callback_data=f"reject_volunteer:{request_id}")
            ]
        ])
        
        await bot.send_message(
            row['user_id'],
            f"🔔 <b>На вашу заявку #{request_id} откликнулся волонтёр!</b>\n\n"
            f"👤 Имя: {esc(volunteer_name)}\n\n"
            f"Примите или отклоните волонтёра:",
            reply_markup=kb,
            parse_mode="HTML"
        )
        
        await message.answer(
            f"✅ <b>Вы откликнулись на заявку #{request_id}!</b>\n\n"
            f"Подопечный получил уведомление и подтвердит ваш отклик.\n"
            f"Вы получите уведомление после решения подопечного.",
            parse_mode="HTML"
        )
        await log_action(message.chat.id, message.from_user.first_name, "accept_request", f"Request ID: {request_id} (ожидает подтверждения)")
    except Exception as e:
        await report_error(message, "отклика на заявку", e)


@dp.callback_query(F.data.startswith("accept_volunteer:"))
async def process_accept_volunteer(callback: types.CallbackQuery):
    """Подопечный принимает волонтёра."""
    await callback.answer()
    
    request_id = int(callback.data.split(":")[1])
    pool = await get_db_pool()
    if not pool:
        await callback.message.answer("⚠️ База данных недоступна.")
        return
    
    try:
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT pending_volunteer_id, user_id FROM requests WHERE id = $1", request_id
            )
            if not row:
                await callback.message.answer("❌ Заявка не найдена.")
                return
            
            volunteer_id = row['pending_volunteer_id']
            if not volunteer_id:
                await callback.message.answer("⚠️ У заявки нет ожидающего волонтёра.")
                return
            
            # Меняем статус на "in_progress"
            await conn.execute(
                "UPDATE requests SET status = 'in_progress', volunteer_id = $1, pending_volunteer_id = NULL WHERE id = $2",
                volunteer_id, request_id
            )
        
        # Уведомляем волонтёра
        await bot.send_message(
            volunteer_id,
            f"✅ <b>Подопечный принял ваш отклик на заявку #{request_id}!</b>\n\n"
            f"Свяжитесь с подопечным по телефону из списка заявок.\n"
            f"После выполнения помощи используйте /done {request_id}",
            parse_mode="HTML"
        )
        
        # Начисляем XP волонтёру
        new_level = await add_xp(volunteer_id, XP_ACCEPT_REQUEST)
        
        await callback.message.edit_text(
            f"✅ <b>Вы приняли волонтёра!</b>\n\n"
            f"Заявка #{request_id} теперь в работе.\n"
            f"Волонтёр получил уведомление.",
            parse_mode="HTML"
        )
        
        await log_action(callback.message.chat.id, "user", "accept_volunteer", f"Request ID: {request_id}, Volunteer ID: {volunteer_id}")
    except Exception as e:
        await callback.message.answer("❌ Ошибка при принятии волонтёра.")
        print(f"Ошибка accept_volunteer: {e!r}")


@dp.callback_query(F.data.startswith("reject_volunteer:"))
async def process_reject_volunteer(callback: types.CallbackQuery):
    """Подопечный отклоняет волонтёра."""
    await callback.answer()
    
    request_id = int(callback.data.split(":")[1])
    pool = await get_db_pool()
    if not pool:
        await callback.message.answer("⚠️ База данных недоступна.")
        return
    
    try:
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT pending_volunteer_id FROM requests WHERE id = $1", request_id
            )
            if not row:
                await callback.message.answer("❌ Заявка не найдена.")
                return
            
            volunteer_id = row['pending_volunteer_id']
            if not volunteer_id:
                await callback.message.answer("⚠️ У заявки нет ожидающего волонтёра.")
                return
            
            # Очищаем pending_volunteer_id, заявка остаётся "new"
            await conn.execute(
                "UPDATE requests SET pending_volunteer_id = NULL WHERE id = $1",
                request_id
            )
        
        # Уведомляем волонтёра
        await bot.send_message(
            volunteer_id,
            f"❌ <b>Подопечный отклонил ваш отклик на заявку #{request_id}.</b>\n\n"
            f"Вы можете откликнуться на другие доступные заявки.",
            parse_mode="HTML"
        )
        
        await callback.message.edit_text(
            f"❌ <b>Вы отклонили волонтёра.</b>\n\n"
            f"Заявка #{request_id} снова доступна для других волонтёров.",
            parse_mode="HTML"
        )
        
        await log_action(callback.message.chat.id, "user", "reject_volunteer", f"Request ID: {request_id}, Volunteer ID: {volunteer_id}")
    except Exception as e:
        await callback.message.answer("❌ Ошибка при отклонении волонтёра.")
        print(f"Ошибка reject_volunteer: {e!r}")

# --- ЗАВЕРШЕНИЕ ЗАЯВКИ ---

@dp.message(Command('done'))
async def cmd_done_request(message: types.Message):
    if not await check_registered(message):
        return

    args = message.text.split()
    if len(args) < 2:
        await message.answer("❌ Формат: /done &lt;ID заявки&gt;\nПример: <code>/done 5</code>", parse_mode="HTML")
        return

    try:
        request_id = int(args[1])
    except ValueError:
        await message.answer("❌ ID должен быть числом.")
        return

    pool = await get_db_pool()
    if not pool:
        await message.answer("⚠️ База данных недоступна.")
        return

    try:
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT status, user_id, volunteer_id FROM requests WHERE id = $1", request_id
            )
            if not row:
                await message.answer("❌ Заявка не найдена.")
                return

            if message.chat.id != row['user_id'] and message.chat.id != row['volunteer_id'] and not is_admin(message.chat.id):
                await message.answer("⛔ У вас нет прав завершить эту заявку.")
                return

            if row['status'] == 'done':
                await message.answer("ℹ️ Эта заявка уже выполнена.")
                return

            await conn.execute(
                "UPDATE requests SET status = 'done', completed_at = NOW() WHERE id = $1",
                request_id
            )

        if row['volunteer_id']:
            new_level = await add_xp(row['volunteer_id'], XP_COMPLETE_REQUEST)
            if new_level:
                await bot.send_message(
                    row['volunteer_id'],
                    f"🎉 <b>Заявка #{request_id} выполнена!</b>\n{xp_message(XP_COMPLETE_REQUEST, new_level)}",
                    parse_mode="HTML"
                )

        await message.answer(f"✅ <b>Заявка #{request_id} отмечена как выполненная!</b>", parse_mode="HTML")
        await log_action(message.chat.id, message.from_user.first_name, "done_request", f"Request ID: {request_id}")
    except Exception as e:
        await report_error(message, "завершения заявки", e)


# --- ПРОФИЛЬ ---

@dp.message(Command('profile'))
@dp.message(F.text == BTN_PROFILE)
async def cmd_profile(message: types.Message):
    if not await check_registered(message):
        return

    pool = await get_db_pool()
    if not pool:
        await message.answer("⚠️ База данных недоступна.")
        return

    try:
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT full_name, username, phone, address, role, xp, level, consent_given FROM users WHERE chat_id = $1",
                message.chat.id
            )
            total_requests = await conn.fetchval(
                "SELECT COUNT(*) FROM requests WHERE user_id = $1", message.chat.id
            )
            done_requests = await conn.fetchval(
                "SELECT COUNT(*) FROM requests WHERE (user_id = $1 OR volunteer_id = $1) AND status = 'done'",
                message.chat.id
            )

        role_text = "🤝 Волонтёр" if row['role'] == 'volunteer' else "👴 Подопечный"
        xp = row['xp'] if row else 0
        level = level_for_xp(xp)
        progress, to_next = level_progress(xp)
        bar = "█" * (progress // 10) + "░" * (10 - progress // 10)
        to_next_text = f"до следующего: {to_next}" if to_next is not None else "максимальный уровень 🎉"

        consent_text = "✅ Дано" if row.get('consent_given') else "❌ Не дано"

        text = (
            f"╔══════════════════════════╗\n"
            f"        👤 <b>ВАШ ПРОФИЛЬ</b>\n"
            f"╚══════════════════════════╝\n\n"
            f"👤 <b>Имя:</b> {esc(row['full_name'])}\n"
            f"📱 <b>Телефон:</b> {esc(row['phone'])}\n"
            f"🏠 <b>Адрес:</b> {esc(row['address'])}\n"
            f"🎭 <b>Роль:</b> {role_text}\n"
            f"📋 <b>Согласие на ПДн:</b> {consent_text}\n"
        )

        if row['role'] == 'volunteer':
            text += (
                f"🏆 <b>Уровень:</b> {level} — {get_title(level)}\n"
                f"⭐ <b>XP:</b> {xp} ({to_next_text})\n"
                f"📊 <b>Прогресс:</b> [{bar}] {progress}%\n\n"
            )

        text += (
            f"📚 <b>Статистика:</b>\n"
            f"• Всего заявок: {total_requests or 0}\n"
            f"• Выполнено: {done_requests or 0}\n\n"
            f"💡 Помогайте чаще, чтобы повышать уровень!\n\n"
            f"🗑️ Чтобы удалить все ваши данные, используйте /delete_my_data"
        )

        await message.answer(text, parse_mode="HTML")
    except Exception as e:
        await report_error(message, "профиля", e)


# --- РЕЙТИНГ ВОЛОНТЁРОВ ---

@dp.message(Command('rating'))
@dp.message(F.text == BTN_RATING)
async def cmd_rating(message: types.Message):
    pool = await get_db_pool()
    if not pool:
        await message.answer("⚠️ База данных недоступна.")
        return

    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT full_name, username, xp, level FROM users "
                "WHERE is_registered = TRUE AND is_active = TRUE AND is_approved = TRUE AND role = 'volunteer' "
                "ORDER BY xp DESC LIMIT 10"
            )

        if not rows:
            await message.answer("🏆 Рейтинг волонтёров пока пуст. Зарегистрируйтесь как волонтёр!")
            return

        medals = ["🥇", "🥈", "🥉"]
        text = "╔══════════════════════════╗\n   🏆 <b>ТОП-10 ВОЛОНТЁРОВ</b>\n╚══════════════════════════╝\n\n"
        for i, row in enumerate(rows):
            prefix = medals[i] if i < 3 else f"  {i + 1}."
            display_name = esc(row['full_name'])
            text += f"{prefix} <b>{display_name}</b>\n   ⭐ {row['xp']} XP • Уровень {row['level']} ({get_title(row['level'])})\n\n"

        await message.answer(text, parse_mode="HTML")
    except Exception as e:
        await report_error(message, "рейтинга", e)


# --- УРОВНИ ---

@dp.message(Command('levels'))
@dp.message(F.text == BTN_LEVELS)
async def cmd_levels(message: types.Message):
    pool = await get_db_pool()
    user_xp = 0
    if pool:
        try:
            async with pool.acquire() as conn:
                row = await conn.fetchrow("SELECT xp FROM users WHERE chat_id = $1", message.chat.id)
                if row:
                    user_xp = row['xp']
        except Exception as e:
            print(f"Ошибка levels: {e}")

    user_level = level_for_xp(user_xp)
    text = (
        "╔══════════════════════════╗\n"
        "   🏅 <b>УРОВНИ ВОЛОНТЁРА</b>\n"
        "╚══════════════════════════╝\n\n"
        "Помогайте подопечным, получайте XP и повышайте свой статус!\n\n"
        f"{levels_scale_text()}\n\n"
    )

    if user_xp > 0:
        progress, to_next = level_progress(user_xp)
        bar = "█" * (progress // 10) + "░" * (10 - progress // 10)
        to_next_text = (
            f"Осталось {to_next} XP до следующего уровня!"
            if to_next is not None else "Вы достигли максимального уровня! 🎉"
        )
        text += (
            "──────────────────────\n"
            f"👤 <b>Ваш прогресс:</b>\n"
            f"⭐ XP: {user_xp} | Уровень: {user_level} ({get_title(user_level)})\n"
            f"📊 [{bar}] {progress}%\n"
            f"💡 {to_next_text}\n\n"
        )

    text += (
        f"💰 <b>Как получить XP:</b>\n"
        f"• Создать заявку: +{XP_CREATE_REQUEST} XP\n"
        f"• Откликнуться на заявку: +{XP_ACCEPT_REQUEST} XP\n"
        f"• Выполнить заявку: +{XP_COMPLETE_REQUEST} XP\n\n"
        "💡 <i>Совет: регулярная помощь — ключ к званию Легенды добра!</i>"
    )

    await message.answer(text, parse_mode="HTML")


# --- СПРАВКА ---

@dp.message(Command('help'))
@dp.message(F.text == BTN_HELP)
async def cmd_help(message: types.Message):
    text = (
        "╔══════════════════════════╗\n"
        "        📖 <b>СПРАВКА</b>\n"
        "╚══════════════════════════╝\n\n"
        "🚀 <b>Основные команды:</b>\n"
        "• /start — приветствие\n"
        "• /help — эта справка\n"
        "• /register — регистрация\n"
        "• /cancel — отменить действие\n\n"
        "📚 <b>Для подопечных:</b>\n"
        "• /create — создать заявку на помощь\n"
        "• /myrequests — мои заявки\n"
        "• /done &lt;ID&gt; — отметить выполненной\n\n"
        "🤝 <b>Для волонтёров:</b>\n"
        "• /available — доступные заявки\n"
        "• /accept &lt;ID&gt; — откликнуться на заявку\n"
        "• /done &lt;ID&gt; — отметить выполненной\n\n"
        "🏆 <b>Рейтинг и профиль:</b>\n"
        "• /profile — мой профиль\n"
        "• /rating — топ волонтёров\n"
        "• /levels — уровни и XP\n\n"
        "🔒 <b>Персональные данные (152-ФЗ):</b>\n"
        "• /delete_my_data — удалить все данные и отозвать согласие\n"
        "• Политика: https://github.com/NARIKLARIK/donor-svet-bot/blob/main/PRIVACY_POLICY.md\n\n"
        f"📈 <b>Уровни:</b>\n{levels_scale_text()}\n\n"
        "💡 <b>Совет:</b> помогайте чаще, чтобы повышать уровень!"
    )
    if is_admin(message.chat.id):
        text += (
            "\n\n🛠 <b>Для администратора:</b>\n"
            "• /admin — панель управления\n"
            "• /pending — заявки волонтёров на одобрение\n"
            "• /approve &lt;ID&gt; / /reject &lt;ID&gt; — одобрить / отклонить волонтёра\n"
            "• /exclude &lt;ID&gt; — исключить пользователя\n"
            "• /restore &lt;ID&gt; — восстановить исключённого\n"
            "• /violations — нарушения и баны\n"
            "• /unban &lt;ID&gt; — снять нарушения и бан\n"
            "• /users, /logs, /dbcheck, /broadcast &lt;текст&gt;"
        )
    await message.answer(text, parse_mode="HTML")


# --- АДМИН-КОМАНДЫ ---

async def admin_stats(message: types.Message):
    pool = await get_db_pool()
    if not pool:
        await message.answer("⚠️ База данных недоступна")
        return
    try:
        async with pool.acquire() as conn:
            total_users = await conn.fetchval("SELECT COUNT(*) FROM users WHERE is_registered = TRUE")
            volunteers = await conn.fetchval("SELECT COUNT(*) FROM users WHERE role = 'volunteer' AND is_registered = TRUE")
            elderly = await conn.fetchval("SELECT COUNT(*) FROM users WHERE role = 'elderly' AND is_registered = TRUE")
            total_requests = await conn.fetchval("SELECT COUNT(*) FROM requests")
            new_requests = await conn.fetchval("SELECT COUNT(*) FROM requests WHERE status = 'new'")
            done_requests = await conn.fetchval("SELECT COUNT(*) FROM requests WHERE status = 'done'")
            pending = await conn.fetchval(
                "SELECT COUNT(*) FROM users WHERE role = 'volunteer' AND is_registered = TRUE "
                "AND is_approved = FALSE AND is_active = TRUE"
            )
            inactive = await conn.fetchval("SELECT COUNT(*) FROM users WHERE is_registered = TRUE AND is_active = FALSE")

        text = (
            f"📊 <b>Статистика «Донор Света»:</b>\n\n"
            f"👥 Всего пользователей: <b>{total_users}</b>\n"
            f"🤝 Волонтёров: <b>{volunteers}</b>\n"
            f"👴 Подопечных: <b>{elderly}</b>\n"
            f"⏳ Волонтёров на одобрении: <b>{pending}</b>\n"
            f"🚫 Неактивных (исключено/отклонено): <b>{inactive}</b>\n\n"
            f"📋 Всего заявок: <b>{total_requests}</b>\n"
            f"🆕 Новых: <b>{new_requests}</b>\n"
            f"✅ Выполнено: <b>{done_requests}</b>"
        )
        await message.answer(text, parse_mode="HTML")
    except Exception as e:
        await report_error(message, "статистики", e)


async def admin_users(message: types.Message):
    pool = await get_db_pool()
    if not pool:
        await message.answer("⚠️ База данных недоступна")
        return
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT chat_id, username, full_name, role, xp, level, is_active, is_approved FROM users "
                "WHERE is_registered = TRUE ORDER BY xp DESC"
            )
        if not rows:
            await message.answer("Пользователей пока нет")
            return
        text = f"👥 <b>Пользователи ({len(rows)}):</b>\n\n"
        for row in rows:
            role_emoji = "🤝" if row['role'] == 'volunteer' else "👴"
            display_name = esc(row['full_name'])
            status = ""
            if not row['is_active']:
                status = " 🚫 неактивен"
            elif row['role'] == 'volunteer' and not row['is_approved']:
                status = " ⏳ на одобрении"
            text += f"{role_emoji} ID: <code>{row['chat_id']}</code> — {display_name}{status}\n"
            text += f"   ⭐ {row['xp']} XP (ур. {row['level']})\n\n"
        await send_long(message, text, parse_mode="HTML")
    except Exception as e:
        await report_error(message, "списка пользователей", e)


async def admin_logs(message: types.Message):
    pool = await get_db_pool()
    if not pool:
        await message.answer("⚠️ База данных недоступна")
        return
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT user_name, action, details, created_at FROM activity_logs "
                "ORDER BY created_at DESC LIMIT 15"
            )
        if not rows:
            await message.answer("Логи пусты")
            return
        text = "📋 <b>Последние действия:</b>\n\n"
        for row in rows:
            time_str = row['created_at'].strftime("%d.%m %H:%M")
            text += f"[{time_str}] {esc(row['user_name'] or 'anon')}: {esc(row['action'])}"
            if row['details']:
                text += f" — {esc(row['details'])}"
            text += "\n"
        await send_long(message, text, parse_mode="HTML")
    except Exception as e:
        await report_error(message, "логов", e)


async def do_broadcast(message: types.Message, text_to_send: str):
    if not text_to_send:
        await message.answer("Формат: /broadcast &lt;текст&gt;", parse_mode="HTML")
        return
    pool = await get_db_pool()
    if not pool:
        await message.answer("⚠️ База данных недоступна")
        return
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch("SELECT chat_id FROM users WHERE is_registered = TRUE AND is_active = TRUE")
        sent, failed = 0, 0
        for row in rows:
            try:
                await bot.send_message(
                    row['chat_id'], f"📢 <b>Объявление:</b>\n\n{esc(text_to_send)}", parse_mode="HTML"
                )
                sent += 1
            except Exception as e:
                print(f"Ошибка рассылки {row['chat_id']}: {e}")
                failed += 1
            await asyncio.sleep(0.05)
        await message.answer(f"✅ Рассылка завершена!\nОтправлено: {sent}\nОшибок: {failed}")
        await log_action(message.chat.id, "admin", "broadcast", text_to_send[:30])
    except Exception as e:
        await report_error(message, "рассылки", e)


@dp.message(Command('admin'))
async def cmd_admin(message: types.Message):
    if not is_admin(message.chat.id):
        await message.answer("⛔ Доступ запрещён!")
        return
    await message.answer("🛠 <b>АДМИН-ПАНЕЛЬ</b>\n\n👇 Выберите действие:",
                         reply_markup=get_admin_keyboard(), parse_mode="HTML")
    await admin_stats(message)
    await log_action(message.chat.id, "admin", "admin_panel")


@dp.message(Command('users'))
async def cmd_users(message: types.Message):
    if not is_admin(message.chat.id):
        await message.answer("⛔ Доступ запрещён!")
        return
    await log_action(message.chat.id, "admin", "view_users")
    await admin_users(message)


@dp.message(Command('logs'))
async def cmd_logs(message: types.Message):
    if not is_admin(message.chat.id):
        await message.answer("⛔ Доступ запрещён!")
        return
    await log_action(message.chat.id, "admin", "view_logs")
    await admin_logs(message)


@dp.message(Command('broadcast'))
async def cmd_broadcast(message: types.Message):
    if not is_admin(message.chat.id):
        await message.answer("⛔ Доступ запрещён!")
        return
    text_to_send = message.text.replace('/broadcast', '', 1).strip()
    await do_broadcast(message, text_to_send)


@dp.message(Command('dbcheck'))
async def cmd_dbcheck(message: types.Message):
    if not is_admin(message.chat.id):
        await message.answer("⛔ Доступ запрещён!")
        return
    pool = await get_db_pool()
    if not pool:
        await message.answer("⚠️ База данных недоступна")
        return
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT table_name, column_name, data_type FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name IN ('users', 'requests', 'activity_logs') "
                "ORDER BY table_name, ordinal_position"
            )
        text = "🗄 <b>Структура БД:</b>\n"
        current = None
        for r in rows:
            if r['table_name'] != current:
                current = r['table_name']
                text += f"\n<b>{current}</b>\n"
            text += f"• {r['column_name']} — {r['data_type']}\n"
        await send_long(message, text, parse_mode="HTML")
    except Exception as e:
        await report_error(message, "dbcheck", e)


# --- МОДЕРАЦИЯ И НАРУШЕНИЯ (админ) ---

def parse_id(text) -> int | None:
    try:
        return int(str(text).strip())
    except (ValueError, TypeError):
        return None


def parse_id_arg(message: types.Message) -> int | None:
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        return None
    return parse_id(parts[1])


async def admin_pending(message: types.Message):
    rows = await get_pending_volunteers()
    if rows is None:
        await message.answer("⚠️ База данных недоступна")
        return
    if not rows:
        await message.answer("✅ Заявок волонтёров на одобрение нет.")
        return
    text = f"⏳ <b>Заявки волонтёров на одобрении ({len(rows)}):</b>\n\n"
    for r in rows:
        date_str = r['consent_date'].strftime('%d.%m.%Y %H:%M') if r['consent_date'] else "—"
        text += (
            f"👤 {esc(r['full_name'])} — ID: <code>{r['chat_id']}</code>\n"
            f"   📱 {esc(r['phone'])}\n"
            f"   🏠 {esc(r['address'])}\n"
            f"   🔗 @{esc(r['username'] or '—')} • 📅 {date_str}\n\n"
        )
    text += "💡 Одобрить: /approve &lt;ID&gt;\nОтклонить: /reject &lt;ID&gt;"
    await send_long(message, text, parse_mode="HTML")
    await log_action(message.chat.id, "admin", "view_pending", f"Заявок: {len(rows)}")


async def admin_exclude_user(message: types.Message, chat_id: int):
    if chat_id in ADMIN_IDS:
        await message.answer("⚠️ Нельзя исключить администратора.")
        return
    name = await exclude_user(chat_id)
    if not name:
        await message.answer("❌ Пользователь не найден или уже неактивен.")
        return
    await notify_user(chat_id, f"🚫 {DEACTIVATED_TEXT}")
    await message.answer(
        f"🚫 Пользователь <b>{esc(name)}</b> (ID <code>{chat_id}</code>) исключён. "
        f"Данные сохранены для истории.",
        parse_mode="HTML"
    )
    await log_action(message.chat.id, "admin", "exclude_user", f"ID {chat_id}: {name}")


async def admin_restore_user(message: types.Message, chat_id: int):
    row = await restore_user(chat_id)
    if not row:
        await message.answer("❌ Неактивный пользователь с таким ID не найден.")
        return
    name = row['full_name']
    if row['role'] == 'volunteer' and not row['is_approved']:
        await notify_user(chat_id, "♻️ Ваш аккаунт восстановлен.\n\n" + PENDING_TEXT)
        note = "Заявка волонтёра снова ожидает одобрения (/approve)."
    else:
        await notify_user(
            chat_id,
            "♻️ Ваш аккаунт восстановлен администратором. Можете пользоваться ботом.",
            reply_markup=get_main_keyboard(row['role'])
        )
        note = "Доступ восстановлен."
    await message.answer(
        f"♻️ Пользователь <b>{esc(name)}</b> (ID <code>{chat_id}</code>) восстановлен. {note}",
        parse_mode="HTML"
    )
    await log_action(message.chat.id, "admin", "restore_user", f"ID {chat_id}: {name}")


async def admin_violations(message: types.Message):
    pool = await get_db_pool()
    if not pool:
        await message.answer("⚠️ База данных недоступна")
        return
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT v.chat_id, v.violation_count, v.banned_until, v.is_permanent, v.last_violation, u.full_name "
                "FROM user_violations v LEFT JOIN users u ON u.chat_id = v.chat_id "
                "WHERE v.is_permanent OR v.violation_count > 0 "
                "OR (v.banned_until IS NOT NULL AND v.banned_until > NOW()) "
                "ORDER BY v.last_violation DESC NULLS LAST LIMIT 30"
            )
    except Exception as e:
        await report_error(message, "списка нарушений", e)
        return

    if not rows:
        await message.answer("✅ Нарушений и банов нет.")
        return

    now = datetime.now(timezone.utc)
    text = f"⚠️ <b>Нарушения и баны ({len(rows)}):</b>\n\n"
    for r in rows:
        if r['is_permanent']:
            status = "🚫 перманентный бан"
        elif r['banned_until'] and r['banned_until'] > now:
            status = f"⏳ бан ещё {fmt_duration(r['banned_until'] - now)}"
        else:
            status = "⚠️ без активного бана"
        last = r['last_violation'].astimezone(TZ).strftime('%d.%m %H:%M') if r['last_violation'] else "—"
        text += (
            f"👤 {esc(r['full_name'] or 'неизвестно')} — ID <code>{r['chat_id']}</code>\n"
            f"   {status} • нарушений: {r['violation_count']} • последнее: {last}\n\n"
        )
    text += "💡 Снять нарушения и бан: /unban &lt;ID&gt;"
    await send_long(message, text, parse_mode="HTML")
    await log_action(message.chat.id, "admin", "view_violations", f"Записей: {len(rows)}")


async def admin_unban(message: types.Message, chat_id: int):
    pool = await get_db_pool()
    if not pool:
        await message.answer("⚠️ База данных недоступна")
        return
    try:
        async with pool.acquire() as conn:
            found = await conn.fetchval(
                "UPDATE user_violations SET violation_count = 0, banned_until = NULL, "
                "is_permanent = FALSE, recent_requests = '{}' WHERE chat_id = $1 RETURNING chat_id",
                chat_id
            )
    except Exception as e:
        await report_error(message, "разбана", e)
        return
    if not found:
        await message.answer("❌ Для этого ID нет записей о нарушениях.")
        return
    await notify_user(chat_id, "✅ Ваш доступ к боту восстановлен администратором. Пожалуйста, соблюдайте правила.")
    await message.answer(f"✅ Нарушения сброшены, бан снят (ID <code>{chat_id}</code>).", parse_mode="HTML")
    await log_action(message.chat.id, "admin", "unban", f"ID {chat_id}")


@dp.message(Command('pending'))
@dp.message(F.text == BTN_PENDING)
async def cmd_pending(message: types.Message):
    if not is_admin(message.chat.id):
        await message.answer("⛔ Доступ запрещён!")
        return
    await admin_pending(message)


@dp.message(Command('approve'))
async def cmd_approve(message: types.Message):
    if not is_admin(message.chat.id):
        await message.answer("⛔ Доступ запрещён!")
        return
    chat_id = parse_id_arg(message)
    if chat_id is None:
        await message.answer("❌ Формат: /approve &lt;ID&gt;", parse_mode="HTML")
        return
    name = await decide_volunteer(chat_id, True, message.chat.id)
    if not name:
        await message.answer("❌ Заявка не найдена или уже обработана.")
        return
    await message.answer(f"✅ Волонтёр <b>{esc(name)}</b> (ID <code>{chat_id}</code>) одобрен.", parse_mode="HTML")


@dp.message(Command('reject'))
async def cmd_reject(message: types.Message):
    if not is_admin(message.chat.id):
        await message.answer("⛔ Доступ запрещён!")
        return
    chat_id = parse_id_arg(message)
    if chat_id is None:
        await message.answer("❌ Формат: /reject &lt;ID&gt;", parse_mode="HTML")
        return
    name = await decide_volunteer(chat_id, False, message.chat.id)
    if not name:
        await message.answer("❌ Заявка не найдена или уже обработана.")
        return
    await message.answer(f"❌ Заявка волонтёра <b>{esc(name)}</b> (ID <code>{chat_id}</code>) отклонена.", parse_mode="HTML")


@dp.message(Command('exclude'))
async def cmd_exclude(message: types.Message):
    if not is_admin(message.chat.id):
        await message.answer("⛔ Доступ запрещён!")
        return
    chat_id = parse_id_arg(message)
    if chat_id is None:
        await message.answer("❌ Формат: /exclude &lt;ID&gt;", parse_mode="HTML")
        return
    await admin_exclude_user(message, chat_id)


@dp.message(Command('restore'))
async def cmd_restore(message: types.Message):
    if not is_admin(message.chat.id):
        await message.answer("⛔ Доступ запрещён!")
        return
    chat_id = parse_id_arg(message)
    if chat_id is None:
        await message.answer("❌ Формат: /restore &lt;ID&gt;", parse_mode="HTML")
        return
    await admin_restore_user(message, chat_id)


@dp.message(Command('violations'))
@dp.message(F.text == BTN_VIOLATIONS)
async def cmd_violations(message: types.Message):
    if not is_admin(message.chat.id):
        await message.answer("⛔ Доступ запрещён!")
        return
    await admin_violations(message)


@dp.message(Command('unban'))
async def cmd_unban(message: types.Message):
    if not is_admin(message.chat.id):
        await message.answer("⛔ Доступ запрещён!")
        return
    chat_id = parse_id_arg(message)
    if chat_id is None:
        await message.answer("❌ Формат: /unban &lt;ID&gt;", parse_mode="HTML")
        return
    await admin_unban(message, chat_id)


@dp.message(F.text == BTN_EXCLUDE)
async def btn_exclude(message: types.Message, state: FSMContext):
    if not is_admin(message.chat.id):
        await message.answer("⛔ Доступ запрещён!")
        return
    await state.set_state(AdminStates.waiting_for_exclude_id)
    await message.answer(
        "🚫 <b>Исключение пользователя</b>\n\nОтправьте Telegram ID пользователя.\nОтмена: /cancel",
        parse_mode="HTML"
    )


@dp.message(F.text == BTN_RESTORE)
async def btn_restore(message: types.Message, state: FSMContext):
    if not is_admin(message.chat.id):
        await message.answer("⛔ Доступ запрещён!")
        return
    await state.set_state(AdminStates.waiting_for_restore_id)
    await message.answer(
        "♻️ <b>Восстановление пользователя</b>\n\nОтправьте Telegram ID исключённого пользователя.\nОтмена: /cancel",
        parse_mode="HTML"
    )


@dp.message(AdminStates.waiting_for_exclude_id, F.text)
async def process_exclude_id(message: types.Message, state: FSMContext):
    if not is_admin(message.chat.id):
        await state.clear()
        return
    chat_id = parse_id(message.text)
    if chat_id is None:
        await message.answer("❌ Введите числовой Telegram ID или отправьте /cancel.")
        return
    await state.clear()
    await admin_exclude_user(message, chat_id)


@dp.message(AdminStates.waiting_for_restore_id, F.text)
async def process_restore_id(message: types.Message, state: FSMContext):
    if not is_admin(message.chat.id):
        await state.clear()
        return
    chat_id = parse_id(message.text)
    if chat_id is None:
        await message.answer("❌ Введите числовой Telegram ID или отправьте /cancel.")
        return
    await state.clear()
    await admin_restore_user(message, chat_id)


# --- ОБРАБОТЧИКИ КНОПОК ---

@dp.message(F.text == BTN_STATS)
async def btn_admin_stats(message: types.Message):
    if not is_admin(message.chat.id):
        await message.answer("⛔ Доступ запрещён!")
        return
    await log_action(message.chat.id, "admin", "view_stats")
    await admin_stats(message)


@dp.message(F.text == BTN_USERS)
async def btn_admin_users(message: types.Message):
    if not is_admin(message.chat.id):
        await message.answer("⛔ Доступ запрещён!")
        return
    await log_action(message.chat.id, "admin", "view_users")
    await admin_users(message)


@dp.message(F.text == BTN_LOGS)
async def btn_admin_logs(message: types.Message):
    if not is_admin(message.chat.id):
        await message.answer("⛔ Доступ запрещён!")
        return
    await log_action(message.chat.id, "admin", "view_logs")
    await admin_logs(message)


@dp.message(F.text == BTN_BROADCAST)
async def btn_admin_broadcast(message: types.Message, state: FSMContext):
    if not is_admin(message.chat.id):
        await message.answer("⛔ Доступ запрещён!")
        return
    await state.set_state(AdminStates.waiting_for_broadcast)
    await message.answer(
        "📢 <b>Рассылка</b>\n\n"
        "Отправьте следующим сообщением текст для всех пользователей.\n\n"
        "Отмена: /cancel",
        parse_mode="HTML"
    )


@dp.message(AdminStates.waiting_for_broadcast, F.text)
async def process_broadcast(message: types.Message, state: FSMContext):
    if not is_admin(message.chat.id):
        await state.clear()
        return
    await state.clear()
    await do_broadcast(message, message.text.strip())


@dp.message(F.text == BTN_BACK)
async def btn_back(message: types.Message):
    role = await get_user_role(message.chat.id)
    kb = get_admin_keyboard() if is_admin(message.chat.id) else get_main_keyboard(role or 'elderly')
    await message.answer(
        "🏠 <b>Главное меню</b>\n\nВыберите действие:",
        reply_markup=kb,
        parse_mode="HTML"
    )


# --- СТАРТ ---

@dp.message(Command('start'))
async def cmd_start(message: types.Message, state: FSMContext):
    await state.clear()
    await ensure_user(message.chat.id, message.from_user.username or "anon", message.from_user.first_name)

    if is_admin(message.chat.id):
        text = (
            f"╔══════════════════════════╗\n"
            f"   🛠 Привет, администратор!\n"
            f"╚══════════════════════════╝\n\n"
            f"Я <b>Донор Света</b> — бот для координации волонтёрской помощи 🤝\n\n"
            f"Используйте /admin для панели управления."
        )
        kb = get_admin_keyboard()
    elif await is_registered(message.chat.id):
        role = await get_user_role(message.chat.id)
        user_info = await get_user_info(message.chat.id)
        display_name = esc(user_info['full_name']) if user_info else esc(message.from_user.first_name)

        if role == 'volunteer':
            text = (
                f"╔══════════════════════════╗\n"
                f"   🤝 Привет, {display_name}!\n"
                f"╚══════════════════════════╝\n\n"
                f"Я <b>Донор Света</b> — бот для волонтёров 🌟\n\n"
                f"✨ <b>Что я умею:</b>\n"
                f"• Показывать заявки от подопечных\n"
                f"• Помогать откликаться на помощь\n"
                f"• Считать ваш рейтинг и уровень\n"
                f"• Награждать XP за добрые дела\n\n"
                f"👇 Выберите действие в меню ниже:"
            )
        else:
            text = (
                f"╔══════════════════════════╗\n"
                f"   👴 Привет, {display_name}!\n"
                f"╚══════════════════════════╝\n\n"
                f"Я <b>Донор Света</b> — бот для подопечных 💛\n\n"
                f"✨ <b>Что я умею:</b>\n"
                f"• Принимать заявки на помощь\n"
                f"• Находить волонтёров рядом\n"
                f"• Отслеживать статус заявок\n\n"
                f"👇 Выберите действие в меню ниже:"
            )
        kb = get_main_keyboard(role)
    else:
        text = (
            f"╔══════════════════════════╗\n"
            f"   👋 Привет, {esc(message.from_user.first_name)}!\n"
            f"╚══════════════════════════╝\n\n"
            f"Я <b>Донор Света</b> — бот для волонтёрской помощи 💛\n\n"
            f"«Донор света — принесём комфорт и уют в ваш дом»\n\n"
            f"⚠️ <b>Сначала зарегистрируйтесь!</b>\n\n"
            f"Используйте /register, чтобы указать имя, роль и контакты.\n"
            f"После регистрации станут доступны все функции.\n\n"
            f"Используйте /help, чтобы узнать команды."
        )
        kb = get_elderly_keyboard()

    await message.answer(text, reply_markup=kb, parse_mode="HTML")
    await log_action(message.chat.id, message.from_user.username or "anon", "start")


# --- НЕИЗВЕСТНЫЕ СООБЩЕНИЯ ---

@dp.message(StateFilter(None))
async def unknown_message(message: types.Message):
    if message.text and message.text.startswith("/"):
        text = "❓ Такой команды нет. Список команд: /help"
    else:
        text = "🤔 Не понял сообщение. Выберите действие в меню или напишите /help."
    role = await get_user_role(message.chat.id)
    kb = get_admin_keyboard() if is_admin(message.chat.id) else get_main_keyboard(role or 'elderly')
    await message.answer(text, reply_markup=kb)


# --- Flask ---

app = Flask(__name__)

@app.route('/')
def home():
    return "Donor Svet Bot is running!"

def run_flask():
    port = int(os.environ.get('PORT', 10000))
    app.run(host='0.0.0.0', port=port)

async def main():
    try:
        await init_db()
    except Exception as e:
        print(f"⚠️ Ошибка init_db: {e}")
    print("🚀 Запускаю Telegram-бота «Донор Света»...")
    cleanup_task = asyncio.create_task(cleanup_loop())
    try:
        await dp.start_polling(bot)
    finally:
        cleanup_task.cancel()
        await bot.session.close()
        if db_pool:
            await db_pool.close()

if __name__ == '__main__':
    flask_thread = threading.Thread(target=run_flask, daemon=True)
    flask_thread.start()
    print("🌐 HTTP-сервер запущен")
    asyncio.run(main())
