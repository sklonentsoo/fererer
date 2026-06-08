import os
import random
import logging
import asyncio
from datetime import datetime, timedelta, date
from zoneinfo import ZoneInfo
import aiosqlite

from dotenv import load_dotenv
load_dotenv()

from aiogram import Bot, Dispatcher, F
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup,
    InlineKeyboardButton, PreCheckoutQuery, LabeledPrice
)
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from apscheduler.schedulers.asyncio import AsyncIOScheduler

# ============================================================
# --- КОНФИГУРАЦИЯ ---
# ============================================================
BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", 0))
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "@admin")
MOSCOW_TZ = ZoneInfo("Europe/Moscow")

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
scheduler = AsyncIOScheduler(timezone=MOSCOW_TZ)
DB_NAME = "doom_farm.db"

# Базовые цены культур
BASE_PRICES = {
    "potatoes": 25,
    "apples": 60,
    "pumpkins": 180,
    "watermelons": 600,
    "dumik": 3500,
}

# Типы ежедневных заданий
TASK_TYPES = [
    {"type": "farm_normal",   "desc": "Выполни обычный сбор {target} раз",      "targets": [2, 3, 4]},
    {"type": "farm_big",      "desc": "Выполни большой сбор {target} раз",       "targets": [1, 2]},
    {"type": "slot_spin",     "desc": "Сыграй в слоты {target} раз",             "targets": [2, 3, 5]},
    {"type": "sell_crops",    "desc": "Продай урожай на {target} DOOM",           "targets": [300, 600, 1000]},
    {"type": "earn_doom",     "desc": "Заработай {target} DOOM любым способом",   "targets": [200, 500, 1000]},
    {"type": "upgrade_farm",  "desc": "Улучши ферму {target} раз",               "targets": [1]},
]

TASK_REWARDS = {
    "farm_normal":  150,
    "farm_big":     400,
    "slot_spin":    200,
    "sell_crops":   300,
    "earn_doom":    250,
    "upgrade_farm": 500,
}


# ============================================================
# --- FSM STATES ---
# ============================================================
class GameStates(StatesGroup):
    waiting_for_broadcast = State()
    waiting_for_admin_give_username = State()
    waiting_for_admin_give_amount = State()
    waiting_for_admin_take_username = State()
    waiting_for_admin_take_amount = State()
    waiting_for_admin_reset_user = State()


# ============================================================
# --- ИНИЦИАЛИЗАЦИЯ БД ---
# ============================================================
async def init_db():
    async with aiosqlite.connect(DB_NAME) as db:
        # Основная таблица игроков
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                doom_balance INTEGER DEFAULT 500,
                farm_level INTEGER DEFAULT 1,
                last_farm_time TEXT,
                last_big_farm_time TEXT,
                last_rob_time TEXT,
                last_slot_time TEXT,
                shield_until TEXT,
                has_started_bot INTEGER DEFAULT 0,
                crop_potatoes INTEGER DEFAULT 0,
                crop_apples INTEGER DEFAULT 0,
                crop_pumpkins INTEGER DEFAULT 0,
                crop_watermelons INTEGER DEFAULT 0,
                crop_dumik INTEGER DEFAULT 0
            )
        """)

        # Виртуальный аккаунт полиции
        await db.execute("""
            INSERT INTO users (user_id, username, first_name, doom_balance)
            VALUES (0, 'police_dep', 'Казна Полиции', 0)
            ON CONFLICT(user_id) DO NOTHING
        """)

        # Таблица чатов
        await db.execute("""
            CREATE TABLE IF NOT EXISTS chats (
                chat_id INTEGER PRIMARY KEY,
                chat_title TEXT,
                date_added TEXT,
                is_active INTEGER DEFAULT 1
            )
        """)

        # Таблица участников чата (для топа чата)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS chat_members (
                user_id INTEGER,
                chat_id INTEGER,
                last_seen TEXT,
                joined_at TEXT,
                PRIMARY KEY (user_id, chat_id)
            )
        """)

        # Таблица динамических цен (своя для каждого чата)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS market_prices (
                chat_id INTEGER,
                crop_type TEXT,
                current_price INTEGER,
                base_price INTEGER,
                sales_count INTEGER DEFAULT 0,
                last_updated TEXT,
                PRIMARY KEY (chat_id, crop_type)
            )
        """)

        # Таблица лотереи
        await db.execute("""
            CREATE TABLE IF NOT EXISTS lottery (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                chat_id INTEGER,
                tickets INTEGER DEFAULT 1,
                lottery_date TEXT
            )
        """)

        # Таблица ежедневных заданий
        await db.execute("""
            CREATE TABLE IF NOT EXISTS daily_tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                task_date TEXT,
                task_type TEXT,
                description TEXT,
                target INTEGER,
                progress INTEGER DEFAULT 0,
                reward INTEGER,
                completed INTEGER DEFAULT 0
            )
        """)

        # Системная статистика
        await db.execute("""
            CREATE TABLE IF NOT EXISTS system_stats (
                total_spins INTEGER DEFAULT 0,
                total_robs INTEGER DEFAULT 0,
                total_stars_deposited INTEGER DEFAULT 0
            )
        """)
        async with db.execute("SELECT COUNT(*) FROM system_stats") as cursor:
            if (await cursor.fetchone())[0] == 0:
                await db.execute("INSERT INTO system_stats DEFAULT VALUES")

        await db.commit()


# ============================================================
# --- ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ---
# ============================================================
async def register_user_chat(user_id: int, username: str, first_name: str, chat_id: int = None, chat_title: str = None):
    if user_id == 0:
        return
    safe_name = first_name.replace("<", "&lt;").replace(">", "&gt;") if first_name else "Игрок"
    safe_username = f"@{username}" if username else None
    now = datetime.now().isoformat()

    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("""
            INSERT INTO users (user_id, username, first_name, has_started_bot)
            VALUES (?, ?, ?, 1)
            ON CONFLICT(user_id) DO UPDATE SET username=excluded.username, first_name=excluded.first_name
        """, (user_id, safe_username, safe_name))

        if chat_id and chat_id < 0:
            # Регистрируем чат
            await db.execute("""
                INSERT INTO chats (chat_id, chat_title, date_added)
                VALUES (?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET chat_title=excluded.chat_title, is_active=1
            """, (chat_id, chat_title or "Чат", now))

            # Регистрируем участника чата
            await db.execute("""
                INSERT INTO chat_members (user_id, chat_id, last_seen, joined_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id, chat_id) DO UPDATE SET last_seen=excluded.last_seen
            """, (user_id, chat_id, now, now))

            # Инициализируем цены для чата если их нет
            for crop, base_price in BASE_PRICES.items():
                await db.execute("""
                    INSERT INTO market_prices (chat_id, crop_type, current_price, base_price, last_updated)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(chat_id, crop_type) DO NOTHING
                """, (chat_id, crop, base_price, base_price, now))

        await db.commit()


async def get_user(user_id: int):
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)) as cursor:
            return await cursor.fetchone()


async def get_user_by_username(username: str):
    clean = username.strip()
    if not clean.startswith("@"):
        clean = f"@{clean}"
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM users WHERE LOWER(username) = LOWER(?)", (clean,)
        ) as cursor:
            return await cursor.fetchone()


async def update_balance(user_id: int, amount: int):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            "UPDATE users SET doom_balance = doom_balance + ? WHERE user_id = ?",
            (amount, user_id)
        )
        await db.commit()


async def increment_sys_stat(column: str, amount: int = 1):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(f"UPDATE system_stats SET {column} = {column} + ?", (amount,))
        await db.commit()


def calc_crop_value_with_prices(user, prices: dict) -> int:
    return (
        user['crop_potatoes'] * prices.get("potatoes", BASE_PRICES["potatoes"])
        + user['crop_apples'] * prices.get("apples", BASE_PRICES["apples"])
        + user['crop_pumpkins'] * prices.get("pumpkins", BASE_PRICES["pumpkins"])
        + user['crop_watermelons'] * prices.get("watermelons", BASE_PRICES["watermelons"])
        + user['crop_dumik'] * prices.get("dumik", BASE_PRICES["dumik"])
    )


def calc_crop_value(user) -> int:
    return calc_crop_value_with_prices(user, BASE_PRICES)


async def get_chat_prices(chat_id: int) -> dict:
    prices = dict(BASE_PRICES)
    if not chat_id or chat_id > 0:
        return prices
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute(
            "SELECT crop_type, current_price FROM market_prices WHERE chat_id = ?", (chat_id,)
        ) as cursor:
            rows = await cursor.fetchall()
    for row in rows:
        prices[row[0]] = row[1]
    return prices


async def update_market_prices(chat_id: int, sold_crops: dict):
    """Пересчитывает цены после продажи. sold_crops = {"potatoes": 5, "apples": 2, ...}"""
    if not chat_id or chat_id > 0:
        return
    now = datetime.now().isoformat()
    async with aiosqlite.connect(DB_NAME) as db:
        for crop, qty in sold_crops.items():
            if qty <= 0:
                continue
            async with db.execute(
                "SELECT current_price, base_price, sales_count, last_updated FROM market_prices WHERE chat_id=? AND crop_type=?",
                (chat_id, crop)
            ) as cursor:
                row = await cursor.fetchone()
            if not row:
                continue

            current_price, base_price, sales_count, last_updated = row

            # Сброс счётчика если прошло больше 2 часов
            if last_updated:
                last_dt = datetime.fromisoformat(last_updated)
                if datetime.now() - last_dt > timedelta(hours=2):
                    sales_count = 0

            new_sales = sales_count + qty

            # Чем больше продают — тем ниже цена (до -20%)
            # Чем меньше продают — тем выше (до +20%)
            if new_sales > 50:
                factor = 0.80
            elif new_sales > 30:
                factor = 0.88
            elif new_sales > 15:
                factor = 0.94
            elif new_sales < 3:
                factor = 1.20
            elif new_sales < 8:
                factor = 1.10
            else:
                factor = 1.00

            new_price = max(int(base_price * 0.80), min(int(base_price * factor), int(base_price * 1.20)))

            await db.execute("""
                UPDATE market_prices
                SET current_price=?, sales_count=?, last_updated=?
                WHERE chat_id=? AND crop_type=?
            """, (new_price, new_sales, now, chat_id, crop))
        await db.commit()


def decode_slot_value(dice_value: int):
    val = dice_value - 1
    return val % 4, (val // 4) % 4, (val // 16) % 4


def check_slot_cooldown(last_slot_time_str: str) -> tuple[bool, int, int]:
    if not last_slot_time_str:
        return False, 0, 0
    last_time = datetime.fromisoformat(last_slot_time_str)
    cooldown_end = last_time + timedelta(minutes=10)
    if datetime.now() < cooldown_end:
        rem = cooldown_end - datetime.now()
        return True, int(rem.total_seconds() // 60), int(rem.total_seconds() % 60)
    return False, 0, 0


def is_admin(user_id: int) -> bool:
    return user_id == ADMIN_ID


# ============================================================
# --- ЕЖЕДНЕВНЫЕ ЗАДАНИЯ ---
# ============================================================
async def get_or_create_daily_tasks(user_id: int) -> list:
    today = date.today().isoformat()
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM daily_tasks WHERE user_id=? AND task_date=?",
            (user_id, today)
        ) as cursor:
            tasks = await cursor.fetchall()

        if tasks:
            return list(tasks)

        # Генерируем 3 случайных уникальных задания
        chosen_templates = random.sample(TASK_TYPES, min(3, len(TASK_TYPES)))
        new_tasks = []
        for tmpl in chosen_templates:
            target = random.choice(tmpl["targets"])
            desc = tmpl["desc"].format(target=target)
            reward = TASK_REWARDS[tmpl["type"]]
            await db.execute("""
                INSERT INTO daily_tasks (user_id, task_date, task_type, description, target, reward)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (user_id, today, tmpl["type"], desc, target, reward))

        await db.commit()

        async with db.execute(
            "SELECT * FROM daily_tasks WHERE user_id=? AND task_date=?",
            (user_id, today)
        ) as cursor:
            new_tasks = await cursor.fetchall()
        return list(new_tasks)


async def progress_task(user_id: int, task_type: str, amount: int = 1):
    """Засчитывает прогресс задания и возвращает награду если выполнено."""
    today = date.today().isoformat()
    reward_earned = 0
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("""
            SELECT * FROM daily_tasks
            WHERE user_id=? AND task_date=? AND task_type=? AND completed=0
        """, (user_id, today, task_type)) as cursor:
            task = await cursor.fetchone()

        if not task:
            return 0

        new_progress = task['progress'] + amount
        if new_progress >= task['target']:
            await db.execute("""
                UPDATE daily_tasks SET progress=?, completed=1 WHERE id=?
            """, (task['target'], task['id']))
            reward_earned = task['reward']
            await db.execute(
                "UPDATE users SET doom_balance = doom_balance + ? WHERE user_id = ?",
                (reward_earned, user_id)
            )
        else:
            await db.execute(
                "UPDATE daily_tasks SET progress=? WHERE id=?",
                (new_progress, task['id'])
            )
        await db.commit()
    return reward_earned


# ============================================================
# --- ЛОТЕРЕЯ ---
# ============================================================
async def buy_lottery_ticket(user_id: int, chat_id: int) -> tuple[bool, str]:
    user = await get_user(user_id)
    if not user:
        return False, "❌ Вы не зарегистрированы."
    if user['doom_balance'] < 500:
        return False, "❌ Недостаточно DOOM! Билет стоит 500 DOOM."

    today = date.today().isoformat()
    async with aiosqlite.connect(DB_NAME) as db:
        # Проверяем уже куплен ли билет сегодня
        async with db.execute("""
            SELECT id, tickets FROM lottery
            WHERE user_id=? AND chat_id=? AND lottery_date=?
        """, (user_id, chat_id, today)) as cursor:
            existing = await cursor.fetchone()

        await db.execute(
            "UPDATE users SET doom_balance = doom_balance - 500 WHERE user_id = ?",
            (user_id,)
        )

        if existing:
            await db.execute(
                "UPDATE lottery SET tickets = tickets + 1 WHERE id=?",
                (existing[0],)
            )
            new_tickets = existing[1] + 1
        else:
            await db.execute(
                "INSERT INTO lottery (user_id, chat_id, tickets, lottery_date) VALUES (?,?,1,?)",
                (user_id, chat_id, today)
            )
            new_tickets = 1

        # Считаем банк
        async with db.execute(
            "SELECT SUM(tickets) FROM lottery WHERE chat_id=? AND lottery_date=?",
            (chat_id, today)
        ) as cursor:
            total_tickets = (await cursor.fetchone())[0] or 0

        await db.commit()

    bank = total_tickets * 500
    return True, (
        f"🎟 Билет куплен! У вас {new_tickets} билет(ов) на сегодня.\n"
        f"🏦 Банк лотереи: <b>{bank}</b> DOOM\n"
        f"⏰ Розыгрыш сегодня в 20:00 по МСК"
    )


async def run_lottery_draw():
    """Запускается планировщиком в 20:00 МСК."""
    today = date.today().isoformat()
    async with aiosqlite.connect(DB_NAME) as db:
        # Получаем все чаты где есть участники сегодня
        async with db.execute(
            "SELECT DISTINCT chat_id FROM lottery WHERE lottery_date=?", (today,)
        ) as cursor:
            chats = await cursor.fetchall()

        for (chat_id,) in chats:
            async with db.execute(
                "SELECT user_id, tickets FROM lottery WHERE chat_id=? AND lottery_date=?",
                (chat_id, today)
            ) as cursor:
                participants = await cursor.fetchall()

            if not participants:
                continue

            # Взвешенный розыгрыш — больше билетов = больше шансов
            pool = []
            for uid, tickets in participants:
                pool.extend([uid] * tickets)

            winner_id = random.choice(pool)
            total_bank = sum(t for _, t in participants) * 500

            # Начисляем приз победителю
            await db.execute(
                "UPDATE users SET doom_balance = doom_balance + ? WHERE user_id = ?",
                (total_bank, winner_id)
            )

            # Получаем имя победителя
            async with db.execute(
                "SELECT first_name, username FROM users WHERE user_id=?", (winner_id,)
            ) as cursor:
                winner_row = await cursor.fetchone()

            winner_name = winner_row[1] if winner_row and winner_row[1] else (winner_row[0] if winner_row else "Игрок")

            try:
                await bot.send_message(
                    chat_id,
                    f"🎰 <b>РОЗЫГРЫШ ЛОТЕРЕИ!</b>\n\n"
                    f"🏆 Победитель: <b>{winner_name}</b>\n"
                    f"💰 Выигрыш: <b>{total_bank}</b> DOOM\n"
                    f"🎟 Всего билетов было: <b>{len(pool)}</b>\n\n"
                    f"Поздравляем! Завтра — новый розыгрыш 🎉",
                    parse_mode="HTML"
                )
            except Exception as e:
                logging.warning(f"Не удалось отправить результат лотереи в чат {chat_id}: {e}")

        await db.commit()


# ============================================================
# --- ОБНОВЛЕНИЕ ЦЕН (планировщик каждые 2 часа) ---
# ============================================================
async def reset_market_prices():
    """Постепенно возвращает цены к базовым если продаж не было."""
    now = datetime.now().isoformat()
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute("SELECT chat_id, crop_type, current_price, base_price, last_updated FROM market_prices") as cursor:
            rows = await cursor.fetchall()

        for chat_id, crop_type, current_price, base_price, last_updated in rows:
            if not last_updated:
                continue
            last_dt = datetime.fromisoformat(last_updated)
            if datetime.now() - last_dt > timedelta(hours=2):
                # Плавное возвращение к базовой цене
                if current_price != base_price:
                    new_price = int(current_price + (base_price - current_price) * 0.3)
                    await db.execute("""
                        UPDATE market_prices SET current_price=?, sales_count=0, last_updated=?
                        WHERE chat_id=? AND crop_type=?
                    """, (new_price, now, chat_id, crop_type))
        await db.commit()


# ============================================================
# --- КЛАВИАТУРЫ ---
# ============================================================
def get_main_keyboard():
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="🚜 Сбор урожая", callback_data="main_farmsubmenu"),
        InlineKeyboardButton(text="🎒 Мой склад", callback_data="main_inventory")
    )
    kb.row(
        InlineKeyboardButton(text="📈 Апгрейд", callback_data="main_upgrade"),
        InlineKeyboardButton(text="💰 Профиль", callback_data="main_balance")
    )
    kb.row(
        InlineKeyboardButton(text="🎰 Казино Слот", callback_data="slot_menu_open"),
        InlineKeyboardButton(text="📋 Задания", callback_data="main_tasks")
    )
    kb.row(
        InlineKeyboardButton(text="🏆 Топ чата", callback_data="main_top_chat"),
        InlineKeyboardButton(text="🌍 Глобальный топ", callback_data="main_top_global")
    )
    kb.row(
        InlineKeyboardButton(text="ℹ️ Справка", callback_data="main_help"),
        InlineKeyboardButton(text="💳 Донат 🌟", url="https://t.me/FermaDoomBot?start=wallet")
    )
    return kb.as_markup()


def get_slot_keyboard(current_bet: int):
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="-50", callback_data="bet_change_-50"),
        InlineKeyboardButton(text="+50", callback_data="bet_change_50")
    )
    kb.row(
        InlineKeyboardButton(text="-500", callback_data="bet_change_-500"),
        InlineKeyboardButton(text="+500", callback_data="bet_change_500")
    )
    kb.row(InlineKeyboardButton(text=f"🎰 Крутить ({current_bet} DOOM)", callback_data="slot_action_spin"))
    kb.row(InlineKeyboardButton(text="« Назад в меню", callback_data="main_root"))
    return kb.as_markup()


def get_slot_end_keyboard(bet: int):
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text=f"🎰 Крутить снова ({bet})", callback_data="slot_action_spin"))
    kb.row(InlineKeyboardButton(text="« Назад в меню", callback_data="main_root"))
    return kb.as_markup()


def get_farm_submenu_keyboard():
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="🌾 Обычный сбор (1ч)", callback_data="farm_action_normal"),
        InlineKeyboardButton(text="🧺 Большой сбор (6ч)", callback_data="farm_action_big")
    )
    kb.row(InlineKeyboardButton(text="« Назад в меню", callback_data="main_root"))
    return kb.as_markup()


def get_back_keyboard():
    kb = InlineKeyboardBuilder()
    kb.add(InlineKeyboardButton(text="« Назад в меню", callback_data="main_root"))
    return kb.as_markup()


def get_inventory_keyboard():
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text="💰 Продать весь урожай", callback_data="crop_sell_all"))
    kb.row(InlineKeyboardButton(text="« Назад в меню", callback_data="main_root"))
    return kb.as_markup()


def get_lottery_keyboard(chat_id: int):
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text="🎟 Купить билет (500 DOOM)", callback_data=f"lottery_buy_{chat_id}"))
    kb.row(InlineKeyboardButton(text="« Назад в меню", callback_data="main_root"))
    return kb.as_markup()


# --- АДМИН КЛАВИАТУРЫ ---
def get_admin_keyboard():
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="📊 Статистика", callback_data="adm_stats"),
        InlineKeyboardButton(text="👥 Игроки", callback_data="adm_players")
    )
    kb.row(
        InlineKeyboardButton(text="📢 Рассылка", callback_data="adm_broadcast"),
        InlineKeyboardButton(text="🔍 Найти игрока", callback_data="adm_find")
    )
    kb.row(
        InlineKeyboardButton(text="💰 Начислить DOOM", callback_data="adm_give"),
        InlineKeyboardButton(text="💸 Снять DOOM", callback_data="adm_take")
    )
    kb.row(
        InlineKeyboardButton(text="🗑 Сбросить игрока", callback_data="adm_reset"),
        InlineKeyboardButton(text="🏛 Казна Полиции", callback_data="adm_police")
    )
    kb.row(
        InlineKeyboardButton(text="🎰 Итоги лотереи", callback_data="adm_lottery"),
        InlineKeyboardButton(text="📈 Рынок чатов", callback_data="adm_market")
    )
    kb.row(InlineKeyboardButton(text="🔄 Обновить", callback_data="adm_refresh"))
    return kb.as_markup()


def get_admin_back_keyboard():
    kb = InlineKeyboardBuilder()
    kb.add(InlineKeyboardButton(text="« Назад в админку", callback_data="adm_back"))
    return kb.as_markup()


def get_broadcast_confirm_keyboard():
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="✅ Отправить всем", callback_data="adm_broadcast_confirm"),
        InlineKeyboardButton(text="❌ Отмена", callback_data="adm_back")
    )
    return kb.as_markup()


# ============================================================
# --- ТЕКСТЫ ---
# ============================================================
def get_help_text():
    return (
        "ℹ️ <b>СПРАВКА ПО ИГРЕ DOOM FERMA</b>\n\n"
        "🚜 <b>Сбор урожая:</b>\n"
        "• Обычный сбор: кулдаун 1 час\n"
        "• Большой сбор: кулдаун 6 часов, даёт x5 ресурсов\n\n"
        "📈 <b>Базовые цены рынка:</b>\n"
        "• Картошка: 25 DOOM (цена зависит от спроса в чате)\n"
        "• Яблоки: 60 DOOM\n"
        "• Тыквы (с 5 лвл): 180 DOOM\n"
        "• Арбузы (с 10 лвл): 600 DOOM\n"
        "• Думик (редкость): 3500 DOOM\n\n"
        "📋 <b>Ежедневные задания:</b>\n"
        "• 3 случайных задания каждый день\n"
        "• Обновляются в полночь\n"
        "• За каждое — DOOM-награда\n\n"
        "🎟 <b>Лотерея:</b>\n"
        "• Билет стоит 500 DOOM\n"
        "• Розыгрыш в 20:00 по МСК\n"
        "• Весь банк — победителю!\n\n"
        "⚔️ <b>Грабёж:</b>\n"
        "• Стоит 10 звёзд 🌟 за попытку, КД 8 часов\n"
        "• Только игроки с разницей баланса до 50%\n"
        "• Провал — штраф в Казну Полиции"
    )


def format_user_stat_text(user, name_string):
    shield_status = (
        f"До {user['shield_until'][:16]}"
        if user['shield_until'] and datetime.fromisoformat(user['shield_until']) > datetime.now()
        else "Отсутствует"
    )
    total_price = calc_crop_value(user)
    return (
        f"📊 <b>ИГРОВАЯ СТАТИСТИКА:</b> {name_string}\n\n"
        f"💰 Баланс: <b>{user['doom_balance']}</b> DOOM\n"
        f"🚜 Уровень фермы: <b>{user['farm_level']}/15</b>\n"
        f"🛡 Щит: <i>{shield_status}</i>\n\n"
        f"🎒 <b>Склад:</b>\n"
        f"🥔 Картошка: {user['crop_potatoes']} шт.\n"
        f"🍎 Яблоки: {user['crop_apples']} шт.\n"
        f"🎃 Тыквы: {user['crop_pumpkins']} шт.\n"
        f"🍉 Арбузы: {user['crop_watermelons']} шт.\n"
        f"🌀 Думик: {user['crop_dumik']} шт.\n\n"
        f"💵 Рыночная ценность: <b>{total_price}</b> DOOM"
    )


# ============================================================
# --- /start ---
# ============================================================
@dp.message(Command("start"), F.chat.type == "private")
async def cmd_start_private(message: Message, state: FSMContext):
    await state.clear()
    await register_user_chat(message.from_user.id, message.from_user.username, message.from_user.first_name)
    await message.answer(
        f"🛸 Добро пожаловать, <b>{message.from_user.first_name}</b>!\n\n"
        "Личный кабинет активирован. Перейдите в игровой чат и напишите "
        "<b>меню</b> чтобы начать играть!",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="💼 Мой Кошелёк", callback_data="open_wallet")]
        ]),
        parse_mode="HTML"
    )


# ============================================================
# --- /admin ---
# ============================================================
@dp.message(Command("admin"), F.chat.type == "private")
async def cmd_admin(message: Message, state: FSMContext):
    await state.clear()
    if not is_admin(message.from_user.id):
        await message.answer("❌ Нет доступа.")
        return
    await show_admin_panel(message)


async def show_admin_panel(message: Message):
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute("SELECT COUNT(*) FROM users WHERE user_id != 0") as cursor:
            total_users = (await cursor.fetchone())[0]
        async with db.execute("SELECT COUNT(*) FROM users WHERE has_started_bot=1 AND user_id!=0") as cursor:
            active_users = (await cursor.fetchone())[0]
        async with db.execute("SELECT COUNT(*) FROM chats WHERE is_active=1") as cursor:
            total_chats = (await cursor.fetchone())[0]
        async with db.execute("SELECT * FROM system_stats LIMIT 1") as cursor:
            stats = await cursor.fetchone()

    text = (
        "🛠 <b>ПАНЕЛЬ АДМИНИСТРАТОРА</b>\n\n"
        f"👥 Игроков в БД: <b>{total_users}</b>\n"
        f"✅ Запустили бота: <b>{active_users}</b>\n"
        f"💬 Активных чатов: <b>{total_chats}</b>\n"
        f"🎰 Прокруток слота: <b>{stats[0] if stats else 0}</b>\n"
        f"🥷 Грабежей: <b>{stats[1] if stats else 0}</b>\n"
        f"🌟 Звёзд задепонировано: <b>{stats[2] if stats else 0}</b>"
    )
    await message.answer(text, reply_markup=get_admin_keyboard(), parse_mode="HTML")


# ============================================================
# --- /cancel ---
# ============================================================
@dp.message(Command("cancel"), F.chat.type == "private")
async def cmd_cancel(message: Message, state: FSMContext):
    if await state.get_state() is None:
        return
    await state.clear()
    if is_admin(message.from_user.id):
        await show_admin_panel(message)
    else:
        await message.answer("❌ Действие отменено.")


# ============================================================
# --- ADMIN CALLBACKS ---
# ============================================================
@dp.callback_query(F.data.startswith("adm_"))
async def admin_callbacks(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("❌ Нет доступа!", show_alert=True)
        return

    action = callback.data.removeprefix("adm_")

    # Назад / Обновить
    if action in ("back", "refresh"):
        await state.clear()
        async with aiosqlite.connect(DB_NAME) as db:
            async with db.execute("SELECT COUNT(*) FROM users WHERE user_id!=0") as cursor:
                total_users = (await cursor.fetchone())[0]
            async with db.execute("SELECT COUNT(*) FROM users WHERE has_started_bot=1 AND user_id!=0") as cursor:
                active_users = (await cursor.fetchone())[0]
            async with db.execute("SELECT COUNT(*) FROM chats WHERE is_active=1") as cursor:
                total_chats = (await cursor.fetchone())[0]
            async with db.execute("SELECT * FROM system_stats LIMIT 1") as cursor:
                stats = await cursor.fetchone()
        text = (
            "🛠 <b>ПАНЕЛЬ АДМИНИСТРАТОРА</b>\n\n"
            f"👥 Игроков в БД: <b>{total_users}</b>\n"
            f"✅ Запустили бота: <b>{active_users}</b>\n"
            f"💬 Активных чатов: <b>{total_chats}</b>\n"
            f"🎰 Прокруток слота: <b>{stats[0] if stats else 0}</b>\n"
            f"🥷 Грабежей: <b>{stats[1] if stats else 0}</b>\n"
            f"🌟 Звёзд задепонировано: <b>{stats[2] if stats else 0}</b>"
        )
        try:
            await callback.message.edit_text(text, reply_markup=get_admin_keyboard(), parse_mode="HTML")
        except Exception:
            pass
        await callback.answer("✅ Обновлено" if action == "refresh" else "")
        return

    # Статистика
    if action == "stats":
        async with aiosqlite.connect(DB_NAME) as db:
            async with db.execute("SELECT COUNT(*) FROM users WHERE user_id!=0") as cursor:
                total_users = (await cursor.fetchone())[0]
            async with db.execute("SELECT COUNT(*) FROM users WHERE has_started_bot=1 AND user_id!=0") as cursor:
                active_users = (await cursor.fetchone())[0]
            async with db.execute("SELECT SUM(doom_balance) FROM users WHERE user_id!=0") as cursor:
                total_doom = (await cursor.fetchone())[0] or 0
            async with db.execute("SELECT COUNT(*) FROM chats WHERE is_active=1") as cursor:
                total_chats = (await cursor.fetchone())[0]
            async with db.execute("SELECT doom_balance FROM users WHERE user_id=0") as cursor:
                police_bal = (await cursor.fetchone())[0] or 0
            async with db.execute("SELECT * FROM system_stats LIMIT 1") as cursor:
                stats = await cursor.fetchone()
            today = date.today().isoformat()
            async with db.execute(
                "SELECT COUNT(DISTINCT user_id), SUM(tickets) FROM lottery WHERE lottery_date=?", (today,)
            ) as cursor:
                lottery_row = await cursor.fetchone()

        lotto_players = lottery_row[0] or 0
        lotto_bank = (lottery_row[1] or 0) * 500
        text = (
            "📊 <b>РАСШИРЕННАЯ СТАТИСТИКА</b>\n\n"
            f"👥 Игроков всего: <b>{total_users}</b>\n"
            f"✅ Запустили бота: <b>{active_users}</b>\n"
            f"💬 Чатов: <b>{total_chats}</b>\n\n"
            f"💰 DOOM в обороте: <b>{total_doom:,}</b>\n"
            f"🏛 Казна полиции: <b>{police_bal:,}</b>\n\n"
            f"🎟 Лотерея сегодня: <b>{lotto_players}</b> участников, банк <b>{lotto_bank}</b> DOOM\n\n"
            f"🎰 Прокруток слота: <b>{stats[0] if stats else 0}</b>\n"
            f"🥷 Грабежей: <b>{stats[1] if stats else 0}</b>\n"
            f"🌟 Звёзд: <b>{stats[2] if stats else 0}</b>"
        )
        try:
            await callback.message.edit_text(text, reply_markup=get_admin_back_keyboard(), parse_mode="HTML")
        except Exception:
            pass
        await callback.answer()
        return

    # Топ игроков
    if action == "players":
        async with aiosqlite.connect(DB_NAME) as db:
            async with db.execute("""
                SELECT user_id, username, first_name, doom_balance, farm_level
                FROM users WHERE user_id!=0
                ORDER BY doom_balance DESC LIMIT 20
            """) as cursor:
                rows = await cursor.fetchall()
        text = "👥 <b>ТОП-20 ИГРОКОВ:</b>\n\n"
        for i, (uid, uname, fname, bal, lvl) in enumerate(rows, 1):
            display = uname if uname else fname
            text += f"{i}. {display} — <b>{bal:,}</b> DOOM | Фм.{lvl}\n"
        try:
            await callback.message.edit_text(text, reply_markup=get_admin_back_keyboard(), parse_mode="HTML")
        except Exception:
            pass
        await callback.answer()
        return

    # Лотерея (итоги по чатам)
    if action == "lottery":
        today = date.today().isoformat()
        async with aiosqlite.connect(DB_NAME) as db:
            async with db.execute("""
                SELECT l.chat_id, c.chat_title, COUNT(DISTINCT l.user_id), SUM(l.tickets)
                FROM lottery l LEFT JOIN chats c ON l.chat_id=c.chat_id
                WHERE l.lottery_date=?
                GROUP BY l.chat_id
            """, (today,)) as cursor:
                rows = await cursor.fetchall()
        if not rows:
            text = "🎟 <b>Лотерея</b>\n\nСегодня билетов ещё никто не купил."
        else:
            text = f"🎟 <b>Лотерея на {today}:</b>\n\n"
            for chat_id, chat_title, players, tickets in rows:
                bank = (tickets or 0) * 500
                text += f"💬 {chat_title or chat_id}: {players} игроков, {tickets} билетов, банк {bank:,} DOOM\n"
        try:
            await callback.message.edit_text(text, reply_markup=get_admin_back_keyboard(), parse_mode="HTML")
        except Exception:
            pass
        await callback.answer()
        return

    # Рынок чатов
    if action == "market":
        async with aiosqlite.connect(DB_NAME) as db:
            async with db.execute("""
                SELECT mp.chat_id, c.chat_title, mp.crop_type, mp.current_price, mp.base_price
                FROM market_prices mp LEFT JOIN chats c ON mp.chat_id=c.chat_id
                ORDER BY mp.chat_id, mp.crop_type
            """) as cursor:
                rows = await cursor.fetchall()

        if not rows:
            text = "📈 Данных рынка пока нет."
        else:
            text = "📈 <b>ЦЕНЫ ПО ЧАТАМ:</b>\n\n"
            current_chat = None
            for chat_id, chat_title, crop, cur_price, base_price in rows:
                if chat_id != current_chat:
                    text += f"\n💬 <b>{chat_title or chat_id}:</b>\n"
                    current_chat = chat_id
                arrow = "🔺" if cur_price > base_price else ("🔻" if cur_price < base_price else "➖")
                text += f"  {arrow} {crop}: {cur_price} (база {base_price})\n"
        try:
            await callback.message.edit_text(text, reply_markup=get_admin_back_keyboard(), parse_mode="HTML")
        except Exception:
            pass
        await callback.answer()
        return

    # Казна полиции
    if action == "police":
        async with aiosqlite.connect(DB_NAME) as db:
            async with db.execute("SELECT doom_balance FROM users WHERE user_id=0") as cursor:
                row = await cursor.fetchone()
        bal = row[0] if row else 0
        kb = InlineKeyboardBuilder()
        kb.row(InlineKeyboardButton(text="🗑 Обнулить казну", callback_data="adm_police_reset"))
        kb.row(InlineKeyboardButton(text="« Назад в админку", callback_data="adm_back"))
        try:
            await callback.message.edit_text(
                f"🏛 <b>Казна Полиции</b>\n\nБаланс: <b>{bal:,}</b> DOOM",
                reply_markup=kb.as_markup(), parse_mode="HTML"
            )
        except Exception:
            pass
        await callback.answer()
        return

    if action == "police_reset":
        async with aiosqlite.connect(DB_NAME) as db:
            await db.execute("UPDATE users SET doom_balance=0 WHERE user_id=0")
            await db.commit()
        await callback.answer("✅ Казна обнулена!", show_alert=True)
        kb = InlineKeyboardBuilder()
        kb.row(InlineKeyboardButton(text="🗑 Обнулить казну", callback_data="adm_police_reset"))
        kb.row(InlineKeyboardButton(text="« Назад в админку", callback_data="adm_back"))
        try:
            await callback.message.edit_text(
                "🏛 <b>Казна Полиции</b>\n\nБаланс: <b>0</b> DOOM",
                reply_markup=kb.as_markup(), parse_mode="HTML"
            )
        except Exception:
            pass
        return

    # Начислить DOOM
    if action == "give":
        await state.set_state(GameStates.waiting_for_admin_give_username)
        await state.update_data(admin_action="give")
        try:
            await callback.message.edit_text(
                "💰 <b>Начисление DOOM</b>\n\nВведите @username или ID:\n\n/cancel — отмена",
                reply_markup=get_admin_back_keyboard(), parse_mode="HTML"
            )
        except Exception:
            pass
        await callback.answer()
        return

    # Снять DOOM
    if action == "take":
        await state.set_state(GameStates.waiting_for_admin_take_username)
        try:
            await callback.message.edit_text(
                "💸 <b>Снятие DOOM</b>\n\nВведите @username или ID:\n\n/cancel — отмена",
                reply_markup=get_admin_back_keyboard(), parse_mode="HTML"
            )
        except Exception:
            pass
        await callback.answer()
        return

    # Сброс игрока
    if action == "reset":
        await state.set_state(GameStates.waiting_for_admin_reset_user)
        try:
            await callback.message.edit_text(
                "🗑 <b>Сброс аккаунта</b>\n\n⚠️ Сбросит баланс, уровень и склад!\n\nВведите @username или ID:\n\n/cancel — отмена",
                reply_markup=get_admin_back_keyboard(), parse_mode="HTML"
            )
        except Exception:
            pass
        await callback.answer()
        return

    # Поиск игрока
    if action == "find":
        await state.set_state(GameStates.waiting_for_admin_give_username)
        await state.update_data(admin_action="find")
        try:
            await callback.message.edit_text(
                "🔍 <b>Поиск игрока</b>\n\nВведите @username или ID:\n\n/cancel — отмена",
                reply_markup=get_admin_back_keyboard(), parse_mode="HTML"
            )
        except Exception:
            pass
        await callback.answer()
        return

    # Рассылка
    if action == "broadcast":
        await state.set_state(GameStates.waiting_for_broadcast)
        try:
            await callback.message.edit_text(
                "📢 <b>Рассылка</b>\n\nОтправьте текст рассылки. Поддерживается HTML.\n\n/cancel — отмена",
                reply_markup=get_admin_back_keyboard(), parse_mode="HTML"
            )
        except Exception:
            pass
        await callback.answer()
        return

    # Подтверждение рассылки
    if action == "broadcast_confirm":
        data = await state.get_data()
        broadcast_text = data.get("broadcast_text")
        if not broadcast_text:
            await callback.answer("❌ Текст не найден.", show_alert=True)
            return

        async with aiosqlite.connect(DB_NAME) as db:
            async with db.execute(
                "SELECT user_id FROM users WHERE has_started_bot=1 AND user_id!=0"
            ) as cursor:
                all_users = await cursor.fetchall()

        await state.clear()
        sent, failed = 0, 0
        try:
            await callback.message.edit_text(
                f"📢 Рассылка запущена... Получателей: {len(all_users)}",
                parse_mode="HTML"
            )
        except Exception:
            pass
        await callback.answer()

        for (uid,) in all_users:
            try:
                await bot.send_message(uid, broadcast_text, parse_mode="HTML")
                sent += 1
                await asyncio.sleep(0.05)
            except Exception:
                failed += 1

        result = (
            f"📢 <b>Рассылка завершена!</b>\n\n"
            f"✅ Доставлено: <b>{sent}</b>\n"
            f"❌ Не доставлено: <b>{failed}</b>"
        )
        try:
            await callback.message.edit_text(result, reply_markup=get_admin_back_keyboard(), parse_mode="HTML")
        except Exception:
            await bot.send_message(ADMIN_ID, result, parse_mode="HTML")
        return

    await callback.answer()


# ============================================================
# --- ADMIN FSM HANDLERS ---
# ============================================================
@dp.message(GameStates.waiting_for_broadcast, F.chat.type == "private")
async def admin_receive_broadcast(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.update_data(broadcast_text=message.text)
    preview = (
        f"📢 <b>Предпросмотр рассылки:</b>\n\n{'─'*28}\n{message.text}\n{'─'*28}\n\n"
        f"Подтвердите отправку всем игрокам."
    )
    await message.answer(preview, reply_markup=get_broadcast_confirm_keyboard(), parse_mode="HTML")


async def resolve_admin_target(message: Message):
    arg = message.text.strip()
    if arg.startswith("@"):
        return await get_user_by_username(arg)
    elif arg.isdigit():
        return await get_user(int(arg))
    return None


@dp.message(GameStates.waiting_for_admin_give_username, F.chat.type == "private")
async def admin_give_username(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    data = await state.get_data()
    target = await resolve_admin_target(message)

    if not target or target['user_id'] == 0:
        await message.answer("❌ Игрок не найден. Попробуйте ещё раз или /cancel")
        return

    if data.get("admin_action") == "find":
        await state.clear()
        name = target['username'] or target['first_name']
        stat = format_user_stat_text(target, name)
        await message.answer(
            stat + f"\n\n🆔 ID: <code>{target['user_id']}</code>",
            reply_markup=get_admin_back_keyboard(), parse_mode="HTML"
        )
        return

    name = target['username'] or target['first_name']
    await state.update_data(target_uid=target['user_id'], target_name=name)
    await state.set_state(GameStates.waiting_for_admin_give_amount)
    await message.answer(
        f"✅ Игрок: <b>{name}</b> | Баланс: <b>{target['doom_balance']}</b> DOOM\n\nСумма для начисления:\n\n/cancel — отмена",
        parse_mode="HTML"
    )


@dp.message(GameStates.waiting_for_admin_give_amount, F.chat.type == "private")
async def admin_give_amount(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    if not message.text.lstrip("-").isdigit():
        await message.answer("❌ Введите целое число.")
        return
    amount = int(message.text.strip())
    data = await state.get_data()
    target_uid, target_name = data['target_uid'], data['target_name']
    await update_balance(target_uid, amount)
    updated = await get_user(target_uid)
    await state.clear()
    await message.answer(
        f"✅ Начислено <b>{amount}</b> DOOM игроку <b>{target_name}</b>\nНовый баланс: <b>{updated['doom_balance']}</b>",
        reply_markup=get_admin_back_keyboard(), parse_mode="HTML"
    )
    try:
        await bot.send_message(target_uid, f"💰 Администратор начислил вам <b>{amount}</b> DOOM! Баланс: <b>{updated['doom_balance']}</b>", parse_mode="HTML")
    except Exception:
        pass


@dp.message(GameStates.waiting_for_admin_take_username, F.chat.type == "private")
async def admin_take_username(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    target = await resolve_admin_target(message)
    if not target or target['user_id'] == 0:
        await message.answer("❌ Игрок не найден. /cancel — отмена")
        return
    name = target['username'] or target['first_name']
    await state.update_data(target_uid=target['user_id'], target_name=name)
    await state.set_state(GameStates.waiting_for_admin_take_amount)
    await message.answer(
        f"✅ Игрок: <b>{name}</b> | Баланс: <b>{target['doom_balance']}</b> DOOM\n\nСумма для снятия:\n\n/cancel — отмена",
        parse_mode="HTML"
    )


@dp.message(GameStates.waiting_for_admin_take_amount, F.chat.type == "private")
async def admin_take_amount(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    if not message.text.lstrip("-").isdigit():
        await message.answer("❌ Введите целое число.")
        return
    amount = int(message.text.strip())
    data = await state.get_data()
    target_uid, target_name = data['target_uid'], data['target_name']
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("UPDATE users SET doom_balance=MAX(0, doom_balance-?) WHERE user_id=?", (amount, target_uid))
        await db.commit()
    updated = await get_user(target_uid)
    await state.clear()
    await message.answer(
        f"✅ Снято <b>{amount}</b> DOOM у <b>{target_name}</b>\nНовый баланс: <b>{updated['doom_balance']}</b>",
        reply_markup=get_admin_back_keyboard(), parse_mode="HTML"
    )


@dp.message(GameStates.waiting_for_admin_reset_user, F.chat.type == "private")
async def admin_reset_user(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    target = await resolve_admin_target(message)
    if not target or target['user_id'] == 0:
        await message.answer("❌ Игрок не найден. /cancel — отмена")
        return
    name = target['username'] or target['first_name']
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("""
            UPDATE users SET doom_balance=500, farm_level=1,
            last_farm_time=NULL, last_big_farm_time=NULL, last_rob_time=NULL,
            last_slot_time=NULL, shield_until=NULL,
            crop_potatoes=0, crop_apples=0, crop_pumpkins=0, crop_watermelons=0, crop_dumik=0
            WHERE user_id=?
        """, (target['user_id'],))
        await db.commit()
    await state.clear()
    await message.answer(
        f"✅ Аккаунт <b>{name}</b> сброшен до начальных значений.",
        reply_markup=get_admin_back_keyboard(), parse_mode="HTML"
    )
    try:
        await bot.send_message(target['user_id'], "⚠️ Ваш аккаунт был сброшен администратором. Начальный баланс: 500 DOOM.", parse_mode="HTML")
    except Exception:
        pass


# ============================================================
# --- МЕНЮ ИГРЫ ---
# ============================================================
async def get_menu_page_data(action: str, user_id: int, first_name: str, chat_id: int = None):
    user = await get_user(user_id)
    if not user:
        return "❌ Зарегистрируйтесь — напишите ферма в чат.", get_back_keyboard()

    fname = first_name.replace("<", "&lt;").replace(">", "&gt;")

    if action == "root":
        return (
            f"🛸 <b>Главное меню DOOM Фермы</b>\n"
            f"Игрок: {fname}\n"
            f"💰 Баланс: <b>{user['doom_balance']}</b> DOOM\n"
            f"🚜 Уровень: <b>{user['farm_level']}/15</b> [x{1 + (user['farm_level'] - 1) * 0.5}]",
            get_main_keyboard()
        )

    elif action == "farmsubmenu":
        return f"🚜 <b>Управление плантацией:</b> {fname}\n\nВыберите тип сбора:", get_farm_submenu_keyboard()

    elif action == "help":
        return get_help_text(), get_back_keyboard()

    elif action == "balance":
        return format_user_stat_text(user, fname), get_back_keyboard()

    elif action == "tasks":
        tasks = await get_or_create_daily_tasks(user_id)
        today = date.today().strftime("%d.%m.%Y")
        text = f"📋 <b>Ежедневные задания на {today}:</b>\n\n"
        for t in tasks:
            status = "✅" if t['completed'] else f"[{t['progress']}/{t['target']}]"
            text += f"{status} {t['description']}\n   💰 Награда: {t['reward']} DOOM\n\n"
        return text, get_back_keyboard()

    elif action == "inventory":
        prices = await get_chat_prices(chat_id) if chat_id else BASE_PRICES
        total_price = calc_crop_value_with_prices(user, prices)

        def price_tag(crop):
            p = prices.get(crop, BASE_PRICES[crop])
            base = BASE_PRICES[crop]
            arrow = " 🔺" if p > base else (" 🔻" if p < base else "")
            return f"{p}{arrow}"

        text = (
            f"🎒 <b>Склад:</b> {fname}\n\n"
            f"🥔 Картошка: {user['crop_potatoes']} шт. ({price_tag('potatoes')} DOOM)\n"
            f"🍎 Яблоки: {user['crop_apples']} шт. ({price_tag('apples')} DOOM)\n"
            f"🎃 Тыквы: {user['crop_pumpkins']} шт. ({price_tag('pumpkins')} DOOM)\n"
            f"🍉 Арбузы: {user['crop_watermelons']} шт. ({price_tag('watermelons')} DOOM)\n"
            f"🌀 Думик: {user['crop_dumik']} шт. ({price_tag('dumik')} DOOM)\n\n"
            f"📈 Рыночная стоимость: <b>{total_price}</b> DOOM"
        )
        return text, get_inventory_keyboard()

    elif action == "upgrade":
        lvl = user['farm_level']
        if lvl >= 15:
            return f"⚡️ Максимальный уровень достигнут! Множитель: x8.0", get_back_keyboard()
        cost = 600 * (2 ** (lvl - 1))
        cur_mul = 1 + (lvl - 1) * 0.5
        nxt_mul = cur_mul + 0.5
        text = (
            f"📈 <b>Апгрейд фермы</b> ({lvl}/15)\n\n"
            f"• Текущий множитель: <b>x{cur_mul}</b>\n"
            f"• Следующий: <b>x{nxt_mul}</b>\n"
            f"⚠️ На 5 лвл открывается Тыква, на 10 — Арбуз!\n\n"
            f"💰 Стоимость: <b>{cost}</b> DOOM\nВаш баланс: <b>{user['doom_balance']}</b> DOOM"
        )
        kb = InlineKeyboardBuilder()
        kb.row(InlineKeyboardButton(text="⚡️ Прокачать", callback_data="action_buy_upgrade"))
        kb.row(InlineKeyboardButton(text="« Назад", callback_data="main_root"))
        return text, kb.as_markup()

    elif action == "top_chat":
        if not chat_id or chat_id > 0:
            return "❌ Топ чата доступен только в группах.", get_back_keyboard()
        async with aiosqlite.connect(DB_NAME) as db:
            async with db.execute("""
                SELECT u.user_id, u.username, u.first_name, u.doom_balance, u.farm_level
                FROM users u
                INNER JOIN chat_members cm ON u.user_id = cm.user_id
                WHERE cm.chat_id = ? AND u.user_id != 0
                ORDER BY u.doom_balance DESC LIMIT 10
            """, (chat_id,)) as cursor:
                rows = await cursor.fetchall()
        text = "🏆 <b>ТОП-10 ЭТОГО ЧАТА</b>\n\n"
        for i, (uid, uname, fname, bal, lvl) in enumerate(rows, 1):
            mention = f'<a href="https://t.me/{uname.replace("@","")}">{uname}</a>' if uname else f'<a href="tg://user?id={uid}">{fname}</a>'
            text += f"{i}. {mention} — <b>{bal:,}</b> DOOM [Фм.{lvl}]\n"
        return text, get_back_keyboard()

    elif action == "top_global":
        async with aiosqlite.connect(DB_NAME) as db:
            async with db.execute("""
                SELECT user_id, username, first_name, doom_balance, farm_level
                FROM users WHERE user_id != 0
                ORDER BY doom_balance DESC LIMIT 10
            """) as cursor:
                rows = await cursor.fetchall()
        text = "🌍 <b>ГЛОБАЛЬНЫЙ ТОП-10</b>\n\n"
        for i, (uid, uname, fname, bal, lvl) in enumerate(rows, 1):
            mention = f'<a href="https://t.me/{uname.replace("@","")}">{uname}</a>' if uname else f'<a href="tg://user?id={uid}">{fname}</a>'
            text += f"{i}. {mention} — <b>{bal:,}</b> DOOM [Фм.{lvl}]\n"
        return text, get_back_keyboard()

    return "Страница не найдена.", get_back_keyboard()


@dp.callback_query(F.data.startswith("main_"))
async def main_menu_callbacks(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    action = callback.data.removeprefix("main_")
    uid = callback.from_user.id
    chat_id = callback.message.chat.id if callback.message else None
    await register_user_chat(uid, callback.from_user.username, callback.from_user.first_name,
                             chat_id, callback.message.chat.title if callback.message else None)

    text, markup = await get_menu_page_data(action, uid, callback.from_user.first_name, chat_id)
    try:
        await callback.message.edit_text(text, reply_markup=markup, parse_mode="HTML", disable_web_page_preview=True)
    except Exception:
        await callback.message.answer(text, reply_markup=markup, parse_mode="HTML", disable_web_page_preview=True)
    await callback.answer()


@dp.callback_query(F.data == "open_wallet")
async def open_wallet_callback(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    uid = callback.from_user.id
    await register_user_chat(uid, callback.from_user.username, callback.from_user.first_name)
    text, markup = await get_menu_page_data("balance", uid, callback.from_user.first_name)
    try:
        await callback.message.edit_text(text, reply_markup=markup, parse_mode="HTML", disable_web_page_preview=True)
    except Exception:
        await callback.message.answer(text, reply_markup=markup, parse_mode="HTML", disable_web_page_preview=True)
    await callback.answer()


# ============================================================
# --- ЛОТЕРЕЯ CALLBACK ---
# ============================================================
@dp.callback_query(F.data.startswith("lottery_buy_"))
async def lottery_buy_callback(callback: CallbackQuery):
    uid = callback.from_user.id
    chat_id = int(callback.data.split("_")[2])
    success, msg = await buy_lottery_ticket(uid, chat_id)
    await callback.answer(msg if not success else "🎟 Билет куплен!", show_alert=not success)
    if success:
        try:
            await callback.message.edit_text(msg, reply_markup=get_lottery_keyboard(chat_id), parse_mode="HTML")
        except Exception:
            await callback.message.answer(msg, reply_markup=get_lottery_keyboard(chat_id), parse_mode="HTML")


# ============================================================
# --- СБОР УРОЖАЯ ---
# ============================================================
@dp.callback_query(F.data.startswith("farm_action_"))
async def farm_actions_callback(callback: CallbackQuery):
    mode = callback.data.split("_")[2]
    uid = callback.from_user.id
    fname = callback.from_user.first_name
    user = await get_user(uid)
    if not user:
        return

    now = datetime.now()
    if mode == "normal":
        if user['last_farm_time'] and now < datetime.fromisoformat(user['last_farm_time']) + timedelta(minutes=60):
            rem = (datetime.fromisoformat(user['last_farm_time']) + timedelta(minutes=60)) - now
            kb = InlineKeyboardBuilder()
            kb.row(InlineKeyboardButton(text="⚡️ Пропустить за 5 🌟", callback_data="skip_farm_normal"))
            kb.row(InlineKeyboardButton(text="« Назад", callback_data="main_farmsubmenu"))
            await callback.message.edit_text(
                f"⏳ Кулдаун: {int(rem.total_seconds() // 60)} мин.\nПропустить за 5 Telegram Stars!",
                reply_markup=kb.as_markup()
            )
            await callback.answer()
            return
        await run_harvest_logic(callback.message, uid, fname, user['farm_level'], is_big=False)

    elif mode == "big":
        if user['last_big_farm_time'] and now < datetime.fromisoformat(user['last_big_farm_time']) + timedelta(hours=6):
            rem = (datetime.fromisoformat(user['last_big_farm_time']) + timedelta(hours=6)) - now
            kb = InlineKeyboardBuilder()
            kb.row(InlineKeyboardButton(text="⚡️ Пропустить за 50 🌟", callback_data="skip_farm_big"))
            kb.row(InlineKeyboardButton(text="« Назад", callback_data="main_farmsubmenu"))
            await callback.message.edit_text(
                f"⏳ Кулдаун: {int(rem.total_seconds()//3600)} ч. {int((rem.total_seconds()%3600)//60)} мин.\n"
                f"Пропустить за 50 Telegram Stars!",
                reply_markup=kb.as_markup()
            )
            await callback.answer()
            return
        await run_harvest_logic(callback.message, uid, fname, user['farm_level'], is_big=True)

    await callback.answer()


async def run_harvest_logic(message: Message, uid: int, fname: str, lvl: int, is_big: bool):
    now = datetime.now()
    mode_mul = 5 if is_big else 1
    lvl_mul = 1 + (lvl - 1) * 0.5
    total_mul = lvl_mul * mode_mul

    potatoes = int(random.randint(3, 6) * total_mul)
    apples = int(random.randint(1, 4) * total_mul)
    pumpkins = int(random.randint(1, 2) * total_mul) if lvl >= 5 else 0
    watermelons = int(random.randint(1, 2) * total_mul) if lvl >= 10 else 0

    roll = random.uniform(0, 100)
    dumik = 0
    if is_big:
        dumik = 2 if roll <= 2.0 else (1 if roll <= 12.0 else 0)
    else:
        dumik = 2 if roll <= 1.0 else (1 if roll <= 6.0 else 0)

    field = "last_big_farm_time" if is_big else "last_farm_time"
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(f"""
            UPDATE users SET
                crop_potatoes=crop_potatoes+?, crop_apples=crop_apples+?,
                crop_pumpkins=crop_pumpkins+?, crop_watermelons=crop_watermelons+?,
                crop_dumik=crop_dumik+?, {field}=?
            WHERE user_id=?
        """, (potatoes, apples, pumpkins, watermelons, dumik, now.isoformat(), uid))
        await db.commit()

    # Прогресс заданий
    task_type = "farm_big" if is_big else "farm_normal"
    reward = await progress_task(uid, task_type)

    prefix = "🧺 БОЛЬШОЙ СБОР" if is_big else "🌾 ОБЫЧНЫЙ СБОР"
    reward_text = (
        f"🥔 +{potatoes} Картофеля (x{lvl_mul})\n"
        f"🍎 +{apples} Яблок"
    )
    if pumpkins > 0:
        reward_text += f"\n🎃 +{pumpkins} Тыкв"
    if watermelons > 0:
        reward_text += f"\n🍉 +{watermelons} Арбузов"
    if dumik > 0:
        reward_text += f"\n\n🌀 РЕДКАЯ НАХОДКА! +{dumik} Думик!"
    if reward > 0:
        reward_text += f"\n\n📋 <b>Задание выполнено! +{reward} DOOM</b>"

    safe = fname.replace("<", "&lt;").replace(">", "&gt;")
    await message.answer(
        f"🚜 <b>{safe}</b> — {prefix}!\nУровень: {lvl}\n\n{reward_text}",
        reply_markup=get_back_keyboard(), parse_mode="HTML"
    )


# ============================================================
# --- СКИПЫ ЗА ЗВЁЗДЫ ---
# ============================================================
@dp.callback_query(F.data.startswith("skip_farm_"))
async def skip_farm_callback(callback: CallbackQuery):
    mode = callback.data.split("_")[2]
    stars = 50 if mode == "big" else 5
    await callback.message.answer_invoice(
        title="Сброс таймера фермы",
        description=f"Сброс кулдауна ({mode})",
        prices=[LabeledPrice(label="Пропуск", amount=stars)],
        provider_token="", currency="XTR",
        payload=f"skip_{mode}_{callback.from_user.id}"
    )
    await callback.answer()


@dp.message(F.successful_payment, F.successful_payment.invoice_payload.startswith("skip_"))
async def skip_payment_success(message: Message):
    try:
        parts = message.successful_payment.invoice_payload.split("_")
        mode, uid = parts[1], int(parts[2])
    except (IndexError, ValueError):
        return
    user = await get_user(uid)
    if not user:
        return
    field = "last_big_farm_time" if mode == "big" else "last_farm_time"
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(f"UPDATE users SET {field}=NULL WHERE user_id=?", (uid,))
        await db.commit()
    await increment_sys_stat("total_stars_deposited", 50 if mode == "big" else 5)
    await message.answer("⚡️ Кулдаун сброшен!")
    await run_harvest_logic(message, uid, user['first_name'], user['farm_level'], is_big=(mode == "big"))


# ============================================================
# --- КАЗИНО СЛОТЫ ---
# ============================================================
@dp.callback_query(F.data == "slot_menu_open")
async def slot_menu_open_callback(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    bet = data.get("current_bet", 100)
    await callback.message.edit_text(
        "🎰 <b>Казино Слот-Машина</b>\n\nУправляйте ставкой кнопками ниже.",
        reply_markup=get_slot_keyboard(bet), parse_mode="HTML"
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("bet_change_"))
async def bet_change_callback(callback: CallbackQuery, state: FSMContext):
    change = int(callback.data.split("_")[2])
    data = await state.get_data()
    new_bet = max(10, data.get("current_bet", 100) + change)
    if new_bet < 10:
        await callback.answer("❌ Минимум 10 DOOM!", show_alert=True)
        return
    await state.update_data(current_bet=new_bet)
    try:
        await callback.message.edit_reply_markup(reply_markup=get_slot_keyboard(new_bet))
    except Exception:
        pass
    await callback.answer(f"Ставка: {new_bet} DOOM")


@dp.callback_query(F.data == "slot_action_spin")
async def slot_action_spin_callback(callback: CallbackQuery, state: FSMContext):
    uid = callback.from_user.id
    user = await get_user(uid)
    if not user:
        return
    is_cd, mins, secs = check_slot_cooldown(user['last_slot_time'])
    if is_cd:
        await callback.answer(f"⏳ Подождите ещё {mins} мин. {secs} сек.", show_alert=True)
        return
    bet = (await state.get_data()).get("current_bet", 100)
    if user['doom_balance'] < bet:
        await callback.answer(f"❌ Не хватает {bet} DOOM!", show_alert=True)
        return
    await callback.answer("🎰 Крутим!")
    await run_slot_machine(callback.message, callback.from_user, bet)


async def run_slot_machine(message: Message, from_user, bet: int):
    now = datetime.now()
    async with aiosqlite.connect(DB_NAME) as db:
        cursor = await db.execute(
            "UPDATE users SET doom_balance=doom_balance-?, last_slot_time=? WHERE user_id=? AND doom_balance>=?",
            (bet, now.isoformat(), from_user.id, bet)
        )
        await db.commit()
        if cursor.rowcount == 0:
            await message.answer("❌ Недостаточно средств!")
            return

    await increment_sys_stat("total_spins")
    dice_msg = await message.answer_dice(emoji="🎰")
    await asyncio.sleep(2.2)

    r1, r2, r3 = decode_slot_value(dice_msg.dice.value)
    multiplier, comb = 0.0, "Ничего не выпало"

    if r1==3 and r2==3 and r3==3:   multiplier, comb = 10.0, "🎰 ТРИ СЕМЁРКИ — JACKPOT!"
    elif r1==r2==r3 and r1 in(1,2): multiplier, comb = 7.0,  "🎉 Три в ряд!"
    elif r1==0 and r2==0 and r3==0: multiplier, comb = 1.5,  "🔥 Три BAR!"
    elif r1==3 and r2==3:           multiplier, comb = 3.0,  "✨ Две семёрки (1 и 2)"
    elif r1==r2 and r1 in(1,2):     multiplier, comb = 2.0,  "✨ Два совпадения"
    elif r1==0 and r2==0:           multiplier, comb = 1.5,  "✨ BAR на 1 и 2"
    elif r1==0 and r2==3:           multiplier, comb = 1.0,  "🪙 BAR + Семёрка (Возврат)"

    name = from_user.first_name.replace("<","&lt;").replace(">","&gt;")
    if multiplier > 0:
        win = int(bet * multiplier)
        await update_balance(from_user.id, win)
        text = (
            f"🎰 <b>Результат</b> | {name}\n\n"
            f"🎁 {comb}\n✖️ x{multiplier}\n💰 +<b>{win}</b> DOOM!"
        )
        # Прогресс задания earn_doom
        await progress_task(from_user.id, "earn_doom", win)
    else:
        text = f"🎰 <b>Результат</b> | {name}\n\n💸 Удача улыбнется в следующий раз!"

    # Прогресс задания slot_spin
    await progress_task(from_user.id, "slot_spin")
    await message.answer(text, reply_markup=get_slot_end_keyboard(bet), parse_mode="HTML")


# ============================================================
# --- АПГРЕЙД ---
# ============================================================
@dp.callback_query(F.data == "action_buy_upgrade")
async def action_buy_upgrade_callback(callback: CallbackQuery):
    uid = callback.from_user.id
    user = await get_user(uid)
    if not user or user['farm_level'] >= 15:
        return
    cost = 600 * (2 ** (user['farm_level'] - 1))
    if user['doom_balance'] < cost:
        await callback.answer("❌ Не хватает DOOM!", show_alert=True)
        return
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            "UPDATE users SET doom_balance=doom_balance-?, farm_level=farm_level+1 WHERE user_id=?",
            (cost, uid)
        )
        await db.commit()
    await callback.answer("📈 Ферма улучшена!")
    # Прогресс задания upgrade_farm
    reward = await progress_task(uid, "upgrade_farm")
    text, markup = await get_menu_page_data("upgrade", uid, callback.from_user.first_name)
    if reward > 0:
        text += f"\n\n📋 <b>Задание выполнено! +{reward} DOOM</b>"
    try:
        await callback.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    except Exception:
        pass


# ============================================================
# --- ПРОДАЖА УРОЖАЯ ---
# ============================================================
@dp.callback_query(F.data == "crop_sell_all")
async def action_sell_crops_callback(callback: CallbackQuery):
    uid = callback.from_user.id
    user = await get_user(uid)
    if not user:
        return

    chat_id = callback.message.chat.id if callback.message else None
    prices = await get_chat_prices(chat_id) if chat_id else BASE_PRICES
    total = calc_crop_value_with_prices(user, prices)

    if total <= 0:
        await callback.answer("📭 Склад пуст!", show_alert=True)
        return

    sold = {
        "potatoes": user['crop_potatoes'],
        "apples": user['crop_apples'],
        "pumpkins": user['crop_pumpkins'],
        "watermelons": user['crop_watermelons'],
        "dumik": user['crop_dumik'],
    }

    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("""
            UPDATE users SET doom_balance=doom_balance+?,
            crop_potatoes=0, crop_apples=0, crop_pumpkins=0, crop_watermelons=0, crop_dumik=0
            WHERE user_id=?
        """, (total, uid))
        await db.commit()

    # Обновляем динамические цены
    if chat_id and chat_id < 0:
        await update_market_prices(chat_id, sold)

    # Прогресс заданий
    await progress_task(uid, "sell_crops", total)
    await progress_task(uid, "earn_doom", total)

    await callback.answer(f"💰 Продано на {total} DOOM!", show_alert=True)
    text, markup = await get_menu_page_data("inventory", uid, callback.from_user.first_name, chat_id)
    try:
        await callback.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    except Exception:
        pass


# ============================================================
# --- ТЕКСТОВЫЕ КОМАНДЫ ---
# ============================================================
@dp.message(F.text)
async def global_text_handler(message: Message, state: FSMContext):
    if message.from_user.is_bot:
        return

    chat_id = message.chat.id
    chat_title = message.chat.title
    await register_user_chat(
        message.from_user.id, message.from_user.username,
        message.from_user.first_name, chat_id, chat_title
    )

    cmd = message.text.strip().lower().split()[0]
    parts = message.text.strip().lower().split()

    # Статистика игрока
    if cmd in ["стата", "статистика", "баланс", "склад", "stat", "s", "balance"]:
        target = None
        if message.reply_to_message:
            target = await get_user(message.reply_to_message.from_user.id)
        elif len(parts) > 1:
            arg = parts[1]
            target = await get_user_by_username(arg) if arg.startswith("@") else (await get_user(int(arg)) if arg.isdigit() else None)
        else:
            target = await get_user(message.from_user.id)

        if not target or target['user_id'] == 0:
            await message.reply("❌ Игрок не найден.")
            return
        name = target['username'] or target['first_name']
        await message.reply(format_user_stat_text(target, name), parse_mode="HTML")
        return

    # Главное меню
    if cmd in ["ферма", "меню", "фарма", "farm", "menu", "f", "m"]:
        user = await get_user(message.from_user.id)
        bal = user['doom_balance'] if user else 0
        lvl = user['farm_level'] if user else 1
        await message.reply(
            f"🛸 <b>DOOM Ферма</b> | {message.from_user.first_name}\n"
            f"💰 Баланс: <b>{bal}</b> DOOM | 🚜 Лвл: <b>{lvl}</b>",
            reply_markup=get_main_keyboard(), parse_mode="HTML"
        )
        return

    # Справка
    if cmd in ["помощь", "help", "правила"]:
        await message.reply(get_help_text(), reply_markup=get_main_keyboard(), parse_mode="HTML")
        return

    # Лотерея
    if cmd in ["лотерея", "лото", "lottery"]:
        if message.chat.type not in ["group", "supergroup"]:
            await message.reply("❌ Лотерея доступна только в группах!")
            return
        today = date.today().isoformat()
        async with aiosqlite.connect(DB_NAME) as db:
            async with db.execute(
                "SELECT COUNT(DISTINCT user_id), SUM(tickets) FROM lottery WHERE chat_id=? AND lottery_date=?",
                (chat_id, today)
            ) as cursor:
                row = await cursor.fetchone()
        players = row[0] or 0
        bank = (row[1] or 0) * 500
        await message.reply(
            f"🎟 <b>Лотерея DOOM</b>\n\n"
            f"💰 Билет стоит: <b>500 DOOM</b>\n"
            f"👥 Участников сегодня: <b>{players}</b>\n"
            f"🏦 Банк: <b>{bank}</b> DOOM\n"
            f"⏰ Розыгрыш в 20:00 МСК\n\n"
            f"Победитель получает весь банк!",
            reply_markup=get_lottery_keyboard(chat_id), parse_mode="HTML"
        )
        return

    # Слоты через текст
    if cmd in ["слот", "спин", "slot", "spin"]:
        user = await get_user(message.from_user.id)
        if not user:
            return
        is_cd, mins, secs = check_slot_cooldown(user['last_slot_time'])
        if is_cd:
            await message.reply(f"⏳ Подождите ещё {mins} мин. {secs} сек.")
            return
        try:
            bet = int(parts[1])
            if bet < 10:
                raise ValueError
        except (IndexError, ValueError):
            await message.reply("❌ Укажите ставку! Пример: слот 100")
            return
        if user['doom_balance'] < bet:
            await message.reply("❌ Недостаточно DOOM.")
            return
        await run_slot_machine(message, message.from_user, bet)
        return

    # Задания
    if cmd in ["задания", "задачи", "tasks"]:
        user = await get_user(message.from_user.id)
        if not user:
            return
        tasks = await get_or_create_daily_tasks(message.from_user.id)
        today = date.today().strftime("%d.%m.%Y")
        text = f"📋 <b>Задания на {today}:</b>\n\n"
        for t in tasks:
            status = "✅" if t['completed'] else f"[{t['progress']}/{t['target']}]"
            text += f"{status} {t['description']}\n   💰 {t['reward']} DOOM\n\n"
        await message.reply(text, parse_mode="HTML")
        return

    # Грабёж
    if cmd in ["грабить", "ограбить", "г", "rob"]:
        if message.chat.type not in ["group", "supergroup"]:
            await message.reply("❌ Грабёж только в группах!")
            return
        if not message.reply_to_message or message.reply_to_message.from_user.is_bot:
            await message.reply("❌ Ответьте на сообщение цели.")
            return

        att_id = message.from_user.id
        vic_id = message.reply_to_message.from_user.id
        if att_id == vic_id:
            return

        att, vic = await get_user(att_id), await get_user(vic_id)
        if not att or not vic:
            return

        now = datetime.now()
        if att['last_rob_time'] and datetime.fromisoformat(att['last_rob_time']) + timedelta(hours=8) > now:
            rem = (datetime.fromisoformat(att['last_rob_time']) + timedelta(hours=8)) - now
            await message.reply(f"⏳ КД: {int(rem.total_seconds()//3600)} ч. {int((rem.total_seconds()%3600)//60)} мин.")
            return

        if vic['shield_until'] and datetime.fromisoformat(vic['shield_until']) > now:
            await message.reply("🛡 У цели активен щит!")
            return

        if vic['doom_balance'] <= 0:
            await message.reply("❌ У цели нет DOOM.")
            return

        if vic['doom_balance'] < att['doom_balance'] * 0.5 or vic['doom_balance'] > att['doom_balance'] * 1.5:
            await message.reply("❌ Разница баланса больше 50%!")
            return

        await message.answer_invoice(
            title="Оплата налёта 🥷",
            description=f"Набег на {message.reply_to_message.from_user.first_name}",
            prices=[LabeledPrice(label="Грабёж", amount=10)],
            provider_token="", currency="XTR",
            payload=f"rob_{att_id}_{vic_id}"
        )
        return


# ============================================================
# --- ОПЛАТА ГРАБЕЖА ---
# ============================================================
@dp.message(F.successful_payment, F.successful_payment.invoice_payload.startswith("rob_"))
async def rob_payment_success(message: Message):
    try:
        _, att_id, vic_id = message.successful_payment.invoice_payload.split("_")
        att_id, vic_id = int(att_id), int(vic_id)
    except (ValueError, AttributeError):
        return

    att, vic = await get_user(att_id), await get_user(vic_id)
    if not att or not vic:
        return

    await increment_sys_stat("total_robs")
    await increment_sys_stat("total_stars_deposited", 10)

    now = datetime.now()
    vic_name = vic['username'] or vic['first_name']

    if random.random() < 0.40:
        percent = random.randint(10, 30)
        stolen = int(vic['doom_balance'] * percent / 100) or 1
        async with aiosqlite.connect(DB_NAME) as db:
            await db.execute("UPDATE users SET doom_balance=MAX(0, doom_balance-?) WHERE user_id=?", (stolen, vic_id))
            await db.execute("UPDATE users SET doom_balance=doom_balance+?, last_rob_time=? WHERE user_id=?", (stolen, now.isoformat(), att_id))
            await db.commit()
        await message.answer(
            f"🥷 <b>Успешный налёт!</b>\nОграблен {vic_name} на <b>{stolen}</b> DOOM!\nКД: 8 часов.",
            parse_mode="HTML"
        )
        await progress_task(att_id, "earn_doom", stolen)
    else:
        penalty = int(att['doom_balance'] * 0.10) or 10
        async with aiosqlite.connect(DB_NAME) as db:
            await db.execute("UPDATE users SET doom_balance=MAX(0, doom_balance-?), last_rob_time=? WHERE user_id=?", (penalty, now.isoformat(), att_id))
            await db.execute("UPDATE users SET doom_balance=doom_balance+? WHERE user_id=0", (penalty,))
            await db.commit()
        await message.answer(
            f"🚓 <b>Провал!</b> Полиция поймала вас.\nШтраф: <b>{penalty}</b> DOOM в казну.\nКД: 8 часов.",
            parse_mode="HTML"
        )


# ============================================================
# --- PRE-CHECKOUT ---
# ============================================================
@dp.pre_checkout_query()
async def process_pre_checkout_query(pre_checkout_query: PreCheckoutQuery):
    await bot.answer_pre_checkout_query(pre_checkout_query.id, ok=True)


# ============================================================
# --- ЗАПУСК ---
# ============================================================
async def main():
    await init_db()

    # Планировщик задач
    scheduler.add_job(run_lottery_draw, "cron", hour=20, minute=0, timezone=MOSCOW_TZ)
    scheduler.add_job(reset_market_prices, "interval", hours=2)
    scheduler.start()

    print("✅ Бот DOOM FERMA запущен!")
    print(f"   Лотерея: розыгрыш в 20:00 МСК")
    print(f"   Цены: пересчёт каждые 2 часа")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())