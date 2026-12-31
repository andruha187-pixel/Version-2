"""
Кого копируем. Список считается только по прошлому: по закрытым событиям берём каждую ставку кошелька (момент, когда он набрал
в исходе $20) и смотрим, что было бы, купи мы тот же исход на 3 цента дороже, с комиссией. В список попадает тот, у кого в
разделе хотя бы 20 событий, запас на событие не меньше 2 центов и больше двух своих погрешностей.

Раз в сутки бот сам дозагружает закрывшиеся события (все сделки по ним — и так находит новых специалистов), а список
пересматривает первого числа каждого месяца или по кнопке.
"""
from __future__ import annotations
import datetime as dt
import logging
import math
import time
from zoneinfo import ZoneInfo

import config
from src import storage as S
from src.sections import classify

log = logging.getLogger("specialists")


def score(n: int, s1: float, s2: float) -> tuple[float, float]:
    """Средний запас на событие и во сколько раз он больше своей погрешности."""
    if n < 2:
        return (s1 / n if n else 0.0), 0.0
    m = s1 / n
    var = max(0.0, (s2 - n * m * m) / (n - 1))
    if var < 1e-12:
        return m, (99.0 if m > 0 else -99.0)
    return m, m / math.sqrt(var / n)


def pick() -> list[dict]:
    out = []
    for r in S.all_("SELECT * FROM wstats WHERE n>=?", (config.SEL_EVENTS,)):
        m, t = score(r["n"], r["s1"], r["s2"])
        if m >= config.SEL_EDGE - 1e-9 and t >= config.SEL_T - 1e-9 and r["sec"] in config.SECTIONS:
            out.append(dict(w=r["w"], sec=r["sec"], n=r["n"], m=m, t=t))
    return out


def refresh_list(now: float) -> dict:
    """Пересобрать список. Возвращает, кто пришёл и кто ушёл."""
    new = {(x["w"], x["sec"]): x for x in pick()}
    cur = {(r["w"], r["sec"]) for r in S.all_("SELECT w,sec FROM watch WHERE until IS NULL")}
    with S.tx():
        for k in cur - new.keys():
            S.run("UPDATE watch SET until=? WHERE w=? AND sec=?", (int(now), *k))
        for k, x in new.items():
            if k in cur:
                S.run("UPDATE watch SET n=?,m=?,t=? WHERE w=? AND sec=?", (x["n"], x["m"], x["t"], *k))
            else:
                S.run("INSERT INTO watch VALUES(?,?,?,NULL,?,?,?) ON CONFLICT(w,sec) DO UPDATE SET since=excluded.since, until=NULL, "
                      "n=excluded.n, m=excluded.m, t=excluded.t", (*k, int(now), x["n"], x["m"], x["t"]))
        S.put("list_ts", int(now))
        S.put("list_month", dt.datetime.fromtimestamp(now, ZoneInfo(config.TZ)).strftime("%Y-%m"))
    return {"all": len(new), "new": sorted(new.keys() - cur), "gone": sorted(cur - new.keys())}


def active() -> dict[str, set]:
    """Кошелёк -> разделы, в которых мы его копируем."""
    out: dict[str, set] = {}
    for r in S.all_("SELECT w,sec FROM watch WHERE until IS NULL"):
        out.setdefault(r["w"], set()).add(r["sec"])
    return out


# ------------------------------------------------------------- база: закрытые события ---

class Buys:
    """Покупки одного исхода одним кошельком. Лента отдаёт сделки от новых к старым, а нужны самые первые $20, поэтому
    храним только начало: новую (более старую) сделку кладём вперёд, лишние с конца выбрасываем."""
    __slots__ = ("head", "sum", "cost", "size")

    def __init__(self):
        self.head: list = []     # от старых к новым: (время, доллары, доли)
        self.sum = 0.0           # долларов в head
        self.cost = self.size = 0.0

    def add_older(self, ts: int, cost: float, size: float) -> None:
        self.cost += cost
        self.size += size
        self.head.insert(0, (ts, cost, size))
        self.sum += cost
        while self.sum - self.head[-1][1] >= config.FIRST_USD - 1e-6:
            self.sum -= self.head.pop()[1]

    def first(self) -> tuple[int, float] | None:
        """Когда набралось $20 и по какой средней цене."""
        if self.sum < config.FIRST_USD - 1e-6:
            return None
        return self.head[-1][0], self.sum / sum(x[2] for x in self.head)


def edge(win: float, p0: float, fee: float) -> float:
    """Сколько заработала бы доля, купи мы её на 3 цента дороже специалиста."""
    a = min(p0 + config.SEL_ADD, .995)
    return win - a - fee * a * (1 - a)


def slim_event(e: dict, sec: str) -> dict:
    """От закрытого события оставляем только то, что нужно для расчёта."""
    ms = []
    for m in e.get("markets") or []:
        p, res = S.parse_market(m), S.result_of(m)
        if p is None or res not in (0.0, 1.0) or float(m.get("volumeNum") or m.get("volume") or 0) < config.MARKET_MIN_VOL:
            continue
        tc = stamp(m.get("closedTime")) or stamp(e.get("closedTime")) or 0
        ms.append((p["cond"], p["t0"], p["t1"], res, tc, p["fee"]))
    return dict(eid=int(e["id"]), slug=e.get("slug") or "", title=e.get("title") or "", sec=sec, markets=ms)


def stamp(s) -> int | None:
    """Время биржи («2026-12-31 08:18:43+00», «…Z») в секунды."""
    if not s:
        return None
    s = str(s).strip().replace(" ", "T").replace("Z", "+00:00")
    if len(s) > 3 and s[-3] in "+-" and s[-2:].isdigit():
        s += ":00"
    try:
        d = dt.datetime.fromisoformat(s)
    except ValueError:
        return None
    return int((d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)).timestamp())


async def event_results(api, ev: dict) -> tuple[dict, dict]:
    """По всем сделкам события: кошелёк -> [запас на событие, ставок, верных, сумма цен, прибыль, последняя ставка]; и имена."""
    tok = {}
    for i, m in enumerate(ev["markets"]):
        tok[m[1]], tok[m[2]] = (i, 0), (i, 1)
    buys: dict = {}
    names: dict = {}
    conds = [m[0] for m in ev["markets"]]
    for i in range(0, len(conds), 20):
        async for rows in api.trades_markets(conds[i:i + 20]):
            for r in rows:
                k = tok.get(r.get("token_id"))
                c = float(r["size"]) * float(r["price"])
                if k is None or r.get("side") != "BUY" or c < 1:
                    continue
                w = r["proxy_wallet"]
                b = buys.get((w, k))
                if b is None:
                    b = buys[(w, k)] = Buys()
                    if r.get("name"):
                        names[w] = r["name"]
                b.add_older(int(r["timestamp"]), c, float(r["size"]))
    acc: dict = {}
    for (w, (i, side)), b in buys.items():
        f = b.first()
        if f is None:
            continue
        _c, _a, _b, res, tc, fee = ev["markets"][i]
        ts, p0 = f
        if not config.SEL_PRICE[0] <= p0 <= config.SEL_PRICE[1] or ts >= tc:
            continue
        win = res if side == 0 else 1 - res
        x = acc.setdefault(w, [0.0, 0, 0.0, 0.0, 0.0, 0])
        x[0] += edge(win, p0, fee)
        x[1] += 1
        x[2] += win
        x[3] += p0
        x[4] += b.cost * (win / (b.cost / b.size) - 1)
        x[5] = max(x[5], ts)
    for x in acc.values():
        x[0] /= x[1]
    return acc, names


def add_results(ev: dict, acc: dict, names: dict, now: float) -> None:
    with S.tx():
        if S.one("SELECT 1 FROM done_ev WHERE eid=?", (ev["eid"],)):
            return
        S.many("INSERT INTO wstats VALUES(?,?,1,?,?,?,?,?,?,?) ON CONFLICT(w,sec) DO UPDATE SET n=n+1, s1=s1+excluded.s1, s2=s2+excluded.s2, "
               "nb=nb+excluded.nb, wins=wins+excluded.wins, sp=sp+excluded.sp, pnl=pnl+excluded.pnl, last=max(last,excluded.last)",
               [(w, ev["sec"], x[0], x[0] ** 2, x[1], x[2], x[3], x[4], x[5]) for w, x in acc.items()])
        S.many("INSERT INTO names VALUES(?,?) ON CONFLICT(w) DO UPDATE SET name=excluded.name", [(w, n) for w, n in names.items() if w in acc])
        S.run("INSERT INTO done_ev VALUES(?,?)", (ev["eid"], int(now)))


async def update_base(api, now: float | None = None, deep: bool = False) -> dict:
    """Дозагрузить события, закрывшиеся с прошлого раза. deep — смотреть глубже (раз в неделю): вдруг что-то закрылось с опозданием."""
    now = now or time.time()
    since = dt.datetime.fromtimestamp(now - (45 if deep else 12) * config.DAY, dt.timezone.utc).strftime("%Y-%m-%dT00:00:00Z")
    done = {r["eid"] for r in S.all_("SELECT eid FROM done_ev")}
    todo: dict[int, dict] = {}
    for s in config.SECTIONS.values():
        for tag in s.tags:
            async for page in api.events(tag, True, since, config.EVENT_MIN_VOL):
                for e in page:
                    eid = int(e["id"])
                    if eid in done or eid in todo:
                        continue
                    sec = classify(t.get("slug") for t in e.get("tags") or [])
                    if sec and float(e.get("volume") or 0) >= config.EVENT_MIN_VOL:
                        todo[eid] = slim_event(e, sec)
    n = bad = 0
    for ev in todo.values():
        try:
            acc, names = await event_results(api, ev) if ev["markets"] else ({}, {})
        except Exception as exc:  # noqa: BLE001 — одно событие не скачалось: возьмём его завтра
            bad += 1
            log.warning("Событие %s не посчитано: %s", ev["slug"], exc)
            continue
        add_results(ev, acc, names, now)
        n += 1
        S.run("UPDATE events SET closed=? WHERE eid=? AND closed=0", (int(now), ev["eid"]))
    if not bad:
        S.put("base_done", int(now))
    log.info("База специалистов: +%d событий, не вышло %d", n, bad)
    return {"events": n, "bad": bad}
