"""
Telegram: меню копи-бота и уведомления.
  Главный экран — работает ли, итог, открытые ставки, итог по разделам.
  📊 Статистика · 📂 Открытые · 📜 Последние · 👥 Кошельки · ⚙️ Настройки · 📤 Файлы · ⏸ Пауза
Управлять может только чат из TELEGRAM_CHAT_ID. Настройки хранятся в базе.
"""
from __future__ import annotations
import asyncio
import datetime as dt
import html
import logging
import os
import re
import time
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton as Btn, InlineKeyboardMarkup, LinkPreviewOptions, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

import config
from config import SECTIONS, VERSION
from src import reporting, specialists, stats, storage as S
from src.sections import sec_name

log = logging.getLogger("telegram")

LIMIT = 4096
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
_app: Application | None = None
_wait: dict = {"kind": None}             # ждём число сообщением
BOT: dict = {"watcher": None, "engine": None, "api": None, "update": None}      # заполняет main
BACK = Btn("◀️ Назад", callback_data="m")
NOTIFY = {"all": "каждая покупка и итог", "day": "только сводка за день", "off": "ничего"}
_tz = ZoneInfo(config.TZ)
_tasks: set = set()


# ------------------------------------------------------------------ мелочи ---

def esc(s) -> str:
    return html.escape(str(s or ""), quote=False)


def money(v: float, sign: bool = False) -> str:
    a = f"{abs(v):,.0f}".replace(",", " ") if abs(v) >= 1000 else f"{abs(v):.2f}"
    s = "−" if v < -.004 else "+" if sign and v > .004 else ""
    return f"{s}${a}"


def pct(v: float, sign: bool = True) -> str:
    s = "−" if v < -.0005 else "+" if sign and v > .0005 else ""
    return f"{s}{abs(v) * 100:.{0 if abs(v) >= .0995 else 1}f}%"


def bets_word(n: int) -> str:
    return plural(n, "ставка", "ставки", "ставок")


def plural(n: int, a: str, b: str, c: str) -> str:
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return a
    return b if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14) else c


def low(s: str) -> str:
    """Первая буква строчная: «Технологии и ИИ» -> «технологии и ИИ»."""
    return s[:1].lower() + s[1:]


def ago(sec: float) -> str:
    sec = max(0, int(sec))
    if sec < 90:
        return f"{sec} с"
    if sec < 5400:
        return f"{round(sec / 60)} мин"
    return f"{round(sec / 3600)} ч" if sec < 172800 else f"{round(sec / 86400)} дн"


def when(ts: float, date: bool = True) -> str:
    return dt.datetime.fromtimestamp(ts, _tz).strftime("%d.%m %H:%M" if date else "%H:%M")


def person(w: str) -> str:
    return f'<a href="https://polymarket.com/profile/{w}">{esc(S.name_of(w))}</a>'


def event_link(b) -> str:
    t = b["title"] if len(b["title"]) <= 70 else b["title"][:68] + "…"
    return f'<a href="https://polymarket.com/event/{b["slug"]}">{esc(t)}</a>' + (f" — {esc(b['item'][:60])}" if b["item"] else "")


def fit(text: str) -> str:
    """Телеграм не примет длиннее 4096: режем по целым строкам, чтобы не порвать ссылку."""
    if len(text) <= LIMIT:
        return text
    out = []
    for line in text.split("\n"):
        if sum(len(x) + 1 for x in out) + len(line) > LIMIT - 4:
            break
        out.append(line)
    return "\n".join(out) + "\n…"


def menu(*rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([list(r) for r in rows if r])


def result_line(s: dict, archive: dict | None = None) -> str:
    if not s["n"]:
        return "закрытых ставок пока нет"
    e = f" ±{s['err'] * 100:.0f}" if s["err"] is not None else ""
    return (f"{money(s['pnl'], True)} · {s['n']} {bets_word(s['n'])}, верных {s['wins'] / s['n']:.0%} при средней цене {s['price']:.2f} · "
            f"{pct(s['roi'])}{e} на ставку")


# ------------------------------------------------------------------ экраны ---

def state_line(now: float) -> str:
    w = BOT["watcher"]
    n = len(specialists.active())
    pause = "⏸ Пауза: новых покупок нет"
    if w is None or w.progress or not w.last_ok:
        x = "запускаюсь" if w is None else w.progress or f"первый опрос, кошельков {n}"
        return (pause + " · " if S.get("paused") else "") + "⏳ " + x
    late = now - w.last_ok
    head = pause if S.get("paused") else "▶️ Работает"
    if late > 900:
        return f"⚠️ нет связи с Polymarket {ago(late)}: {esc(BOT['api'].last_err)}"
    return f"{head} · слежу за {n} {'кошельком' if n % 10 == 1 and n % 100 != 11 else 'кошельками'}, проверка {ago(late)} назад"


def main_text(now: float | None = None) -> str:
    now = now or time.time()
    done, op = stats.closed(), stats.opened()
    s = stats.summary(done)
    lines = [f"👥 <b>Копи-бот</b> v{VERSION} · 🧪 тест, без денег", state_line(now), "", f"💰 {result_line(s)}"]
    cost, val = sum(stats.paid(b) for b in op), sum(stats.value(b) for b in op)
    wait = S.one("SELECT count(*) c FROM signals WHERE status='wait'")["c"]
    lines.append(f"📂 Открыто: {len(op)}" + (f" на {money(cost)}, сейчас стоят {money(val)}" if op else "") + (f" · ждём цену: {wait}" if wait else ""))
    lines.append("")
    on = S.get("sections")
    for k, x in SECTIONS.items():
        d = [b for b in done if b["sec"] == k]
        o = sum(1 for b in op if b["sec"] == k)
        r = stats.summary(d)
        if k not in on:
            lines.append(f"{x.icon} {x.name}: выключено" + (f", открыто {o}" if o else ""))
            continue
        lines.append(f"{x.icon} {x.name}: " + (f"{money(r['pnl'], True)} ({r['n']} {bets_word(r['n'])}, {pct(r['roi'])})" if d else "итогов ещё нет") +
                     (f", открыто {o}" if o else ""))
    return "\n".join(lines)


def main_markup() -> InlineKeyboardMarkup:
    p = S.get("paused")
    return menu([Btn("📊 Статистика", callback_data="st"), Btn("📂 Открытые", callback_data="op")],
                [Btn("📜 Последние", callback_data="hi"), Btn("👥 Кошельки", callback_data="wl")],
                [Btn("⚙️ Настройки", callback_data="se"), Btn("📤 Файлы", callback_data="fi")],
                [Btn("▶️ Продолжить" if p else "⏸ Пауза", callback_data="pa"), Btn("🔄 Обновить", callback_data="m")])


def stats_text(now: float | None = None) -> str:
    now = now or time.time()
    done = stats.closed()
    days = stats.test_days(now)
    lines = ["📊 <b>Статистика</b>" + (f" · тест идёт {days:.0f} {plural(round(days), 'день', 'дня', 'дней')}" if days >= .5 else "")]
    s = stats.summary(done)
    lines += ["", f"Всего: {result_line(s)}"]
    if s["n"]:
        lines.append(f"Провал от лучшего итога: {money(stats.drawdown(done))} · в ставках одновременно было до {money(stats.locked_max())}")
    for k, x in SECTIONS.items():
        d = [b for b in done if b["sec"] == k]
        n_all = S.one("SELECT count(*) c FROM bets WHERE sec=?", (k,))["c"]
        a = x.arch
        lines += ["", f"{x.icon} <b>{x.name}</b>", result_line(stats.summary(d))]
        lines.append(f"<i>Архив: {a['day']:g} в день, верных {a['wr']:.0%} при {a['price']:.2f}, {pct(a['roi'])} на ставку</i>" +
                     (f"\nСейчас {n_all / days:.1f} в день" if days >= 2 and n_all else ""))
    for nm, sec in (("За сутки", config.DAY), ("За неделю", 7 * config.DAY)):
        r = stats.summary([b for b in done if b["closed_ts"] > now - sec])
        c = stats.signals_since(now - sec)
        lines.append(("\n" if nm == "За сутки" else "") + f"{nm}: сигналов {sum(c.values())}, куплено {c.get('bought', 0)}, итоги {money(r['pnl'], True)} ({r['n']})")
    sk = stats.skips(now - 7 * config.DAY)
    if sk:
        lines += ["", "Почему не купили (неделя): " + "; ".join(f"{esc(a)} — {n}" for a, n in sk[:8])]
    if s["n"] and s["n"] < 150:
        lines += ["", "± — погрешность. Пока она больше самого дохода, судить рано: нужно хотя бы 150–200 закрытых ставок."]
    return "\n".join(lines)


def bet_line(b, now: float) -> str:
    icon = SECTIONS[b["sec"]].icon if b["sec"] in SECTIONS else "•"
    head = f"{icon} {event_link(b)}\n<b>{esc(b['outcome'])}</b> по {b['price']:.2f} на {money(stats.paid(b))}, за {person(b['w'])}"
    if b["status"] == "open":
        d = stats.value(b) - stats.paid(b)
        return head + f" · сейчас {b['mark'] or 0:.2f} ({money(d, True)}) · {ago(now - b['ts'])}"
    return head + f" · {'✅' if b['status'] == 'won' else '❌' if b['status'] == 'lost' else '➗'} {money(b['pnl'], True)} · {when(b['closed_ts'])}"


def open_text(now: float | None = None) -> str:
    now = now or time.time()
    op = stats.opened()
    if not op:
        return "📂 <b>Открытых ставок нет</b>"
    out = [f"📂 <b>Открытые ставки: {len(op)}</b> (новые сверху)"]
    for b in op:
        x = bet_line(b, now)
        if sum(len(i) + 2 for i in out) + len(x) > LIMIT - 60:
            out.append(f"…и ещё {len(op) - len(out) + 1}")
            break
        out.append(x)
    return "\n\n".join(out)


def history_text(now: float | None = None) -> str:
    now = now or time.time()
    done = stats.closed()[::-1]
    if not done:
        return "📜 <b>Закрытых ставок ещё нет</b>"
    return "\n\n".join(["📜 <b>Последние итоги</b>"] + [bet_line(b, now) for b in done[:12]])


def wallets_text(sec: str) -> str:
    x = SECTIONS[sec]
    rows = S.all_("SELECT h.w, h.t, h.m, s.n, s.nb, s.wins, s.sp, s.pnl FROM watch h JOIN wstats s USING(w,sec) WHERE h.sec=? AND h.until IS NULL "
                  "ORDER BY s.pnl DESC", (sec,))
    ts = S.get("list_ts")
    lines = [f"👥 <b>{x.icon} {x.name}: {len(rows)} {plural(len(rows), 'кошелёк', 'кошелька', 'кошельков')}</b>" + (f"\nСписок от {when(ts)[:5]}, обновляется 1-го числа" if ts else ""), ""]
    ours = {}
    for b in stats.closed("sec=?", (sec,)):
        o = ours.setdefault(b["w"], [0, 0.0])
        o[0] += 1
        o[1] += b["pnl"]
    rows = sorted(rows, key=lambda r: (-ours.get(r["w"], [0])[0], -r["pnl"]))
    for r in rows[:20]:
        o = ours.get(r["w"])
        lines.append(f"• {person(r['w'])}: {r['n']} {plural(r['n'], 'событие', 'события', 'событий')}, верных {r['wins'] / r['nb']:.0%} при {r['sp'] / r['nb']:.2f}, сам {money(r['pnl'], True).split('.')[0]}" +
                     (f"; за ним {o[0]} {bets_word(o[0])}, {money(o[1], True)}" if o else ""))
    if len(rows) > 20:
        lines.append(f"…и ещё {len(rows) - 20}: весь список в 📤 Файлах")
    return "\n".join(lines)


def wallets_markup(sec: str) -> InlineKeyboardMarkup:
    b = [Btn(("• " if k == sec else "") + f"{x.icon} {x.name}", callback_data=f"wl:{k}") for k, x in SECTIONS.items()]
    return menu(b[:2], b[2:], [BACK])


def settings_text(head: str = "") -> str:
    lines = ([head, ""] if head else []) + [
        "⚙️ <b>Настройки</b> (все ставки тестовые)", "",
        f"💵 Ставка: {money(S.get('stake'))}",
        f"🎯 Не дороже их цены + {S.get('cap')} ц. В архиве проверено на 3 центах",
        f"🔔 Сообщения: {NOTIFY[S.get('notify')]}", "",
        "Разделы: нажми, чтобы включить или выключить.",
        "",
        "Правила: копирую первую покупку исхода от $20, цена 0.15–0.80, до 3 исходов на событие, не против другого специалиста из списка. "
        "Цену жду: развлечения и речи — 12 часов, финансы и технологии — 30 минут."]
    return "\n".join(lines)


def settings_markup() -> InlineKeyboardMarkup:
    st, cap, on = float(S.get("stake")), int(S.get("cap")), S.get("sections")
    sec = [Btn(f"{'✅' if k in on else '⬜️'} {x.icon} {x.name}", callback_data=f"sec:{k}") for k, x in SECTIONS.items()]
    return menu([Btn(("✅ " if abs(st - v) < .01 else "") + f"${v}", callback_data=f"stake:{v}") for v in config.STAKES], [Btn("✏️ Своя ставка", callback_data="ask:stake")],
                [Btn(("✅ " if cap == v else "") + f"+{v} ц", callback_data=f"cap:{v}") for v in config.CAPS], sec[:2], sec[2:],
                [Btn("🔔 Сообщения: " + NOTIFY[S.get("notify")], callback_data="notify")], [Btn("🔄 Обновить список кошельков", callback_data="upd")], [BACK])


# ------------------------------------------------------------------ кнопки ---

def spawn(coro) -> None:
    t = asyncio.create_task(coro)
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)


async def handle(data: str) -> tuple[str, InlineKeyboardMarkup]:
    _wait["kind"] = None
    k, _, v = data.partition(":")
    if k == "st":
        return stats_text(), menu([BACK])
    if k == "op":
        return open_text(), menu([BACK])
    if k == "hi":
        return history_text(), menu([BACK])
    if k == "wl":
        sec = v if v in SECTIONS else "culture"
        return wallets_text(sec), wallets_markup(sec)
    if k == "pa":
        S.put("paused", not S.get("paused"))
        return main_text(), main_markup()
    if k == "fi":
        spawn(reporting.send_files(send_document, notify))
        return "📤 Собираю файлы, пришлю сюда через несколько секунд.", menu([BACK])
    if k == "stake":
        return settings_text(set_stake(v)), settings_markup()
    if k == "cap" and v.isdigit() and int(v) in config.CAPS:
        S.put("cap", int(v))
        return settings_text(), settings_markup()
    if k == "sec" and v in SECTIONS:
        on = S.get("sections")
        S.put("sections", [x for x in SECTIONS if (x in on) != (x == v)])
        return settings_text(), settings_markup()
    if k == "notify":
        order = list(NOTIFY)
        S.put("notify", order[(order.index(S.get("notify")) + 1) % len(order)])
        return settings_text(), settings_markup()
    if k == "ask":
        _wait["kind"] = v
        return "✏️ Пришли размер ставки числом, от 1 до 1000 долларов.", menu([Btn("◀️ Назад", callback_data="se")])
    if k == "upd":
        if BOT["update"] is None:
            return settings_text("Бот ещё запускается, попробуй через минуту."), settings_markup()
        started = BOT["update"]()
        return settings_text("🔄 Дочитываю закрытые события и пересобираю список, это несколько минут. Напишу, когда закончу." if started else
                             "🔄 Обновление уже идёт."), settings_markup()
    if k == "se":
        return settings_text(), settings_markup()
    return main_text(), main_markup()


def set_stake(raw: str) -> str:
    m = re.fullmatch(r"\s*\$?\s*(\d+(?:[.,]\d+)?)\s*\$?\s*", raw or "")
    x = float(m.group(1).replace(",", ".")) if m else 0
    if not 1 <= x <= 1000:
        return "Нужно число от 1 до 1000."
    S.put("stake", x)
    return f"Ставка теперь {money(x)}. Уже открытые ставки не меняются."


# ---------------------------------------------------------------- Telegram ---

def owner() -> int | None:
    try:
        return int(config.TELEGRAM_CHAT_ID)
    except ValueError:
        return None


async def _allowed(update: Update) -> bool:
    chat = update.effective_chat
    if chat is None:
        return False
    if owner() is None:
        await chat.send_message(f"Впиши TELEGRAM_CHAT_ID = {chat.id} в переменные бота и перезапусти его.")
        return False
    return chat.id == owner()


async def _cmd_menu(update: Update, _c: ContextTypes.DEFAULT_TYPE) -> None:
    if await _allowed(update):
        _wait["kind"] = None
        await update.effective_chat.send_message(fit(main_text()), reply_markup=main_markup(), parse_mode="HTML", link_preview_options=NO_PREVIEW)


async def _on_text(update: Update, _c: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _allowed(update) or update.message is None:
        return
    if _wait["kind"] == "stake":
        head = set_stake(update.message.text)
        if not head.startswith("Нужно"):
            _wait["kind"] = None
        text, mk = settings_text(head), settings_markup()
    else:
        text, mk = main_text(), main_markup()
    await update.effective_chat.send_message(fit(text), reply_markup=mk, parse_mode="HTML", link_preview_options=NO_PREVIEW)


async def _on_button(update: Update, _c: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    try:
        await q.answer()
    except Exception as exc:  # noqa: BLE001 — кнопку нажали, пока бот перезапускался: ответить уже нельзя, но экран покажем
        log.info("Кнопка устарела: %s", exc)
    if not await _allowed(update):
        return
    text, mk = await handle(q.data or "m")
    try:
        await q.edit_message_text(fit(text), reply_markup=mk, parse_mode="HTML", link_preview_options=NO_PREVIEW)
    except Exception as exc:  # noqa: BLE001 — ничего не изменилось с прошлого нажатия
        if "not modified" not in str(exc).lower():
            raise


async def _on_error(update, context) -> None:
    log.warning("Telegram: %s", context.error, exc_info=context.error)
    try:
        chat = getattr(update, "effective_chat", None)
        if chat is not None and chat.id == owner():
            await chat.send_message(f"⚠️ Ошибка бота: {str(context.error)[:500]}")
    except Exception:  # noqa: BLE001
        pass


def build_app() -> Application | None:
    global _app
    if not config.TELEGRAM_BOT_TOKEN:
        return None
    _app = Application.builder().token(config.TELEGRAM_BOT_TOKEN).build()
    for name in ("start", "menu", "status"):
        _app.add_handler(CommandHandler(name, _cmd_menu))
    _app.add_handler(CallbackQueryHandler(_on_button))
    _app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, _on_text))
    _app.add_error_handler(_on_error)
    return _app


async def notify(text: str, silent: bool = False, markup=None) -> None:
    if _app is None or owner() is None:
        log.info("Сообщение: %s", re.sub(r"<[^>]+>", "", text)[:300].replace("\n", " | "))
        return
    await _app.bot.send_message(chat_id=owner(), text=fit(text), parse_mode="HTML", link_preview_options=NO_PREVIEW, disable_notification=silent, reply_markup=markup)


async def send_document(path: str, caption: str = "") -> None:
    if _app is None or owner() is None:
        log.info("Файл: %s", path)
        return
    with open(path, "rb") as f:
        await _app.bot.send_document(chat_id=owner(), document=f, caption=caption[:1000])


async def on_bet(kind: str, b) -> None:
    """Покупка или итог."""
    if S.get("notify") != "all":
        return
    icon = SECTIONS[b["sec"]].icon
    if kind == "buy":
        s = S.one("SELECT ts,usd,seen FROM signals WHERE id=?", (b["sig"],))
        lag = b["ts"] - s["ts"]
        part = f" (в стакане больше не было, хотели {money(b['stake'])})" if b["cost"] < b["stake"] * .98 else ""
        await notify(f"{icon} Купили (тест): <b>{esc(b['outcome'])}</b> по {b['price']:.3f} на {money(stats.paid(b))}{part}\n{event_link(b)}\n"
                     f"За {person(b['w'])}: он взял по {b['p0']:.3f}, {ago(lag)} назад", silent=True)
    else:
        s = stats.summary(stats.closed())
        icon2 = {"won": "✅", "lost": "❌"}.get(b["status"], "➗")
        await notify(f"{icon2} {money(b['pnl'], True)} · {icon} {event_link(b)}\n<b>{esc(b['outcome'])}</b> по {b['price']:.3f}, за {person(b['w'])}\n"
                     f"Всего: {money(s['pnl'], True)}, {s['n']} {bets_word(s['n'])}, {pct(s['roi'])} на ставку", silent=True)


def startup_text() -> str:
    lines = [f"👥 <b>Копи-бот</b> v{VERSION} запущен. 🧪 Тест без денег: ключ кошелька не нужен.",
             "Слежу за специалистами: " + ", ".join(f"{x.icon} {low(x.name)} — {S.one('SELECT count(*) c FROM watch WHERE sec=? AND until IS NULL', (k,))['c']}"
                                                     for k, x in SECTIONS.items()) + "."]
    if S.WAS_NEW:
        lines += ["", "Сначала минут пять читаю, что у них уже куплено, потом начну копировать новое.",
                  "⚠️ База создана заново. Чтобы она не стиралась при обновлениях, в Coolify должен быть подключён постоянный диск "
                  f"(Persistent Storage) на {os.path.abspath(config.DATA_DIR)}."]
    return "\n".join(lines)
