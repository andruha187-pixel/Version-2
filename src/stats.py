"""Счёт по виртуальным ставкам: для экранов Telegram, сводки и файлов."""
from __future__ import annotations
import math
import time

import config
from src import storage as S


def closed(where: str = "", args=()) -> list:
    return S.all_(f"SELECT * FROM bets WHERE status<>'open' {('AND ' + where) if where else ''} ORDER BY closed_ts, id", args)


def opened(where: str = "", args=()) -> list:
    return S.all_(f"SELECT * FROM bets WHERE status='open' {('AND ' + where) if where else ''} ORDER BY ts DESC, id DESC", args)


def paid(b) -> float:
    return b["cost"] + b["fee"]


def value(b) -> float:
    """Сколько открытая ставка стоит сейчас (по середине стакана)."""
    return b["shares"] * (b["mark"] or 0)


def summary(rows: list) -> dict:
    """Итог по закрытым ставкам. err — погрешность среднего дохода на ставку: ставки одного события считаем связанными."""
    n = len(rows)
    out = dict(n=n, pnl=sum(b["pnl"] for b in rows), wins=sum(1 if b["status"] == "won" else .5 if b["status"] == "half" else 0 for b in rows),
               paid=sum(paid(b) for b in rows), price=0.0, roi=0.0, err=None)
    if not n:
        return out
    out["price"] = sum(b["price"] for b in rows) / n
    x = [b["pnl"] / paid(b) for b in rows]
    m = out["roi"] = sum(x) / n
    by: dict = {}
    for b, v in zip(rows, x):
        by[b["eid"]] = by.get(b["eid"], 0.0) + v - m
    if len(by) > 4:
        k = len(by)
        out["err"] = math.sqrt(sum(v * v for v in by.values()) * k / (k - 1)) / n
    return out


def drawdown(rows: list) -> float:
    """Самый глубокий провал от лучшего итога, $."""
    top = cur = worst = 0.0
    for b in rows:
        cur += b["pnl"]
        top = max(top, cur)
        worst = max(worst, top - cur)
    return worst


def locked_max() -> float:
    """Сколько денег было в ставках одновременно в худший момент."""
    ev = []
    for b in S.all_("SELECT ts,closed_ts,cost,fee FROM bets"):
        ev.append((b["ts"], 1, paid(b)))
        if b["closed_ts"]:
            ev.append((b["closed_ts"], 0, -paid(b)))
    cur = top = 0.0
    for _, _, v in sorted(ev):
        cur += v
        top = max(top, cur)
    return top


def skips(since: float) -> list[tuple[str, int]]:
    return [(r["reason"], r["c"]) for r in S.all_(
        "SELECT reason, count(*) c FROM signals WHERE status='skip' AND ts>? GROUP BY reason ORDER BY c DESC", (int(since),))]


def signals_since(since: float) -> dict:
    return {r["status"]: r["c"] for r in S.all_("SELECT status, count(*) c FROM signals WHERE ts>? GROUP BY status", (int(since),))}


def started() -> int | None:
    r = S.one("SELECT min(ts) t FROM bets")
    return r["t"] if r else None


def test_days(now: float | None = None) -> float:
    t = started()
    return max(0.0, ((now or time.time()) - t) / config.DAY) if t else 0.0
