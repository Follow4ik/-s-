# -*- coding: utf-8 -*-
# ============================================================
# Бот «Отчуждённый берег» — единый файл
# Анонимный бот поддержки/обучения: пользователи выбирают админа,
# админы работают посменно с нормами выработки.
#
# Запуск:
#   export BOT_TOKEN="токен_от_BotFather"
#   export GROUP_ID="-100xxxxxxxxxx"
#   export OWNER_PASSWORD="пароль_владельца"
#   export ADMIN_PASSWORD="код_админов"
#   pip install aiogram aiosqlite
#   python bot.py
# ============================================================
import asyncio
import logging
import os
import re
from datetime import datetime, timezone, timedelta

import aiosqlite
from aiogram import Bot, Dispatcher, F, Router
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramForbiddenError
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import Message, CallbackQuery, ContentType
from aiogram.utils.keyboard import InlineKeyboardBuilder, ReplyKeyboardBuilder

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ==================== CONFIG ====================
# Локально работают значения по умолчанию.
# На хостинге можно задать переменные окружения — они перекрывают дефолты.
BOT_TOKEN = os.getenv("BOT_TOKEN", "8482360373:AAEb7noH5tm3D8YEl8PIelWSomYgi0fhd7w")
GROUP_ID = int(os.getenv("GROUP_ID", "-1005964485234"))
OWNER_PASSWORD = os.getenv("OWNER_PASSWORD", "1234")   # пароль /panel (владелец)
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "1234")   # код /apanel (админы)

SUPPORT_BOT = os.getenv("SUPPORT_BOT", "@tehpoddershka67_bot")
REVIEWS_BOT = os.getenv("REVIEWS_BOT", "@sky_of_Alienation_reviews")
DB_PATH = os.getenv("DB_PATH", "bot_data.db")

KYIV = timezone(timedelta(hours=3))            # UTC+3

# ==================== APP ====================
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())

# ==================== DB ====================

_db = None
_lock = asyncio.Lock()


def now_kyiv() -> datetime:
    return datetime.now(KYIV)


def today_str() -> str:
    return now_kyiv().strftime("%Y-%m-%d")


def fmt_dur(seconds) -> str:
    """3600 -> '1ч 00мин', 300 -> '5мин'"""
    seconds = max(0, int(seconds or 0))
    h, rem = divmod(seconds, 3600)
    m = rem // 60
    return f"{h}ч {m:02d}мин" if h else f"{m}мин"


async def get_db() -> aiosqlite.Connection:
    global _db
    if _db is None:
        _db = await aiosqlite.connect(DB_PATH)
        _db.row_factory = aiosqlite.Row
        await _db.execute("PRAGMA journal_mode=WAL")
        await _db.execute("PRAGMA busy_timeout=5000")
    return _db


async def q(sql, params=()):
    async with _lock:
        db = await get_db()
        cur = await db.execute(sql, params)
        return [dict(r) for r in await cur.fetchall()]


async def q1(sql, params=()):
    rows = await q(sql, params)
    return rows[0] if rows else None


async def run(sql, params=()):
    async with _lock:
        db = await get_db()
        await db.execute(sql, params)
        await db.commit()


async def init_db():
    db = await get_db()
    await db.executescript("""
    CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER PRIMARY KEY,
        topic_id INTEGER,
        mode TEXT DEFAULT 'none',
        banned INTEGER DEFAULT 0,
        blocked_bot INTEGER DEFAULT 0,
        muted_until TEXT,
        warns INTEGER DEFAULT 0,
        username TEXT,
        full_name TEXT,
        msg_from_user INTEGER DEFAULT 0,
        msg_from_group INTEGER DEFAULT 0,
        last_msg_at TEXT,
        role TEXT DEFAULT 'user',
        bound_tag TEXT,
        pending_admin TEXT,
        pending_since TEXT,
        admin_tag TEXT,
        created_at TEXT
    );
    CREATE TABLE IF NOT EXISTS admins (
        tag TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        norm_minutes INTEGER DEFAULT 240,
        notify INTEGER DEFAULT 1,
        rest_until TEXT,
        last_seen_at TEXT,
        created_at TEXT
    );
    CREATE TABLE IF NOT EXISTS shifts (
        tag TEXT PRIMARY KEY,
        started_at TEXT,
        accumulated INTEGER DEFAULT 0,
        day TEXT
    );
    CREATE TABLE IF NOT EXISTS shift_days (
        tag TEXT, day TEXT, total INTEGER,
        PRIMARY KEY (tag, day)
    );
    CREATE TABLE IF NOT EXISTS sticker_spam (
        user_id INTEGER PRIMARY KEY, sticker_id TEXT, count INTEGER DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS text_spam (
        user_id INTEGER PRIMARY KEY, text_hash TEXT, count INTEGER DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS stats_override (
        key TEXT PRIMARY KEY, value INTEGER
    );
    CREATE TABLE IF NOT EXISTS msg_map (
        user_id INTEGER, user_msg_id INTEGER, group_msg_id INTEGER, topic_id INTEGER,
        PRIMARY KEY (user_id, user_msg_id)
    );
    CREATE INDEX IF NOT EXISTS idx_msg_map_group ON msg_map(group_msg_id);
    CREATE TABLE IF NOT EXISTS testers (
        name TEXT PRIMARY KEY, on_rest INTEGER DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS admin_hi (
        tag_key TEXT PRIMARY KEY, tag TEXT, greeting TEXT
    );
    CREATE TABLE IF NOT EXISTS admin_notes (
        tag_key TEXT PRIMARY KEY, tag TEXT, note TEXT
    );
    CREATE TABLE IF NOT EXISTS user_notes (
        user_id INTEGER PRIMARY KEY, note TEXT, updated_at TEXT
    );
    """)
    await db.commit()
    # миграции для старых баз
    for col in [
        "ALTER TABLE users ADD COLUMN role TEXT DEFAULT 'user'",
        "ALTER TABLE users ADD COLUMN bound_tag TEXT",
        "ALTER TABLE users ADD COLUMN pending_admin TEXT",
        "ALTER TABLE users ADD COLUMN pending_since TEXT",
        "ALTER TABLE users ADD COLUMN admin_tag TEXT",
        "ALTER TABLE users ADD COLUMN blocked_bot INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN muted_until TEXT",
        "ALTER TABLE users ADD COLUMN warns INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN msg_from_user INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN msg_from_group INTEGER DEFAULT 0",
        "ALTER TABLE users ADD COLUMN last_msg_at TEXT",
    ]:
        try:
            await db.execute(col)
            await db.commit()
        except Exception:
            pass


# ==================== СМЕНЫ ====================

def _elapsed_since(iso: str) -> int:
    if not iso:
        return 0
    dt = datetime.fromisoformat(iso)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=KYIV)
    return max(0, int((now_kyiv() - dt).total_seconds()))


async def close_stale_shift(tag: str):
    """Если смена открыта вчерашним днём — автоматически закрыть её за тот день."""
    row = await q1("SELECT * FROM shifts WHERE tag=?", (tag,))
    if row and row["day"] != today_str():
        total = row["accumulated"] + _elapsed_since(row["started_at"])
        await run("INSERT OR REPLACE INTO shift_days (tag,day,total) VALUES (?,?,?)",
                  (tag, row["day"], total))
        await run("DELETE FROM shifts WHERE tag=?", (tag,))


async def shift_start(tag: str) -> bool:
    """Начать смену (или продолжить после паузы). False = уже на смене."""
    await close_stale_shift(tag)
    row = await q1("SELECT * FROM shifts WHERE tag=?", (tag,))
    if row:
        if row["started_at"]:
            return False
        await run("UPDATE shifts SET started_at=? WHERE tag=?",
                  (now_kyiv().isoformat(), tag))
        return True
    await run("INSERT INTO shifts (tag,started_at,accumulated,day) VALUES (?,?,0,?)",
              (tag, now_kyiv().isoformat(), today_str()))
    return True


async def shift_set_paused(tag: str, paused: bool) -> bool:
    """paused=True -> пауза (сохранить наработанное). False -> продолжить."""
    row = await q1("SELECT * FROM shifts WHERE tag=?", (tag,))
    if not row:
        return False
    if paused and row["started_at"]:
        acc = row["accumulated"] + _elapsed_since(row["started_at"])
        await run("UPDATE shifts SET accumulated=?, started_at=NULL WHERE tag=?", (acc, tag))
        return True
    if not paused and not row["started_at"]:
        await run("UPDATE shifts SET started_at=? WHERE tag=?", (now_kyiv().isoformat(), tag))
        return True
    return False


async def worked_today(tag: str) -> int:
    """Секунды, наработанные за сегодня (открытая сессия + закрытые сессии дня)."""
    row = await q1("SELECT * FROM shifts WHERE tag=? AND day=?", (tag, today_str()))
    if row:
        return row["accumulated"] + _elapsed_since(row["started_at"])
    d = await q1("SELECT total FROM shift_days WHERE tag=? AND day=?", (tag, today_str()))
    return d["total"] if d else 0


async def shift_finish(tag: str):
    """Закрыть смену: суммировать сессии за день, перенести в shift_days, удалить запись.
    Возвращает {tag, day, total} или None."""
    row = await q1("SELECT * FROM shifts WHERE tag=?", (tag,))
    if not row:
        return None
    total = row["accumulated"] + _elapsed_since(row["started_at"])
    await run("INSERT INTO shift_days (tag,day,total) VALUES (?,?,?) "
              "ON CONFLICT(tag,day) DO UPDATE SET total=total+excluded.total",
              (tag, row["day"], total))
    await run("DELETE FROM shifts WHERE tag=?", (tag,))
    return {"tag": tag, "day": row["day"], "total": total}


async def get_shift(tag: str):
    return await q1("SELECT * FROM shifts WHERE tag=?", (tag,))


# ==================== АДМИНЫ ====================

async def list_admins():
    return await q("SELECT * FROM admins ORDER BY name")


async def get_admin(tag: str):
    return await q1("SELECT * FROM admins WHERE tag=?", (tag,))


async def add_admin(name: str, tag: str, norm_minutes: int = 240):
    await run("INSERT OR REPLACE INTO admins (tag,name,norm_minutes,notify,created_at) "
              "VALUES (?,?,?,1,?)",
              (tag.upper(), name, norm_minutes, now_kyiv().strftime("%Y-%m-%d %H:%M:%S")))


async def del_admin(tag: str):
    await run("DELETE FROM admins WHERE tag=?", (tag.upper(),))


async def set_admin_norm(tag: str, minutes: int):
    await run("UPDATE admins SET norm_minutes=? WHERE tag=?", (minutes, tag))


async def set_admin_notify(tag: str, on: bool):
    await run("UPDATE admins SET notify=? WHERE tag=?", (1 if on else 0, tag))


async def set_admin_rest(tag: str, until_date):
    await run("UPDATE admins SET rest_until=? WHERE tag=?", (until_date, tag))


async def touch_admin_seen(tag: str):
    await run("UPDATE admins SET last_seen_at=? WHERE tag=?",
              (now_kyiv().strftime("%d.%m.%Y %H:%M"), tag))


async def admins_on_shift():
    return await q("SELECT a.* FROM admins a JOIN shifts s ON s.tag=a.tag "
                   "WHERE s.started_at IS NOT NULL AND s.day=?" , (today_str(),))


async def admins_by_recent():
    return await q("SELECT * FROM admins ORDER BY "
                   "CASE WHEN last_seen_at IS NULL THEN 1 ELSE 0 END, last_seen_at DESC")


# ==================== ПОЛЬЗОВАТЕЛИ ====================

async def get_user(user_id: int):
    return await q1("SELECT * FROM users WHERE user_id=?", (user_id,))


async def create_user(user_id: int, topic_id: int, username=None, full_name=None):
    await run("INSERT INTO users (user_id,topic_id,mode,banned,blocked_bot,warns,username,"
              "full_name,msg_from_user,msg_from_group,created_at) "
              "VALUES (?,?,'none',0,0,0,?,?,0,0,?) "
              "ON CONFLICT(user_id) DO UPDATE SET "
              "username=COALESCE(excluded.username,users.username), "
              "full_name=COALESCE(excluded.full_name,users.full_name)",
              (user_id, topic_id, username, full_name,
               now_kyiv().strftime("%Y-%m-%d %H:%M:%S")))


async def set_user_field(user_id: int, field: str, value):
    allowed = {"topic_id", "mode", "banned", "blocked_bot", "muted_until", "warns",
               "username", "full_name", "msg_from_user", "msg_from_group", "last_msg_at",
               "role", "bound_tag", "pending_admin", "pending_since", "admin_tag"}
    if field not in allowed:
        raise ValueError(field)
    await run(f"UPDATE users SET {field}=? WHERE user_id=?", (value, user_id))


async def add_warn(user_id: int) -> int:
    await run("UPDATE users SET warns=COALESCE(warns,0)+1 WHERE user_id=?", (user_id,))
    row = await q1("SELECT warns FROM users WHERE user_id=?", (user_id,))
    return row["warns"] if row else 0


async def reset_warns(user_id: int):
    await run("UPDATE users SET warns=0 WHERE user_id=?", (user_id,))


async def is_muted(user_id: int) -> bool:
    u = await get_user(user_id)
    if not u or not u.get("muted_until"):
        return False
    try:
        until = datetime.fromisoformat(u["muted_until"])
        if until.tzinfo is None:
            until = until.replace(tzinfo=KYIV)
        return now_kyiv() < until
    except Exception:
        return False


async def mark_active(user_id: int):
    await run("UPDATE users SET blocked_bot=0 WHERE user_id=?", (user_id,))


async def inc_msg(user_id: int, from_user: bool = True):
    col = "msg_from_user" if from_user else "msg_from_group"
    await run(f"UPDATE users SET {col}=COALESCE({col},0)+1, last_msg_at=? WHERE user_id=?",
              (now_kyiv().strftime("%Y-%m-%d %H:%M:%S"), user_id))


async def delete_user(user_id: int):
    await run("DELETE FROM users WHERE user_id=?", (user_id,))
    await run("DELETE FROM sticker_spam WHERE user_id=?", (user_id,))
    await run("DELETE FROM text_spam WHERE user_id=?", (user_id,))


async def get_user_by_topic(topic_id: int):
    return await q1("SELECT * FROM users WHERE topic_id=?", (topic_id,))


async def get_topics_by_admin(tag: str):
    return await q("SELECT * FROM users WHERE admin_tag=? OR admin_tag LIKE ? "
                   "ORDER BY last_msg_at DESC LIMIT 30", (tag, f"%{tag}%"))


async def list_all_topics(limit=30):
    return await q("SELECT * FROM users WHERE topic_id IS NOT NULL "
                   "ORDER BY last_msg_at DESC LIMIT ?", (limit,))


# ==================== СТАТИСТИКА / РАССЫЛКА ====================

async def get_override(key: str):
    row = await q1("SELECT value FROM stats_override WHERE key=?", (key,))
    return row["value"] if row else None


async def set_override(key: str, value: int):
    await run("INSERT OR REPLACE INTO stats_override (key,value) VALUES (?,?)", (key, value))


async def del_override(key: str):
    await run("DELETE FROM stats_override WHERE key=?", (key,))


async def get_stats():
    total = (await q1("SELECT COUNT(*) c FROM users"))["c"]
    banned = (await q1("SELECT COUNT(*) c FROM users WHERE banned=1"))["c"]
    blocked = (await q1("SELECT COUNT(*) c FROM users WHERE blocked_bot=1"))["c"]
    active = (await q1("SELECT COUNT(*) c FROM users WHERE mode!='none' AND banned=0 AND blocked_bot=0"))["c"]
    messages = (await q1("SELECT COALESCE(SUM(msg_from_user),0)+COALESCE(SUM(msg_from_group),0) c FROM users"))["c"]
    for key in ("total", "banned", "blocked", "active", "messages"):
        ov = await get_override(key)
        if ov is not None:
            if key == "total": total = ov
            elif key == "banned": banned = ov
            elif key == "blocked": blocked = ov
            elif key == "active": active = ov
            elif key == "messages": messages = ov
    return {"total": total, "banned": banned, "blocked": blocked,
            "active": active, "messages": messages}


async def get_user_ids(kind: str = "all", before_dt: str = None, user_ref: str = None):
    if kind == "one":
        ref = (user_ref or "").strip().lstrip("@")
        if ref.isdigit():
            rows = await q("SELECT user_id FROM users WHERE user_id=? AND banned=0", (int(ref),))
        else:
            rows = await q("SELECT user_id FROM users WHERE username=? AND banned=0", (ref,))
        return [r["user_id"] for r in rows]
    if kind == "active":
        rows = await q("SELECT user_id FROM users WHERE banned=0 AND blocked_bot=0 AND mode!='none'")
    elif kind == "before":
        rows = await q("SELECT user_id FROM users WHERE banned=0 AND blocked_bot=0 AND created_at<=?",
                       (before_dt,))
    else:
        rows = await q("SELECT user_id FROM users WHERE banned=0 AND blocked_bot=0")
    return [r["user_id"] for r in rows]


# ==================== MSG MAP ====================

async def save_msg_map(user_id, user_msg_id, group_msg_id, topic_id):
    await run("INSERT OR REPLACE INTO msg_map (user_id,user_msg_id,group_msg_id,topic_id) "
              "VALUES (?,?,?,?)", (user_id, user_msg_id, group_msg_id, topic_id))


async def get_map_by_user_msg(user_id, user_msg_id):
    return await q1("SELECT * FROM msg_map WHERE user_id=? AND user_msg_id=?", (user_id, user_msg_id))


async def get_map_by_group_msg(group_msg_id):
    return await q1("SELECT * FROM msg_map WHERE group_msg_id=?", (group_msg_id,))


# ==================== ПРОЧЕЕ (ресты/приветствия/заметки) ====================

async def list_testers():
    return await q("SELECT name, on_rest FROM testers ORDER BY name")


async def set_tester(name: str, on_rest: bool):
    await run("INSERT OR REPLACE INTO testers (name,on_rest) VALUES (?,?)", (name.strip(), 1 if on_rest else 0))


async def del_tester(name: str):
    await run("DELETE FROM testers WHERE name=?", (name.strip(),))


def norm_tag(tag: str) -> str:
    return (tag or "").strip().lstrip("#").casefold()


async def set_admin_hi(tag: str, greeting: str):
    await run("INSERT OR REPLACE INTO admin_hi (tag_key,tag,greeting) VALUES (?,?,?)",
              (norm_tag(tag), tag.strip().lstrip("#"), greeting))


async def get_admin_hi(tag: str):
    return await q1("SELECT tag, greeting FROM admin_hi WHERE tag_key=?", (norm_tag(tag),))


async def list_admin_hi():
    return await q("SELECT tag, greeting FROM admin_hi ORDER BY tag")


async def del_admin_hi(tag: str):
    await run("DELETE FROM admin_hi WHERE tag_key=?", (norm_tag(tag),))


async def set_admin_note(tag: str, note: str):
    await run("INSERT OR REPLACE INTO admin_notes (tag_key,tag,note) VALUES (?,?,?)",
              (norm_tag(tag), tag.strip().lstrip("#"), note))


async def get_admin_note(tag: str):
    return await q1("SELECT tag, note FROM admin_notes WHERE tag_key=?", (norm_tag(tag),))


async def list_admin_notes():
    return await q("SELECT tag, note FROM admin_notes ORDER BY tag")


async def del_admin_note(tag: str):
    await run("DELETE FROM admin_notes WHERE tag_key=?", (norm_tag(tag),))


async def get_user_note(user_id: int):
    row = await q1("SELECT note FROM user_notes WHERE user_id=?", (user_id,))
    return row["note"] if row else None


async def set_user_note(user_id: int, note: str):
    await run("INSERT OR REPLACE INTO user_notes (user_id,note,updated_at) VALUES (?,?,?)",
              (user_id, note, now_kyiv().strftime("%Y-%m-%d %H:%M:%S")))


async def del_user_note(user_id: int):
    await run("DELETE FROM user_notes WHERE user_id=?", (user_id,))

# ==================== UI ====================

WELCOME_TEXT = """Здравствуй, с тобой на связи бот «небо отчуждение»

Правила:
1. Не просить у админов юзы
2. Не оскорблять админов
3. Не кидать 18+
4. Не затрагивать политику
5. Не спамить
6. Тег писать не обязательно
7. Если вы неправильно написали имя админа, продублируйте снова с правильным именем

Также хочу напомнить, что у нас есть:
• ТГК — @sky_of_alienation
• Бот для анкет — @sky_of_alienation_ankety_bot
• Техническая поддержка — @tehpoddershka67_bot

Прошу выбрать, какая категория тебе нужна:"""

BTN_PICK_ADMIN = "Выбрать админа"
BTN_REVIEW = "Оставить отзыв"
BTN_TESTS = "Ресты"
BTN_SITE = "Наш сайт"
BTN_NOTES = "Заметки"

USER_MENU_BUTTONS = {BTN_PICK_ADMIN, BTN_REVIEW, BTN_TESTS, BTN_SITE, BTN_NOTES}


class PanelStates(StatesGroup):
    waiting_owner_password = State()
    waiting_admin_password = State()
    waiting_broadcast_text = State()
    waiting_broadcast_user = State()
    waiting_broadcast_date = State()
    waiting_unmute_id = State()
    waiting_delete_user = State()
    waiting_edit_stats = State()
    waiting_add_admin = State()
    waiting_admin_norm = State()
    waiting_admin_rest = State()
    waiting_tester = State()
    waiting_hi_tag = State()
    waiting_hi_text = State()
    waiting_note_tag = State()
    waiting_note_text = State()
    waiting_user_note = State()


def user_menu_kb():
    b = ReplyKeyboardBuilder()
    b.button(text=BTN_PICK_ADMIN)
    b.button(text=BTN_REVIEW)
    b.button(text=BTN_TESTS)
    b.button(text=BTN_SITE)
    b.button(text=BTN_NOTES)
    b.adjust(1, 2, 2)
    return b.as_markup(resize_keyboard=True)


def mode_kb():
    b = InlineKeyboardBuilder()
    b.button(text="Общение", callback_data="mode:obshchenie")
    b.button(text="Поддержка", callback_data="mode:podderzhka")
    b.button(text="Универсал", callback_data="mode:universal")
    b.adjust(1)
    return b.as_markup()


def cancel_kb():
    b = ReplyKeyboardBuilder()
    b.button(text="Отмена")
    return b.as_markup(resize_keyboard=True)


def owner_kb():
    b = InlineKeyboardBuilder()
    b.button(text="За сегодня", callback_data="own:today")
    b.button(text="Админы", callback_data="own:admins")
    b.button(text="Статистика", callback_data="admin:stats")
    b.button(text="Рассылка", callback_data="admin:broadcast_menu")
    b.button(text="Ветки", callback_data="admin:topics")
    b.button(text="Снять мут", callback_data="admin:unmute")
    b.button(text="Удалить пользователя", callback_data="admin:del_user")
    b.button(text="Править статистику", callback_data="admin:edit_stats")
    b.button(text="Список рестов", callback_data="admin:testers")
    b.button(text="Приветствия /hi", callback_data="admin:hi")
    b.button(text="Заметки админов", callback_data="admin:notes")
    b.button(text="Закрыть", callback_data="admin:close")
    b.adjust(1)
    return b.as_markup()


def broadcast_kb():
    b = InlineKeyboardBuilder()
    b.button(text="Отправить всем", callback_data="bc:all")
    b.button(text="Отправить активным", callback_data="bc:active")
    b.button(text="Отправить до даты (Киев)", callback_data="bc:before")
    b.button(text="Отправить одному (ID/username)", callback_data="bc:one")
    b.button(text="Назад", callback_data="admin:back")
    b.adjust(1)
    return b.as_markup()


def back_kb(data: str, text: str = "Назад"):
    b = InlineKeyboardBuilder()
    b.button(text=text, callback_data=data)
    return b.as_markup()


def parse_duration(text: str):
    """'5m' -> timedelta; '2h','1d','1w','30s'. None если не распознано."""
    text = (text or "").strip().lower()
    m = re.fullmatch(r"(\d+)\s*(s|sec|m|min|h|hr|d|day|w|week)?", text)
    if not m:
        return None
    n = int(m.group(1))
    unit = m.group(2) or "m"
    if unit in ("s", "sec"):
        return timedelta(seconds=n)
    if unit in ("m", "min"):
        return timedelta(minutes=n)
    if unit in ("h", "hr"):
        return timedelta(hours=n)
    if unit in ("d", "day"):
        return timedelta(days=n)
    if unit in ("w", "week"):
        return timedelta(weeks=n)
    return None


def extract_admin_tag(text: str):
    """Ищет #TAG в тексте."""
    if not text:
        return None
    m = re.search(r"#([\w]+)", text)
    return m.group(1).upper() if m else None


def format_testers(rows):
    if not rows:
        return "Ресты:\nПока никого нет."
    lines = ["Ресты:"]
    for r in rows:
        status = "в ресте" if r["on_rest"] else "не в ресте"
        lines.append(f"• {r['name']} — {status}")
    return "\n".join(lines)

# ==================== HANDLERS: USER ====================

router_user = Router()


# ==================== HELPERS ====================

async def create_topic(message: Message) -> int:
    name = (message.from_user.full_name or "User")[:128]
    topic = await bot.create_forum_topic(chat_id=GROUP_ID, name=name)
    return topic.message_thread_id


async def ensure_topic_for_user(message: Message, user) -> tuple:
    user_id = message.from_user.id
    if user and user.get("topic_id"):
        return int(user["topic_id"]), False
    topic_id = await create_topic(message)
    await create_user(user_id, topic_id, message.from_user.username,
                         message.from_user.full_name)
    return topic_id, True


async def copy_to_topic(message: Message, topic_id: int):
    try:
        mid = await message.copy_to(chat_id=GROUP_ID, message_thread_id=topic_id)
        await save_msg_map(message.from_user.id, message.message_id, mid.message_id, topic_id)
    except Exception:
        pass


async def apply_mute_5_days(user_id: int, reason: str, topic_id: int = None):
    until = (now_kyiv() + timedelta(days=5)).isoformat()
    await set_user_field(user_id, "muted_until", until)
    await reset_warns(user_id)
    try:
        await bot.send_message(
            user_id,
            f"Вам выдан мут на 5 дней.\nПричина: {reason}\n"
            f"Если хотите оспорить — напишите в техническую поддержку: {SUPPORT_BOT}")
    except Exception:
        pass
    if topic_id:
        try:
            await bot.send_message(GROUP_ID, f"Авто-мут 5 дней: {reason}",
                                   message_thread_id=topic_id)
        except Exception:
            pass


async def check_sticker_spam(user_id: int, sticker_id: str, topic_id: int) -> bool:
    row = await q1("SELECT sticker_id, count FROM sticker_spam WHERE user_id=?", (user_id,))
    count = row["count"] + 1 if row and row["sticker_id"] == sticker_id else 1
    await run("INSERT OR REPLACE INTO sticker_spam (user_id,sticker_id,count) VALUES (?,?,?)",
                 (user_id, sticker_id, count))
    if count >= 10:
        await run("DELETE FROM sticker_spam WHERE user_id=?", (user_id,))
        await apply_mute_5_days(user_id, "10 одинаковых стикеров подряд", topic_id)
        return True
    return False


async def check_text_spam(user_id: int, text: str, topic_id: int) -> bool:
    if not text or not text.strip():
        return False
    text_hash = text.strip()[:200]
    row = await q1("SELECT text_hash, count FROM text_spam WHERE user_id=?", (user_id,))
    count = row["count"] + 1 if row and row["text_hash"] == text_hash else 1
    await run("INSERT OR REPLACE INTO text_spam (user_id,text_hash,count) VALUES (?,?,?)",
                 (user_id, text_hash, count))
    if count >= 20:
        await run("DELETE FROM text_spam WHERE user_id=?", (user_id,))
        await apply_mute_5_days(user_id, "20 одинаковых сообщений подряд", topic_id)
        return True
    return False


# ==================== МЕНЮ ====================

async def handle_user_menu(message: Message, user) -> bool:
    text = (message.text or "").strip()
    if text not in USER_MENU_BUTTONS:
        return False

    if text == BTN_PICK_ADMIN:
        on_shift = await admins_on_shift()
        b = InlineKeyboardBuilder()
        if on_shift:
            head = "Сейчас на смене:\n"
            for a in on_shift:
                head += f"• {a['name']} #{a['tag']}\n"
                b.button(text=f"{a['name']} #{a['tag']}", callback_data=f"pick:{a['tag']}")
        else:
            admins = await admins_by_recent()
            if not admins:
                await message.answer("Админов пока нет. Загляни позже.", reply_markup=user_menu_kb())
                return True
            head = ("Сейчас никого нет на смене.\nКого запросить? Ему придёт уведомление.\n\n"
                    "Были недавно:\n")
            for a in admins:
                seen = a["last_seen_at"] or "давно не был"
                rest = f" | 🏖 отпуск до {a['rest_until']}" if a.get("rest_until") else ""
                head += f"• {a['name']} #{a['tag']} — {seen}{rest}\n"
                b.button(text=f"Запросить {a['name']} #{a['tag']}", callback_data=f"pick:{a['tag']}")
        b.adjust(1)
        await message.answer(head, reply_markup=b.as_markup())
        return True

    if text == BTN_REVIEW:
        await message.answer(f"Оставьте отзыв тут: {REVIEWS_BOT}", reply_markup=user_menu_kb())
        return True

    if text == BTN_TESTS:
        await message.answer(format_testers(await list_testers()), reply_markup=user_menu_kb())
        return True

    if text == BTN_SITE:
        await message.answer("Сайт находится в разработке", reply_markup=user_menu_kb())
        return True

    if text == BTN_NOTES:
        note = await get_user_note(message.from_user.id)
        b = InlineKeyboardBuilder()
        b.button(text="Написать / изменить", callback_data="unote:edit")
        b.button(text="Удалить заметку", callback_data="unote:del")
        b.adjust(1)
        body = f"Твои заметки:\n\n{note}" if note else "У тебя пока нет заметок.\nНажми «Написать / изменить»."
        await message.answer(body, reply_markup=b.as_markup())
        await message.answer("Меню", reply_markup=user_menu_kb())
        return True

    return False


# ==================== ВХОДЯЩИЕ ЛИЧНЫЕ СООБЩЕНИЯ ====================

@router_user.message(CommandStart(), F.chat.type == "private", StateFilter(None))
@router_user.message(F.chat.type == "private", F.text, ~F.text.startswith("/"), StateFilter(None))
@router_user.message(F.chat.type == "private",
                F.content_type.in_({ContentType.PHOTO, ContentType.VIDEO, ContentType.DOCUMENT,
                                    ContentType.VOICE, ContentType.AUDIO, ContentType.STICKER,
                                    ContentType.ANIMATION, ContentType.VIDEO_NOTE}),
                StateFilter(None))
async def private_msg(message: Message, state: FSMContext):
    user_id = message.from_user.id
    user = await get_user(user_id)

    if user and user.get("banned"):
        await message.answer(f"Вы заблокированы в этом боте.\nОбратитесь в поддержку: {SUPPORT_BOT}",
                             reply_markup=user_menu_kb())
        return

    if await is_muted(user_id):
        await message.answer("Вы сейчас в муте.\n"
                             f"Если хотите оспорить — напишите в техническую поддержку: {SUPPORT_BOT}",
                             reply_markup=user_menu_kb())
        return

    await mark_active(user_id)

    if message.text and await handle_user_menu(message, user):
        return

    topic_id, is_new = await ensure_topic_for_user(message, user)
    user = await get_user(user_id)

    if is_new:
        await message.answer(WELCOME_TEXT, reply_markup=mode_kb())
        await copy_to_topic(message, topic_id)
        await inc_msg(user_id, from_user=True)
        return

    if user and user.get("mode") in (None, "none"):
        await message.answer(WELCOME_TEXT, reply_markup=mode_kb())
        await copy_to_topic(message, topic_id)
        return

    if message.sticker:
        if await check_sticker_spam(user_id, message.sticker.file_unique_id, topic_id):
            return
    elif message.text and not message.text.startswith("/"):
        if await check_text_spam(user_id, message.text, topic_id):
            return

    await copy_to_topic(message, topic_id)
    await inc_msg(user_id, from_user=True)


# ==================== ВЫБОР АДМИНА ====================

@router_user.callback_query(F.data.startswith("pick:"))
async def pick_admin(callback: CallbackQuery):
    tag = callback.data.split(":", 1)[1].upper()
    uid = callback.from_user.id

    await run("UPDATE users SET pending_admin=?, pending_since=?, admin_tag=? WHERE user_id=?",
                 (tag, now_kyiv().isoformat(), tag, uid))

    admin = await get_admin(tag)
    notified = False
    if admin and admin["notify"]:
        rows = await q("SELECT user_id FROM users WHERE role='admin' AND bound_tag=? AND blocked_bot=0",
                          (tag,))
        for r in rows:
            try:
                await bot.send_message(
                    r["user_id"],
                    f"🔔 Тебя запросил пользователь {callback.from_user.full_name} (ID {uid}).\n"
                    f"Зайди в его ветку в группе.")
                notified = True
            except Exception:
                pass

    extra = "Ему отправлено уведомление." if notified else ""
    await callback.message.edit_text(
        f"✅ Ты выбрал админа #{tag}. {extra}\nМожешь писать — сообщения попадут ему.")
    await callback.answer()


# ==================== РЕЖИМ ====================

@router_user.callback_query(F.data.startswith("mode:"))
async def mode_choice(callback: CallbackQuery):
    mode = callback.data.split(":")[1]
    user = await get_user(callback.from_user.id)
    if not user:
        await callback.answer("Сначала напиши боту", show_alert=True)
        return
    if user.get("banned"):
        await callback.answer("Заблокирован", show_alert=True)
        return

    await set_user_field(callback.from_user.id, "mode", mode)
    await callback.message.edit_reply_markup(reply_markup=None)

    names = {"obshchenie": "Общение", "podderzhka": "Поддержка", "universal": "Универсал"}
    name = names[mode]
    await callback.message.answer(f"Вы выбрали: {name}\nАдминистратор скоро ответит.",
                                  reply_markup=user_menu_kb())
    try:
        await bot.send_message(GROUP_ID, f"Пользователь выбрал: <b>{name}</b>",
                               message_thread_id=user["topic_id"], parse_mode=ParseMode.HTML)
        await bot.send_message(GROUP_ID, f"🔔 Новый пользователь — <b>{name}</b>",
                               parse_mode=ParseMode.HTML, disable_notification=False)
    except Exception:
        pass
    await callback.answer()


# ==================== ЗАМЕТКИ ПОЛЬЗОВАТЕЛЯ ====================

@router_user.callback_query(F.data == "unote:edit")
async def user_note_edit(callback: CallbackQuery, state: FSMContext):
    await state.set_state(PanelStates.waiting_user_note)
    await callback.message.answer("Напиши заметку себе. Она видна только тебе.\nИли Отмена",
                                  reply_markup=user_menu_kb())
    await callback.answer()


@router_user.callback_query(F.data == "unote:del")
async def user_note_del(callback: CallbackQuery):
    await del_user_note(callback.from_user.id)
    await callback.message.answer("Заметка удалена.", reply_markup=user_menu_kb())
    await callback.answer()


@router_user.message(PanelStates.waiting_user_note, F.text)
async def user_note_save(message: Message, state: FSMContext):
    raw = (message.text or "").strip()
    if raw in ("Отмена",) or raw in USER_MENU_BUTTONS:
        await state.clear()
        if raw in USER_MENU_BUTTONS:
            await handle_user_menu(message, await get_user(message.from_user.id))
            return
        await message.answer("Отменено", reply_markup=user_menu_kb())
        return
    await set_user_note(message.from_user.id, message.text)
    await state.clear()
    await message.answer("Заметка сохранена.", reply_markup=user_menu_kb())

# ==================== HANDLERS: GROUP ====================

router_group = Router()


async def copy_to_user(message: Message, user_id: int):
    try:
        mid = await message.copy_to(chat_id=user_id)
        await save_msg_map(user_id, mid.message_id, message.message_id,
                              message.message_thread_id)
        await mark_active(user_id)
    except TelegramForbiddenError:
        await set_user_field(user_id, "blocked_bot", 1)
    except Exception:
        pass


async def apply_edit(chat_id: int, message_id: int, src: Message):
    try:
        if src.text is not None:
            await bot.edit_message_text(text=src.text, chat_id=chat_id, message_id=message_id,
                                        entities=src.entities)
        elif src.caption is not None:
            await bot.edit_message_caption(chat_id=chat_id, message_id=message_id,
                                           caption=src.caption, caption_entities=src.caption_entities)
    except Exception:
        pass


@router_group.message(F.chat.id == GROUP_ID, F.message_thread_id)
async def group_msg(message: Message):
    # Только люди. Боты (Iris и др.) игнорируем
    if message.from_user and message.from_user.is_bot:
        return

    user = await get_user_by_topic(message.message_thread_id)
    if not user:
        return

    user_id = user["user_id"]
    text = (message.text or "").strip()
    low = text.lower()

    # Фиксируем визит админа и снимаем «запрошен», когда он ответил
    sender = await get_user(message.from_user.id)
    if sender and sender.get("role") == "admin" and sender.get("bound_tag"):
        await touch_admin_seen(sender["bound_tag"])
        if user.get("pending_admin") == sender["bound_tag"]:
            await run("UPDATE users SET pending_admin=NULL, pending_since=NULL WHERE user_id=?",
                         (user_id,))

    # #TAG в сообщении — привязка ветки к админу
    tag = extract_admin_tag(text)
    if tag:
        await set_user_field(user_id, "admin_tag", tag)

    if low in ("/ban", "ban"):
        await set_user_field(user_id, "banned", 1)
        try:
            await bot.send_message(user_id, f"Вы заблокированы в этом боте.\nОбратитесь в поддержку: {SUPPORT_BOT}")
        except TelegramForbiddenError:
            await set_user_field(user_id, "blocked_bot", 1)
        except Exception:
            pass
        await message.reply(f"Пользователь {user_id} заблокирован.")
        return

    if low in ("/unban", "unban"):
        await set_user_field(user_id, "banned", 0)
        try:
            await bot.send_message(user_id, "Вы разблокированы. Можете снова писать.")
        except Exception:
            pass
        await message.reply(f"Пользователь {user_id} разблокирован.")
        return

    if low.startswith("/mute") or low.startswith("mute"):
        parts = text.split(maxsplit=1)
        if len(parts) < 2:
            await message.reply("Использование: /mute 5m  (или 2h, 1d, 1w)")
            return
        td = parse_duration(parts[1])
        if not td:
            await message.reply("Не понял время. Пример: /mute 5m")
            return
        until = (now_kyiv() + td).isoformat()
        await set_user_field(user_id, "muted_until", until)
        mins = max(1, int(td.total_seconds() // 60))
        try:
            await bot.send_message(user_id, f"Вам выдан мут на {mins} мин.\n"
                                            f"Оспорить мут — {SUPPORT_BOT}")
        except Exception:
            pass
        await message.reply(f"Мут выдан на {mins} мин.")
        return

    if low in ("/unmute", "unmute"):
        await set_user_field(user_id, "muted_until", None)
        await reset_warns(user_id)
        try:
            await bot.send_message(user_id, "Мут снят. Можете писать.")
        except Exception:
            pass
        await message.reply("Мут снят.")
        return

    if low in ("/warn", "warn"):
        warns = await add_warn(user_id)
        try:
            await bot.send_message(user_id, f"Вам выдано предупреждение ({warns}/10).\n"
                                            f"При 10 предупреждениях — мут на 5 дней.\nОспорить: {SUPPORT_BOT}")
        except Exception:
            pass
        if warns >= 10:
            until = (now_kyiv() + timedelta(days=5)).isoformat()
            await set_user_field(user_id, "muted_until", until)
            await reset_warns(user_id)
            try:
                await bot.send_message(user_id, f"10 предупреждений. Мут на 5 дней.\nОспорить: {SUPPORT_BOT}")
            except Exception:
                pass
            await message.reply("10 варнов — мут на 5 дней.")
        else:
            await message.reply(f"Варн выдан. Всего: {warns}/10")
        return

    if low.startswith("/hi ") or low.startswith("hi "):
        t = text.split(maxsplit=1)[1].strip()
        row = await get_admin_hi(t)
        if not row or not row.get("greeting"):
            await message.reply("Приветствие для этого тега не задано. Задай в /panel.")
            return
        try:
            await bot.send_message(user_id, row["greeting"])
            await message.reply(f"Приветствие #{row.get('tag') or t} отправлено пользователю.")
        except TelegramForbiddenError:
            await set_user_field(user_id, "blocked_bot", 1)
            await message.reply("Пользователь заблокировал бота.")
        except Exception as e:
            await message.reply(f"Не отправилось: {e}")
        return

    if low.startswith("/tag "):
        t = text.split(maxsplit=1)[1].strip().lstrip("#").upper()
        await set_user_field(user_id, "admin_tag", t)
        await message.reply(f"Тема привязана к админу #{t}")
        return

    if user.get("banned"):
        await message.reply("Этот пользователь заблокирован.")
        return

    await copy_to_user(message, user_id)
    await inc_msg(user_id, from_user=False)


# ==================== ПРАВКИ ====================

@router_group.edited_message(F.chat.type == "private")
async def edited_private(message: Message):
    user = await get_user(message.from_user.id)
    if not user or user.get("banned"):
        return
    if await is_muted(message.from_user.id):
        return
    mapped = await get_map_by_user_msg(message.from_user.id, message.message_id)
    if not mapped:
        return
    await apply_edit(GROUP_ID, mapped["group_msg_id"], message)


@router_group.edited_message(F.chat.id == GROUP_ID)
async def edited_group(message: Message):
    if message.from_user and message.from_user.is_bot:
        return
    mapped = await get_map_by_group_msg(message.message_id)
    if not mapped:
        return
    await apply_edit(mapped["user_id"], mapped["user_msg_id"], message)

# ==================== HANDLERS: PANELS ====================

router_panels = Router()


async def notify_owners(text: str):
    """Отправить сообщение всем привязанным владельцам."""
    rows = await q("SELECT user_id FROM users WHERE role='owner' AND banned=0 AND blocked_bot=0")
    for r in rows:
        try:
            await bot.send_message(r["user_id"], text)
        except Exception:
            pass


async def _bound_admin_tag(user_id: int):
    """Тег админа, привязанного к аккаунту. None если не админ."""
    u = await get_user(user_id)
    if not u or u.get("role") != "admin" or not u.get("bound_tag"):
        return None
    if not await get_admin(u["bound_tag"]):
        # админа удалили из базы — снимаем привязку
        await run("UPDATE users SET role='user', bound_tag=NULL WHERE user_id=?", (user_id,))
        return None
    return u["bound_tag"]


async def admin_panel_kb(tag: str):
    shift = await get_shift(tag)
    b = InlineKeyboardBuilder()
    if shift and shift["started_at"]:
        b.button(text="⏸ Пауза", callback_data="a:pause")
        b.button(text="🏁 Завершить работу", callback_data="a:finish")
    elif shift:
        b.button(text="▶️ Продолжить", callback_data="a:resume")
        b.button(text="🏁 Завершить работу", callback_data="a:finish")
    else:
        b.button(text="🟢 Начать смену", callback_data="a:start")
    b.button(text="📊 Моя смена", callback_data="a:my")
    b.button(text="Закрыть", callback_data="a:close")
    b.adjust(1)
    return b.as_markup()


# ==================== /apanel — АДМИН ====================

@router_panels.message(Command("apanel"), F.chat.type == "private")
async def apanel_cmd(message: Message, state: FSMContext):
    user = await get_user(message.from_user.id)
    if user and user.get("role") == "admin" and await _bound_admin_tag(user["user_id"]):
        tag = user["bound_tag"]
        await touch_admin_seen(tag)
        await message.answer("Админ-панель", reply_markup=await admin_panel_kb(tag))
        return
    await state.set_state(PanelStates.waiting_admin_password)
    await message.answer("Введите код админа:")


@router_panels.message(PanelStates.waiting_admin_password, F.text)
async def apanel_pass(message: Message, state: FSMContext):
    if message.text.strip() != ADMIN_PASSWORD:
        await message.answer("Неверный код.")
        await state.clear()
        return
    admins = await list_admins()
    if not admins:
        await state.clear()
        await message.answer("Админов в базе нет. Владелец должен добавить тебя в /panel.")
        return
    b = InlineKeyboardBuilder()
    for a in admins:
        b.button(text=f"{a['name']} (#{a['tag']})", callback_data=f"abind:{a['tag']}")
    b.adjust(1)
    await message.answer("Код верный. Выбери себя (привязка один раз):",
                         reply_markup=b.as_markup())


@router_panels.callback_query(F.data.startswith("abind:"))
async def apanel_bind(callback: CallbackQuery, state: FSMContext):
    tag = callback.data.split(":", 1)[1]
    await run("UPDATE users SET role='admin', bound_tag=? WHERE user_id=?",
                 (tag, callback.from_user.id))
    await touch_admin_seen(tag)
    await state.clear()
    await callback.message.edit_text(f"✅ Аккаунт привязан к #{tag}. Код больше вводить не нужно.")
    await callback.message.answer("Админ-панель", reply_markup=await admin_panel_kb(tag))
    await callback.answer()


# ---------- действия админа ----------

@router_panels.callback_query(F.data == "a:start")
async def a_start(callback: CallbackQuery):
    tag = await _bound_admin_tag(callback.from_user.id)
    if not tag:
        await callback.answer("Не привязан", show_alert=True)
        return
    started = await shift_start(tag)
    await touch_admin_seen(tag)
    text = "🟢 Смена началась. Отметка поставлена." if started else "Ты уже на смене."
    await callback.message.edit_text(text, reply_markup=await admin_panel_kb(tag))
    await callback.answer()


@router_panels.callback_query(F.data == "a:pause")
async def a_pause(callback: CallbackQuery):
    tag = await _bound_admin_tag(callback.from_user.id)
    if not tag:
        await callback.answer("Не привязан", show_alert=True)
        return
    ok = await shift_set_paused(tag, paused=True)
    worked = await worked_today(tag)
    text = f"⏸ Пауза. Сегодня наработано: {fmt_dur(worked)}" if ok else "Нет открытой смены."
    await callback.message.edit_text(text, reply_markup=await admin_panel_kb(tag))
    await callback.answer()


@router_panels.callback_query(F.data == "a:resume")
async def a_resume(callback: CallbackQuery):
    tag = await _bound_admin_tag(callback.from_user.id)
    if not tag:
        await callback.answer("Не привязан", show_alert=True)
        return
    ok = await shift_set_paused(tag, paused=False)
    text = "▶️ Продолжаем смену." if ok else "Нет смены на паузе."
    await callback.message.edit_text(text, reply_markup=await admin_panel_kb(tag))
    await callback.answer()


@router_panels.callback_query(F.data == "a:my")
async def a_my(callback: CallbackQuery):
    tag = await _bound_admin_tag(callback.from_user.id)
    if not tag:
        await callback.answer("Не привязан", show_alert=True)
        return
    admin = await get_admin(tag)
    worked = await worked_today(tag)
    norm_s = (admin["norm_minutes"] if admin else 240) * 60
    left = max(0, norm_s - worked)
    shift = await get_shift(tag)
    if shift and shift["started_at"]:
        status = "🟢 на смене"
    elif shift:
        status = "⏸ пауза"
    else:
        status = "⚪ смена не открыта"
    text = (f"📊 Моя смена (#{tag})\n\n"
            f"Статус: {status}\n"
            f"Сегодня: {fmt_dur(worked)}\n"
            f"Норма: {fmt_dur(norm_s)}\n"
            f"Осталось до нормы: {fmt_dur(left)}")
    await callback.message.edit_text(text, reply_markup=await admin_panel_kb(tag))
    await callback.answer()


@router_panels.callback_query(F.data == "a:finish")
async def a_finish(callback: CallbackQuery):
    tag = await _bound_admin_tag(callback.from_user.id)
    if not tag:
        await callback.answer("Не привязан", show_alert=True)
        return
    res = await shift_finish(tag)
    if not res:
        await callback.answer("Нет открытой смены.", show_alert=True)
        return
    admin = await get_admin(tag)
    total = fmt_dur(res["total"])
    text = f"🏁 Смена завершена.\nСегодня наработано: {total}"
    if admin:
        norm_s = admin["norm_minutes"] * 60
        if res["total"] < norm_s:
            text += f"\n⚠️ Меньше нормы ({fmt_dur(norm_s)})"
            await notify_owners(f"⚠️ Админ #{tag} ({admin['name']}) недоработал: "
                                f"{total} из {fmt_dur(norm_s)} за {res['day']}")
        else:
            text += f"\n✅ Норма выполнена ({fmt_dur(norm_s)})"
    text += "\n\nЗапись смены удалена, итог передан в панель владельца."
    await callback.message.edit_text(text, reply_markup=await admin_panel_kb(tag))
    await callback.answer()


@router_panels.callback_query(F.data == "a:close")
async def a_close(callback: CallbackQuery):
    await callback.message.edit_text("Закрыто.")
    await callback.answer()


# ==================== /panel — ВЛАДЕЛЕЦ ====================

@router_panels.message(Command("panel"), F.chat.type == "private")
async def panel_cmd(message: Message, state: FSMContext):
    user = await get_user(message.from_user.id)
    if user and user.get("role") == "owner":
        await message.answer("Панель владельца", reply_markup=owner_kb())
        return
    await state.set_state(PanelStates.waiting_owner_password)
    await message.answer("Введите пароль владельца:")


@router_panels.message(PanelStates.waiting_owner_password, F.text)
async def panel_pass(message: Message, state: FSMContext):
    if message.text.strip() != OWNER_PASSWORD:
        await message.answer("Неверный пароль.")
        await state.clear()
        return
    await run("UPDATE users SET role='owner' WHERE user_id=?", (message.from_user.id,))
    await state.clear()
    await message.answer("✅ Панель привязана к аккаунту. Пароль больше вводить не нужно.",
                         reply_markup=owner_kb())


# ---------- управление админами ----------

@router_panels.callback_query(F.data == "own:today")
async def own_today(callback: CallbackQuery):
    admins = await list_admins()
    if not admins:
        await callback.answer("Админов нет", show_alert=True)
        return
    lines = [f"<b>Выработка за сегодня ({today_str()})</b>\n"]
    for a in admins:
        worked = await worked_today(a["tag"])
        shift = await get_shift(a["tag"])
        if shift and shift["started_at"]:
            st = "🟢"
        elif shift:
            st = "⏸"
        else:
            st = "⚪"
        rest = f" | 🏖 до {a['rest_until']}" if a.get("rest_until") else ""
        lines.append(f"{st} {a['name']} #{a['tag']}: {fmt_dur(worked)} "
                     f"/ норма {fmt_dur(a['norm_minutes'] * 60)}{rest}")
    await callback.message.edit_text("\n".join(lines), parse_mode=ParseMode.HTML,
                                     reply_markup=back_kb("admin:back"))
    await callback.answer()


@router_panels.callback_query(F.data == "own:admins")
async def own_admins(callback: CallbackQuery):
    admins = await list_admins()
    b = InlineKeyboardBuilder()
    for a in admins:
        b.button(text=f"{a['name']} (#{a['tag']})", callback_data=f"own:adm:{a['tag']}")
    b.button(text="➕ Добавить админа", callback_data="own:add_admin")
    b.button(text="Назад", callback_data="admin:back")
    b.adjust(1)
    text = "Админы:" if admins else "Админов нет. Добавьте."
    await callback.message.edit_text(text, reply_markup=b.as_markup())
    await callback.answer()


@router_panels.callback_query(F.data.startswith("own:adm:"))
async def own_adm_detail(callback: CallbackQuery):
    tag = callback.data.split(":", 2)[2]
    a = await get_admin(tag)
    if not a:
        await callback.answer("Админ не найден", show_alert=True)
        return
    worked = await worked_today(tag)
    notify = "вкл" if a["notify"] else "выкл"
    rest = a["rest_until"] or "нет"
    seen = a["last_seen_at"] or "—"
    text = (f"<b>{a['name']} (#{tag})</b>\n\n"
            f"Норма: {fmt_dur(a['norm_minutes'] * 60)}\n"
            f"Сегодня: {fmt_dur(worked)}\n"
            f"Уведомления: {notify}\n"
            f"Отпуск: {rest}\n"
            f"Последний визит: {seen}")
    b = InlineKeyboardBuilder()
    b.button(text="✏️ Норма (минуты)", callback_data=f"own:norm:{tag}")
    b.button(text=f"{'🔕 Выкл' if a['notify'] else '🔔 Вкл'} уведомления",
             callback_data=f"own:ntf:{tag}")
    b.button(text="🏖 Отпуск до даты", callback_data=f"own:rest:{tag}")
    if a.get("rest_until"):
        b.button(text="❌ Снять отпуск", callback_data=f"own:restclr:{tag}")
    b.button(text="🗑 Удалить админа", callback_data=f"own:del:{tag}")
    b.button(text="Назад", callback_data="own:admins")
    b.adjust(1)
    await callback.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=b.as_markup())
    await callback.answer()


@router_panels.callback_query(F.data == "own:add_admin")
async def own_add_admin(callback: CallbackQuery, state: FSMContext):
    await state.set_state(PanelStates.waiting_add_admin)
    await callback.message.answer(
        "Формат: #ТЕГ [норма_минут]  (или Имя #ТЕГ [норма_минут])\nПример: #рихтер 240\n"
        "Норму можно не писать (по умолчанию 240 мин = 4 часа).\nИли Отмена",
        reply_markup=cancel_kb())
    await callback.answer()


@router_panels.message(PanelStates.waiting_add_admin, F.text)
async def own_add_admin_do(message: Message, state: FSMContext):
    raw = message.text.strip()
    if raw == "Отмена":
        await state.clear()
        await message.answer("Отменено", reply_markup=owner_kb())
        return
    parts = raw.split()
    if parts and parts[-1].lower() in ("мин", "минут", "минуты", "min"):
        parts.pop()
    norm = 240
    if len(parts) >= 2 and parts[-1].isdigit() and (len(parts) >= 3 or parts[0].startswith("#")):
        norm = int(parts.pop())
    hash_idx = next((i for i, p in enumerate(parts) if p.startswith("#")), None)
    if hash_idx is not None:
        tag = parts[hash_idx].lstrip("#").upper()
        name = " ".join(parts[:hash_idx]).strip() or tag
    elif len(parts) >= 2:
        tag = parts[-1].upper()
        name = " ".join(parts[:-1]).strip()
    else:
        tag, name = "", ""
    if not name or not re.fullmatch(r"\w+", tag):
        await message.answer("Формат: #ТЕГ [норма_минут]  или  Имя #ТЕГ [норма_минут]\n"
                             "Пример: #рихтер 240")
        return
    await add_admin(name, tag, norm)
    await state.clear()
    await message.answer(f"Добавлен: {name} (#{tag}), норма {norm} мин/сутки.",
                         reply_markup=owner_kb())


@router_panels.callback_query(F.data.startswith("own:norm:"))
async def own_norm_start(callback: CallbackQuery, state: FSMContext):
    tag = callback.data.split(":")[2]
    await state.set_state(PanelStates.waiting_admin_norm)
    await state.update_data(edit_tag=tag)
    await callback.message.answer(f"Новая норма для #{tag} в минутах (например: 360).\nИли Отмена",
                                  reply_markup=cancel_kb())
    await callback.answer()


@router_panels.message(PanelStates.waiting_admin_norm, F.text)
async def own_norm_do(message: Message, state: FSMContext):
    raw = message.text.strip()
    if raw == "Отмена":
        await state.clear()
        await message.answer("Отменено", reply_markup=owner_kb())
        return
    if not raw.isdigit() or int(raw) <= 0:
        await message.answer("Нужно число минут больше 0.")
        return
    data = await state.get_data()
    tag = data.get("edit_tag")
    await set_admin_norm(tag, int(raw))
    await state.clear()
    await message.answer(f"#{tag}: норма {raw} мин/сутки.", reply_markup=owner_kb())


@router_panels.callback_query(F.data.startswith("own:ntf:"))
async def own_notify_toggle(callback: CallbackQuery):
    tag = callback.data.split(":")[2]
    a = await get_admin(tag)
    if not a:
        await callback.answer("Админ не найден", show_alert=True)
        return
    await set_admin_notify(tag, not a["notify"])
    await callback.answer("Готово")
    await own_adm_detail(callback)


@router_panels.callback_query(F.data.startswith("own:rest:"))
async def own_rest_start(callback: CallbackQuery, state: FSMContext):
    tag = callback.data.split(":")[2]
    await state.set_state(PanelStates.waiting_admin_rest)
    await state.update_data(edit_tag=tag)
    await callback.message.answer(
        f"Отпуск для #{tag}.\nВведи дату окончания: ГГГГ-ММ-ДД\nНапример: 2026-12-15\nИли Отмена",
        reply_markup=cancel_kb())
    await callback.answer()


@router_panels.message(PanelStates.waiting_admin_rest, F.text)
async def own_rest_do(message: Message, state: FSMContext):
    raw = message.text.strip()
    if raw == "Отмена":
        await state.clear()
        await message.answer("Отменено", reply_markup=owner_kb())
        return
    try:
        d = datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError:
        await message.answer("Формат: ГГГГ-ММ-ДД (например 2026-12-15)")
        return
    if d < now_kyiv().date():
        await message.answer("Дата в прошлом. Введи будущую дату.")
        return
    data = await state.get_data()
    tag = data.get("edit_tag")
    await set_admin_rest(tag, raw)
    await state.clear()
    await message.answer(f"#{tag}: отпуск до {raw}.", reply_markup=owner_kb())


@router_panels.callback_query(F.data.startswith("own:restclr:"))
async def own_rest_clear(callback: CallbackQuery):
    tag = callback.data.split(":")[2]
    await set_admin_rest(tag, None)
    await callback.answer("Отпуск снят")
    await own_adm_detail(callback)


@router_panels.callback_query(F.data.startswith("own:del:"))
async def own_adm_del(callback: CallbackQuery):
    tag = callback.data.split(":")[2]
    await del_admin(tag)
    await run("UPDATE users SET role='user', bound_tag=NULL WHERE bound_tag=?", (tag,))
    await callback.answer(f"#{tag} удалён")
    await own_admins(callback)


# ==================== СТАТИСТИКА ====================

@router_panels.callback_query(F.data == "admin:stats")
async def admin_stats(callback: CallbackQuery):
    s = await get_stats()
    text = (f"<b>Статистика</b>\n\n"
            f"Всего пользователей: <b>{s['total']}</b>\n"
            f"Забанено нами: <b>{s['banned']}</b>\n"
            f"Заблокировали бота: <b>{s['blocked']}</b>\n"
            f"Активных: <b>{s['active']}</b>\n"
            f"Всего сообщений: <b>{s['messages']}</b>")
    await callback.message.edit_text(text, parse_mode=ParseMode.HTML,
                                     reply_markup=back_kb("admin:back"))
    await callback.answer()


@router_panels.callback_query(F.data == "admin:back")
async def admin_back(callback: CallbackQuery):
    await callback.message.edit_text("Панель владельца", reply_markup=owner_kb())
    await callback.answer()


@router_panels.callback_query(F.data == "admin:close")
async def admin_close(callback: CallbackQuery):
    await callback.message.edit_text("Закрыто.")
    await callback.answer()


# ==================== РАССЫЛКА ====================

@router_panels.callback_query(F.data == "admin:broadcast_menu")
async def admin_bc_menu(callback: CallbackQuery):
    await callback.message.edit_text("Рассылка:", reply_markup=broadcast_kb())
    await callback.answer()


@router_panels.callback_query(F.data.in_({"bc:all", "bc:active", "bc:before", "bc:one"}))
async def bc_choose(callback: CallbackQuery, state: FSMContext):
    kind = callback.data.split(":")[1]
    await state.update_data(bc_kind=kind)
    if kind == "before":
        await state.set_state(PanelStates.waiting_broadcast_date)
        await callback.message.answer("Введите дату по Киеву\nФормат: 2026-08-25 14:00\nИли Отмена",
                                      reply_markup=cancel_kb())
    elif kind == "one":
        await state.set_state(PanelStates.waiting_broadcast_user)
        await callback.message.answer("Введите ID или username\nИли Отмена", reply_markup=cancel_kb())
    else:
        await state.set_state(PanelStates.waiting_broadcast_text)
        await callback.message.answer("Отправьте сообщение для рассылки\nИли Отмена",
                                      reply_markup=cancel_kb())
    await callback.answer()


@router_panels.message(PanelStates.waiting_broadcast_date, F.text)
async def bc_date(message: Message, state: FSMContext):
    raw = message.text.strip()
    if raw == "Отмена":
        await state.clear()
        await message.answer("Отменено", reply_markup=owner_kb())
        return
    try:
        datetime.strptime(raw, "%Y-%m-%d %H:%M")
    except ValueError:
        await message.answer("Формат: 2026-08-25 14:00")
        return
    await state.update_data(bc_before=raw)
    await state.set_state(PanelStates.waiting_broadcast_text)
    await message.answer("Теперь сообщение для рассылки\nИли Отмена", reply_markup=cancel_kb())


@router_panels.message(PanelStates.waiting_broadcast_user, F.text)
async def bc_user(message: Message, state: FSMContext):
    raw = message.text.strip()
    if raw == "Отмена":
        await state.clear()
        await message.answer("Отменено", reply_markup=owner_kb())
        return
    await state.update_data(bc_user=raw)
    await state.set_state(PanelStates.waiting_broadcast_text)
    await message.answer("Теперь сообщение для рассылки\nИли Отмена", reply_markup=cancel_kb())


@router_panels.message(PanelStates.waiting_broadcast_text, F.text == "Отмена")
async def bc_cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Отменено", reply_markup=owner_kb())


async def do_broadcast(message: Message, user_ids: list):
    if not user_ids:
        await message.answer("Нет пользователей для рассылки.", reply_markup=owner_kb())
        return
    ok = fail = 0
    status = await message.answer(f"Рассылка: 0/{len(user_ids)}")
    for i, uid in enumerate(user_ids, 1):
        try:
            await message.copy_to(uid)
            ok += 1
            await mark_active(uid)
        except TelegramForbiddenError:
            await set_user_field(uid, "blocked_bot", 1)
            fail += 1
        except Exception:
            fail += 1
        if i % 15 == 0:
            try:
                await status.edit_text(f"Рассылка: {i}/{len(user_ids)}")
            except Exception:
                pass
            await asyncio.sleep(0.05)
    await status.edit_text(f"💥 Рассылка завершена.\nУспешно: {ok}\nОшибок: {fail}")
    await message.answer("Панель владельца", reply_markup=owner_kb())


@router_panels.message(PanelStates.waiting_broadcast_text)
async def bc_send(message: Message, state: FSMContext):
    data = await state.get_data()
    await state.clear()
    kind = data.get("bc_kind", "all")
    if kind == "before":
        users = await get_user_ids("before", before_dt=data.get("bc_before"))
    elif kind == "one":
        users = await get_user_ids("one", user_ref=data.get("bc_user"))
    elif kind == "active":
        users = await get_user_ids("active")
    else:
        users = await get_user_ids("all")
    await do_broadcast(message, users)


# ==================== МУТ / УДАЛЕНИЕ / СТАТИСТИКА ====================

@router_panels.callback_query(F.data == "admin:unmute")
async def admin_unmute_start(callback: CallbackQuery, state: FSMContext):
    await state.set_state(PanelStates.waiting_unmute_id)
    await callback.message.answer("Введите ID пользователя для снятия мута\n(или Отмена)",
                                  reply_markup=cancel_kb())
    await callback.answer()


@router_panels.message(PanelStates.waiting_unmute_id, F.text)
async def admin_unmute_do(message: Message, state: FSMContext):
    raw = message.text.strip()
    if raw == "Отмена":
        await state.clear()
        await message.answer("Отменено", reply_markup=owner_kb())
        return
    if not raw.isdigit():
        await message.answer("Нужен числовой ID.")
        return
    uid = int(raw)
    await set_user_field(uid, "muted_until", None)
    await reset_warns(uid)
    try:
        await bot.send_message(uid, "Мут снят. Можете писать.")
    except Exception:
        pass
    await message.answer(f"Мут снят у {uid}", reply_markup=owner_kb())
    await state.clear()


@router_panels.callback_query(F.data == "admin:del_user")
async def admin_del_user_start(callback: CallbackQuery, state: FSMContext):
    await state.set_state(PanelStates.waiting_delete_user)
    await callback.message.answer("Введите ID пользователя для удаления из базы\n(или Отмена)",
                                  reply_markup=cancel_kb())
    await callback.answer()


@router_panels.message(PanelStates.waiting_delete_user, F.text)
async def admin_del_user_do(message: Message, state: FSMContext):
    raw = message.text.strip()
    if raw == "Отмена":
        await state.clear()
        await message.answer("Отменено", reply_markup=owner_kb())
        return
    if not raw.isdigit():
        await message.answer("Нужен числовой ID.")
        return
    uid = int(raw)
    await delete_user(uid)
    await message.answer(f"Пользователь {uid} удалён из базы.", reply_markup=owner_kb())
    await state.clear()


@router_panels.callback_query(F.data == "admin:edit_stats")
async def admin_edit_stats_start(callback: CallbackQuery, state: FSMContext):
    await state.set_state(PanelStates.waiting_edit_stats)
    await callback.message.answer(
        "Формат: ключ=число\nКлючи: total, banned, blocked, active, messages\n"
        "Пример: blocked=5\nСбросить: total=reset\nИли Отмена", reply_markup=cancel_kb())
    await callback.answer()


@router_panels.message(PanelStates.waiting_edit_stats, F.text)
async def admin_edit_stats_do(message: Message, state: FSMContext):
    raw = message.text.strip()
    if raw == "Отмена":
        await state.clear()
        await message.answer("Отменено", reply_markup=owner_kb())
        return
    if "=" not in raw:
        await message.answer("Формат: ключ=число")
        return
    key, val = [x.strip() for x in raw.split("=", 1)]
    key = key.lower()
    if key not in ("total", "banned", "blocked", "active", "messages"):
        await message.answer("Ключ: total / banned / blocked / active / messages")
        return
    if val.lower() == "reset":
        await del_override(key)
        await message.answer(f"Сброшено: {key}", reply_markup=owner_kb())
        await state.clear()
        return
    if not val.lstrip("-").isdigit():
        await message.answer("Значение должно быть числом.")
        return
    await set_override(key, int(val))
    await message.answer(f"Установлено: {key} = {val}", reply_markup=owner_kb())
    await state.clear()


# ==================== ВЕТКИ ====================

@router_panels.callback_query(F.data == "admin:topics")
async def admin_topics(callback: CallbackQuery):
    topics = await list_all_topics(25)
    if not topics:
        await callback.answer("Веток нет", show_alert=True)
        return
    lines = ["<b>Последние ветки</b>\n"]
    for t in topics:
        name = t.get("full_name") or "—"
        mode = t.get("mode") or "—"
        tag = t.get("admin_tag") or "—"
        mu = t.get("msg_from_user") or 0
        mg = t.get("msg_from_group") or 0
        uname = t.get("username") or "нет"
        lines.append(f"• {name} | {mode} | #{tag}\n"
                     f"  @{uname} | ID: <code>{t['user_id']}</code>\n  сообщ: {mu}/{mg}\n")
    await callback.message.edit_text("\n".join(lines)[:4000], parse_mode=ParseMode.HTML,
                                     reply_markup=back_kb("admin:back"))
    await callback.answer()


# ==================== РЕСТЫ (публичный список) ====================

@router_panels.callback_query(F.data == "admin:testers")
async def admin_testers(callback: CallbackQuery, state: FSMContext):
    rows = await list_testers()
    await state.set_state(PanelStates.waiting_tester)
    await callback.message.answer(
        format_testers(rows) + "\n\nОбновить:\nИмя rest — в ресте\nИмя active — не в ресте\n"
        "удалить Имя — убрать\nИли Отмена", reply_markup=cancel_kb())
    await callback.answer()


@router_panels.message(PanelStates.waiting_tester, F.text)
async def admin_testers_do(message: Message, state: FSMContext):
    raw = message.text.strip()
    if raw == "Отмена":
        await state.clear()
        await message.answer("Отменено", reply_markup=owner_kb())
        return
    if raw.lower().startswith("удалить "):
        await del_tester(raw.split(" ", 1)[1].strip())
        await state.clear()
        await message.answer("Удалено.", reply_markup=owner_kb())
        return
    parts = raw.rsplit(" ", 1)
    if len(parts) != 2 or parts[1].lower() not in ("rest", "active", "рест"):
        await message.answer("Формат: Имя rest   или   Имя active   или   удалить Имя")
        return
    name, st = parts[0].strip(), parts[1].lower()
    on_rest = st in ("rest", "рест")
    await set_tester(name, on_rest)
    await state.clear()
    await message.answer(f"{name}: {'в ресте' if on_rest else 'не в ресте'}",
                         reply_markup=owner_kb())


# ==================== ПРИВЕТСТВИЯ /hi ====================

@router_panels.callback_query(F.data == "admin:hi")
async def admin_hi_start(callback: CallbackQuery, state: FSMContext):
    rows = await list_admin_hi()
    lines = ["Приветствия админов (/hi):"]
    lines += [f"#{r['tag']}: {(r.get('greeting') or '')[:80]}" for r in rows] or ["Пока пусто."]
    lines.append("\nВведи тег: #рихтер\nИли: удалить рихтер\nИли Отмена")
    await state.set_state(PanelStates.waiting_hi_tag)
    await callback.message.answer("\n".join(lines), reply_markup=cancel_kb())
    await callback.answer()


@router_panels.message(PanelStates.waiting_hi_tag, F.text)
async def admin_hi_tag(message: Message, state: FSMContext):
    raw = message.text.strip()
    if raw == "Отмена":
        await state.clear()
        await message.answer("Отменено", reply_markup=owner_kb())
        return
    if raw.lower().startswith("удалить "):
        await del_admin_hi(raw.split(" ", 1)[1].strip())
        await state.clear()
        await message.answer("Приветствие удалено.", reply_markup=owner_kb())
        return
    tag = raw.lstrip("#").strip()
    if not tag:
        await message.answer("Введи тег, например #рихтер")
        return
    await state.update_data(hi_tag=tag)
    await state.set_state(PanelStates.waiting_hi_text)
    await message.answer(f"Тег: #{tag}\nПришли текст приветствия.\nИли Отмена",
                         reply_markup=cancel_kb())


@router_panels.message(PanelStates.waiting_hi_text)
async def admin_hi_text(message: Message, state: FSMContext):
    if (message.text or "").strip() == "Отмена":
        await state.clear()
        await message.answer("Отменено", reply_markup=owner_kb())
        return
    data = await state.get_data()
    tag = data.get("hi_tag")
    greeting = message.text or message.caption
    if not tag or not greeting:
        await message.answer("Нужен текст приветствия.")
        return
    await set_admin_hi(tag, greeting)
    await state.clear()
    await message.answer(f"Готово. В теме пиши: /hi {tag}", reply_markup=owner_kb())


# ==================== ЗАМЕТКИ АДМИНОВ ====================

@router_panels.callback_query(F.data == "admin:notes")
async def admin_notes_start(callback: CallbackQuery, state: FSMContext):
    rows = await list_admin_notes()
    lines = ["Заметки админов:"]
    lines += [f"#{r['tag']}: {(r.get('note') or '')[:80]}" for r in rows] or ["Пока пусто."]
    lines.append("\nВведи тег: #рихтер\nИли: удалить рихтер\nИли Отмена")
    await state.set_state(PanelStates.waiting_note_tag)
    await callback.message.answer("\n".join(lines), reply_markup=cancel_kb())
    await callback.answer()


@router_panels.message(PanelStates.waiting_note_tag, F.text)
async def admin_note_tag(message: Message, state: FSMContext):
    raw = message.text.strip()
    if raw == "Отмена":
        await state.clear()
        await message.answer("Отменено", reply_markup=owner_kb())
        return
    if raw.lower().startswith("удалить "):
        await del_admin_note(raw.split(" ", 1)[1].strip())
        await state.clear()
        await message.answer("Заметки удалены.", reply_markup=owner_kb())
        return
    tag = raw.lstrip("#").strip()
    if not tag:
        await message.answer("Введи тег, например #рихтер")
        return
    await state.update_data(note_tag=tag)
    await state.set_state(PanelStates.waiting_note_text)
    await message.answer(f"Админ: #{tag}\nПришли текст заметки для пользователей.\nИли Отмена",
                         reply_markup=cancel_kb())


@router_panels.message(PanelStates.waiting_note_text)
async def admin_note_text(message: Message, state: FSMContext):
    if (message.text or "").strip() == "Отмена":
        await state.clear()
        await message.answer("Отменено", reply_markup=owner_kb())
        return
    data = await state.get_data()
    tag = data.get("note_tag")
    note = message.text or message.caption
    if not tag or not note:
        await message.answer("Нужен текст заметки.")
        return
    await set_admin_note(tag, note)
    await state.clear()
    await message.answer(f"Заметка для #{tag} сохранена.", reply_markup=owner_kb())


# ==================== MAIN ====================

async def main():
    await init_db()
    dp.include_router(router_user)
    dp.include_router(router_group)
    dp.include_router(router_panels)
    print("Бот «Отчуждённый берег» запущен")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
