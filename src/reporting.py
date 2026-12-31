"""
Файлы и сводка.
  📤 Файлы — один zip: bets.csv (виртуальные ставки: наша цена, цена специалиста, итог, сколько вошло бы ставкой $25/50/100, когда
     специалист вышел сам), signals.csv (все сигналы и почему не купили), path.csv (стакан через 0 … 720 минут после сигнала),
     wallets.csv (список специалистов и их счёт), daily.csv (здоровье по дням), info.json (настройки и версия).
  Сводка — раз в сутки, в REPORT_HOUR по Минску.
"""
from __future__ import annotations
import csv
import datetime as dt
import io
import json
import logging
import os
import time
import zipfile
from zoneinfo import ZoneInfo

import config
from src import stats, storage as S

log = logging.getLogger("reporting")
_tz = ZoneInfo(config.TZ)


def _csv(rows: list, extra: dict | None = None) -> str:
    """Таблица из строк базы; extra — добавочные столбцы: имя -> функция от строки."""
    extra = extra or {}
    buf = io.StringIO()
    w = csv.writer(buf)
    if rows:
        cols = list(rows[0].keys())
        w.writerow(cols + list(extra))
        for r in rows:
            w.writerow([r[c] for c in cols] + [f(r) for f in extra.values()])
    return buf.getvalue()


def build_zip(now: float | None = None) -> str:
    now = now or time.time()
    os.makedirs(config.OUT_DIR, exist_ok=True)
    for old in os.listdir(config.OUT_DIR):                 # прошлые выгрузки не копим
        if old.startswith("copybot_") and old.endswith(".zip"):
            os.remove(os.path.join(config.OUT_DIR, old))
    path = os.path.join(config.OUT_DIR, dt.datetime.fromtimestamp(now, _tz).strftime("copybot_%Y%m%d-%H%M.zip"))
    name = {"name": lambda r: S.name_of(r["w"])}
    info = dict(version=config.VERSION, made=int(now), settings={k: S.get(k) for k in config.DEFAULTS}, base_made=S.get("base_made"),
                base_done=S.get("base_done"), list_ts=S.get("list_ts"), first_run=S.get("first_run"), changes=[tuple(r) for r in S.all_("SELECT * FROM changes")], bets=len(S.all_("SELECT 1 FROM bets")),
                summary={k: stats.summary(stats.closed("sec=?", (k,))) for k in config.SECTIONS})
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("bets.csv", _csv(S.all_("SELECT * FROM bets ORDER BY id"), name))
        z.writestr("signals.csv", _csv(S.all_("SELECT s.*, e.title, m.q, m.g, m.o0, m.o1, m.end FROM signals s LEFT JOIN events e USING(eid) LEFT JOIN markets m "
                                              "ON m.cond=s.cond ORDER BY s.id"), name))
        z.writestr("path.csv", _csv(S.all_("SELECT * FROM path ORDER BY sig,off")))
        z.writestr("wallets.csv", _csv(S.all_("SELECT h.*, s.n AS n_now, s.s1, s.s2, s.nb, s.wins, s.sp, s.pnl, s.last FROM watch h LEFT JOIN wstats s USING(w,sec) "
                                              "ORDER BY h.sec, h.t DESC"), name))
        z.writestr("daily.csv", _csv(S.all_("SELECT * FROM daily ORDER BY day")))
        z.writestr("info.json", json.dumps(info, ensure_ascii=False, indent=1))
    return path


async def send_files(send_document, notify) -> None:
    try:
        path = build_zip()
        n = S.one("SELECT count(*) c FROM bets")["c"]
        await send_document(path, f"Копи-бот: ставок {n}, сигналов {S.one('SELECT count(*) c FROM signals')['c']}. Перешли этот файл Claude для разбора.")
    except Exception as exc:  # noqa: BLE001
        log.exception("Файлы не собрались")
        await notify(f"⚠️ Файлы не собрались: {exc}")


def daily_text(now: float | None = None) -> str:
    """Сводка за последние сутки."""
    from src import telegram_ui as ui
    now = now or time.time()
    since = now - config.DAY
    day = stats.closed("closed_ts>?", (int(since),))
    d, all_ = stats.summary(day), stats.summary(stats.closed())
    n = S.one("SELECT count(*) c FROM bets WHERE ts>?", (int(since),))["c"]
    op = stats.opened()
    lines = [f"☀️ <b>Копи-бот за сутки</b> (тест)", f"Куплено {n}, закрыто {d['n']}: {ui.money(d['pnl'], True)}" + (f", верных {d['wins']:g}" if d["n"] else "")]
    for k, x in config.SECTIONS.items():
        r = stats.summary([b for b in day if b["sec"] == k])
        if r["n"]:
            lines.append(f"{x.icon} {x.name}: {ui.money(r['pnl'], True)} ({r['n']})")
    if op:
        lines.append(f"📂 Открыто {len(op)} на {ui.money(sum(stats.paid(b) for b in op))}, сейчас стоят {ui.money(sum(stats.value(b) for b in op))}")
    lines += ["", f"С начала теста: {ui.result_line(all_)}"]
    return "\n".join(lines)
