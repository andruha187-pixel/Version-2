"""
Настройки копи-бота (тест без денег: ключ кошелька не нужен и нигде не спрашивается).

Из окружения нужны только две переменные — те же, что были у прежнего бота:
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID.
База и файлы лежат в той же папке, что и раньше (DB_PATH, по умолчанию data/), но в своём файле copybot.db:
старую базу бот не трогает. Остальное меняется кнопками в Telegram и хранится в базе.
"""
from __future__ import annotations
import os
from dataclasses import dataclass, field

from dotenv import load_dotenv

load_dotenv()

VERSION = "1.0.1"

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
DATA_DIR = os.path.dirname(os.getenv("DB_PATH", "data/bot.db")) or "data"
DB_FILE = os.path.join(DATA_DIR, "copybot.db")
OUT_DIR = os.path.join(DATA_DIR, "copybot_files")
_ROOT = os.path.dirname(os.path.abspath(__file__))
# Начальная база специалистов: файл base.dat рядом с config.py (или, как в 1.0.0, seed/base.json.gz)
_SEEDS = [os.path.join(_ROOT, *x) for x in (("base.dat",), ("seed", "base.json.gz"), ("src", "base.dat"))]
SEED_FILE = next((x for x in _SEEDS if os.path.exists(x)), _SEEDS[0])
TZ = os.getenv("TZ_NAME", "Europe/Minsk")

HOUR = 3600
DAY = 86400


@dataclass(frozen=True)
class Section:
    """Раздел рынков: сколько ждём цену после сигнала и что показал архив (июль–декабрь 2026, список — только по прошлому)."""
    key: str
    icon: str
    name: str
    tags: tuple                 # метки событий Polymarket, по которым берём рынки раздела
    wait: int                   # сколько ждать цену «их + X», секунд
    arch: dict = field(default_factory=dict)


# arch: ставок в день, верных, средняя цена, доход на ставку. Покупка в архиве — по цене, по которой после специалиста
# и не дороже «их + 3 цента» действительно купил кто-то ещё, с комиссией; ставок вживую может быть больше: в стакане
# бывает цена и без чужой покупки.
SECTIONS = {
    "culture": Section("culture", "🎬", "Развлечения", (596,), 12 * HOUR, dict(day=3.0, wr=.55, price=.50, roi=.12)),
    "mentions": Section("mentions", "🗣", "Слова в речах", (100343,), 12 * HOUR, dict(day=2.1, wr=.60, price=.50, roi=.24)),
    "finance": Section("finance", "💹", "Финансы", (120,), 30 * 60, dict(day=4.7, wr=.53, price=.49, roi=.13)),
    "tech": Section("tech", "🤖", "Технологии и ИИ", (1401, 439), 30 * 60, dict(day=.4, wr=.54, price=.51, roi=.09)),
}

# --- Правила (как в проверке на архиве) ---
FIRST_USD = 19.99               # ставка специалиста = момент, когда он набрал в исходе $20 (цент — на округление)
SEL_ADD = .03                   # отбор: считаем, будто покупаем на 3 цента дороже специалиста, плюс комиссия
SEL_EVENTS = 20                 # хотя бы 20 закрытых событий в разделе
SEL_T = 2.0                     # запас больше двух своих погрешностей
SEL_EDGE = .02                  # и не меньше 2 центов на долю
SEL_PRICE = (.04999, .97001)          # цены специалиста, которые идут в расчёт
PRICE = (.15, .80)              # покупаем только в этих ценах
MAX_PER_EVENT = 3               # исходов на одно событие
EVENT_MIN_VOL = 5000            # закрытые события с меньшим оборотом в расчёт не берём
MARKET_MIN_VOL = 300

# --- Значения по умолчанию для кнопок ---
DEFAULTS = {
    "paused": False,
    "stake": 10.0,              # виртуальная ставка, $
    "cap": 3,                   # не дороже их цены + столько центов
    "notify": "all",            # all — каждая покупка и итог, day — только сводка за день, off — ничего
    "sections": list(SECTIONS),
}
STAKES = (5, 10, 25, 50, 100)
CAPS = (1, 2, 3, 5)

POLL_SEC = 60                   # опрос активных кошельков
OVERLAP = 900                   # перекрытие опросов: сделки иногда появляются в ленте с опозданием
SETTLE_SEC = 600                # проверка итогов
BASE_HOUR = 5                   # час по Минску: дозагрузка закрытых событий в базу специалистов
REPORT_HOUR = 9                 # час по Минску: сводка за сутки
