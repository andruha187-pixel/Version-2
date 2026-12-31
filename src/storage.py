"""
База копи-бота (SQLite, файл copybot.db):
  settings  — настройки из Telegram; changes — когда их меняли;
  wstats    — база специалистов: кошелёк × раздел — сколько закрытых событий (n), сумма (s1) и сумма квадратов (s2) запаса на
              событие при цене «их + 3 цента» с комиссией; для показа — ставок, верных, сумма цен, прибыль, последняя ставка;
  done_ev   — закрытые события, которые в wstats уже учтены;
  watch     — за кем следим: since — с какого момента, until — когда выбыл (пусто — в списке сейчас);
  wstate    — докуда прочитаны сделки кошелька; base_ts — когда запомнили, что у него уже куплено;
  events, markets — события и рынки наших разделов;
  cum       — сколько специалист набрал в исходе; sig_ts, p0 — когда набралось $20 и по какой средней цене;
  recent    — сделки последних двух часов, чтобы не посчитать одну и ту же дважды;
  signals   — каждая новая ставка специалиста и что с ней сделал бот (wait — ждём цену, bought — купили, skip — почему нет);
  path      — лучшая цена в стакане через 0, 1, 5 … 720 минут после сигнала;
  bets      — виртуальные ставки; mark — сколько доля стоит сейчас; src_sold_* — когда и почём специалист сам вышел;
  daily     — здоровье по дням: проверок, ошибок, запросов.
"""
from __future__ import annotations
import gzip
import json
import logging
import os
import sqlite3
import time
from contextlib import contextmanager

import config

log = logging.getLogger("storage")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS changes(ts INTEGER, k TEXT, v TEXT);
CREATE TABLE IF NOT EXISTS wstats(w TEXT, sec TEXT, n INTEGER, s1 REAL, s2 REAL, nb INTEGER, wins REAL, sp REAL, pnl REAL,
    last INTEGER, PRIMARY KEY(w, sec)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS names(w TEXT PRIMARY KEY, name TEXT) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS done_ev(eid INTEGER PRIMARY KEY, ts INTEGER);
CREATE TABLE IF NOT EXISTS watch(w TEXT, sec TEXT, since INTEGER, until INTEGER, n INTEGER, m REAL, t REAL,
    PRIMARY KEY(w, sec)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS wstate(w TEXT PRIMARY KEY, base_ts INTEGER, last_poll INTEGER, last_trade INTEGER) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS events(eid INTEGER PRIMARY KEY, slug TEXT UNIQUE, title TEXT, sec TEXT, added INTEGER, closed INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS markets(cond TEXT PRIMARY KEY, eid INTEGER, q TEXT, g TEXT, t0 TEXT, t1 TEXT, o0 TEXT, o1 TEXT,
    end TEXT, fee REAL) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS i_mk_eid ON markets(eid);
CREATE TABLE IF NOT EXISTS cum(w TEXT, cond TEXT, side INTEGER, cost REAL, sh REAL, sold REAL DEFAULT 0, sig_ts INTEGER, p0 REAL,
    PRIMARY KEY(w, cond, side)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS i_cum_cond ON cum(cond);
CREATE TABLE IF NOT EXISTS recent(w TEXT, k TEXT, n INTEGER, ts INTEGER, PRIMARY KEY(w, k)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS signals(id INTEGER PRIMARY KEY, ts INTEGER, seen INTEGER, w TEXT, sec TEXT, eid INTEGER, cond TEXT,
    side INTEGER, p0 REAL, usd REAL, status TEXT, reason TEXT, expires INTEGER, done_ts INTEGER, bid REAL, ask REAL, best REAL,
    UNIQUE(w, cond, side));
CREATE INDEX IF NOT EXISTS i_sig_status ON signals(status);
CREATE TABLE IF NOT EXISTS path(sig INTEGER, off INTEGER, bid REAL, ask REAL, dep REAL, PRIMARY KEY(sig, off)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS bets(id INTEGER PRIMARY KEY, sig INTEGER, ts INTEGER, w TEXT, sec TEXT, eid INTEGER, cond TEXT, side INTEGER,
    slug TEXT, title TEXT, item TEXT, outcome TEXT, p0 REAL, ask REAL, price REAL, shares REAL, cost REAL, fee REAL, stake REAL,
    status TEXT, payout REAL, pnl REAL, closed_ts INTEGER, mark REAL, mark_ts INTEGER, src_sold_ts INTEGER, src_sold_p REAL,
    big TEXT, UNIQUE(cond, side));
CREATE INDEX IF NOT EXISTS i_bets_status ON bets(status);
CREATE TABLE IF NOT EXISTS daily(day TEXT PRIMARY KEY, polls INTEGER DEFAULT 0, slow REAL DEFAULT 0, errors INTEGER DEFAULT 0,
    reqs INTEGER DEFAULT 0, trades INTEGER DEFAULT 0, gap INTEGER DEFAULT 0) WITHOUT ROWID;
"""

_db: sqlite3.Connection | None = None
WAS_NEW = False                  # база создана только что (первый запуск или нет постоянного диска)


def init(path: str | None = None, seed: str | None = None) -> None:
    global _db, WAS_NEW
    path = path or config.DB_FILE
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    WAS_NEW = not os.path.exists(path)
    _db = sqlite3.connect(path, isolation_level=None, check_same_thread=False, timeout=30)
    _db.row_factory = sqlite3.Row
    _db.execute("PRAGMA journal_mode=WAL")
    _db.execute("PRAGMA synchronous=NORMAL")
    _db.executescript(_SCHEMA)
    if not one("SELECT 1 FROM wstats LIMIT 1"):
        load_seed(seed or config.SEED_FILE)


def close() -> None:
    global _db
    if _db is not None:
        _db.close()
        _db = None


def load_seed(path: str) -> None:
    """Начальная база специалистов: посчитана на всех сделках с марта по 31 декабря 2026."""
    with gzip.open(path, "rb") as f:
        d = json.loads(f.read())
    with tx():
        for sec, rows in d["wallets"].items():
            _db.executemany("INSERT OR REPLACE INTO wstats VALUES(?,?,?,?,?,?,?,?,?,?)",
                            [(w, sec, n, s1, s2, nb, wins, sp, pnl, last) for w, _nm, n, s1, s2, nb, wins, sp, pnl, last in rows])
            _db.executemany("INSERT OR IGNORE INTO names VALUES(?,?)", [(r[0], r[1]) for r in rows if r[1]])
        for ids in d["events"].values():
            _db.executemany("INSERT OR IGNORE INTO done_ev VALUES(?,?)", [(i, d["made"]) for i in ids])
        put("base_made", d["made"])
        put("base_done", d["made"])
    log.info("База специалистов загружена: %d строк", one("SELECT count(*) c FROM wstats")["c"])


# ------------------------------------------------------------ общие запросы ---

@contextmanager
def tx():
    """Пачка записей одной транзакцией."""
    if _db.in_transaction:
        yield
        return
    _db.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        _db.execute("ROLLBACK")
        raise
    _db.execute("COMMIT")


def run(sql: str, args=()) -> sqlite3.Cursor:
    return _db.execute(sql, args)


def many(sql: str, rows) -> None:
    with tx():
        _db.executemany(sql, rows)


def all_(sql: str, args=()) -> list:
    return _db.execute(sql, args).fetchall()


def one(sql: str, args=()):
    return _db.execute(sql, args).fetchone()


# --------------------------------------------------------------- настройки ---

def put(k: str, v) -> None:
    if k in config.DEFAULTS:
        _db.execute("INSERT INTO changes VALUES(?,?,?)", (int(time.time()), k, json.dumps(v, ensure_ascii=False)))
    _db.execute("INSERT INTO settings VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, json.dumps(v, ensure_ascii=False)))


def get(k: str, default=None):
    r = one("SELECT v FROM settings WHERE k=?", (k,))
    if r is None:
        return config.DEFAULTS.get(k, default) if default is None else default
    try:
        return json.loads(r["v"])
    except ValueError:
        return config.DEFAULTS.get(k, default)


# ---------------------------------------------------------- события и рынки ---

def add_event(e: dict, sec: str) -> int:
    """Запомнить событие раздела и его рынки. Возвращает число новых рынков."""
    eid = int(e["id"])
    n = 0
    with tx():
        run("INSERT INTO events(eid,slug,title,sec,added) VALUES(?,?,?,?,?) ON CONFLICT(eid) DO UPDATE SET slug=excluded.slug, "
            "title=excluded.title, sec=excluded.sec", (eid, e.get("slug") or str(eid), e.get("title") or "", sec, int(time.time())))
        for m in e.get("markets") or []:
            r = parse_market(m)
            if r is None:
                continue
            c = run("INSERT INTO markets(cond,eid,q,g,t0,t1,o0,o1,end,fee) VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(cond) DO UPDATE SET "
                    "eid=excluded.eid, fee=excluded.fee, end=excluded.end", (r["cond"], eid, r["q"], r["g"], r["t0"], r["t1"], r["o0"], r["o1"], r["end"], r["fee"]))
            n += c.rowcount
    return n


def parse_market(m: dict) -> dict | None:
    try:
        tk = json.loads(m.get("clobTokenIds") or "[]")
        oc = json.loads(m.get("outcomes") or "[]")
    except (TypeError, ValueError):
        return None
    if len(tk) != 2 or len(oc) != 2 or not m.get("conditionId"):
        return None
    fs = m.get("feeSchedule") or {}
    return dict(cond=m["conditionId"], q=m.get("question") or "", g=m.get("groupItemTitle") or "", t0=tk[0], t1=tk[1], o0=str(oc[0]),
                o1=str(oc[1]), end=m.get("endDate") or "", fee=float(fs.get("rate") or 0))


def result_of(m: dict) -> float | None:
    """Чем кончился рынок: 1 — выиграл первый исход, 0 — второй, 0.5 — поровну, None — ещё не решён."""
    if not m.get("closed"):
        return None
    try:
        p = [float(x) for x in json.loads(m.get("outcomePrices") or "[]")]
    except (TypeError, ValueError):
        return None
    if len(p) != 2 or abs(p[0] + p[1] - 1) > .01:
        return None
    return p[0] if p[0] in (0.0, .5, 1.0) else None


def market(cond: str):
    return one("SELECT m.*, e.slug, e.title, e.sec FROM markets m JOIN events e USING(eid) WHERE m.cond=?", (cond,))


def name_of(w: str) -> str:
    r = one("SELECT name FROM names WHERE w=?", (w,))
    return nice_name(r["name"] if r else "", w)


def nice_name(name: str, w: str) -> str:
    """Имя кошелька; у кого имени нет (или вместо него адрес) — короткий адрес."""
    name = (name or "").strip()
    return f"{w[:6]}…{w[-4:]}" if not name or name.lower().startswith("0x") and len(name) > 10 else name[:22]


# -------------------------------------------------------------------- здоровье ---

def day_add(day: str, **kw) -> None:
    run("INSERT OR IGNORE INTO daily(day) VALUES(?)", (day,))
    for k, v in kw.items():
        run(f"UPDATE daily SET {k}=" + (f"max({k},?)" if k in ("slow", "gap") else f"{k}+?") + " WHERE day=?", (v, day))


def prune(now: float) -> None:
    """Стереть лишнее: старые отметки сделок и рынки событий, закрытых больше месяца назад (ставки и сигналы не трогаем)."""
    with tx():
        run("DELETE FROM recent WHERE ts<?", (int(now) - 2 * config.HOUR,))
        old = [r["eid"] for r in all_("SELECT eid FROM events WHERE closed>0 AND closed<? AND eid NOT IN (SELECT eid FROM bets WHERE status='open')",
                                      (int(now) - 30 * config.DAY,))]
        for eid in old:
            run("DELETE FROM cum WHERE cond IN (SELECT cond FROM markets WHERE eid=?)", (eid,))
            run("DELETE FROM markets WHERE eid=? AND cond NOT IN (SELECT cond FROM signals)", (eid,))
