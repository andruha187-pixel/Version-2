"""
Сигналы, виртуальные покупки и итоги.

Сигнал — специалист из списка набрал в исходе $20. Дальше как в проверке на архиве:
  • копируем только первый сигнал в исходе; если раньше кто-то другой из списка купил противоположный — пропускаем;
  • покупаем по живому стакану, когда цена не выше «его цена + X центов» и лежит в пределах 0.15–0.80; если сразу дороже —
    ждём (развлечения и речи 12 часов, финансы и технологии 30 минут);
  • не больше трёх исходов на событие и никогда обе стороны одного рынка;
  • держим до итога рынка.
«Купили» значит: прошли по заявкам на продажу, как это сделал бы настоящий ордер, и посчитали комиссию. Денег нет.
"""
from __future__ import annotations
import heapq
import json
import logging
import time

import config
from src import storage as S

log = logging.getLogger("engine")

# Когда смотреть стакан после сигнала (секунд) — чтобы потом проверить, сколько стоит ждать и чего стоит опоздание
OFFS = (0, 60, 300, 900, 1800, 3600, 3 * 3600, 6 * 3600, 12 * 3600)
MIN_PART = .5                    # в пределах цены должно стоять хотя бы полставки
TEST_STAKES = (25, 50, 100)      # заодно считаем, почём вышла бы ставка крупнее
MAX_LATE = 120                   # отметка пути ещё годится, если опоздали не больше чем на столько секунд (или на 10%)


def cap_of(p0: float) -> float:
    """Дороже не покупаем."""
    return min(p0 + S.get("cap") / 100, config.PRICE[1])


def fill(asks: list, cap: float, usd: float, rate: float) -> tuple[float, float, float]:
    """Купить на usd долларов по заявкам не дороже cap: сколько долей, сколько заплатили за них и комиссия."""
    left, sh, cost, fee = usd, 0.0, 0.0, 0.0
    for p, size in asks:
        if p > cap + 1e-9 or left <= 1e-9:
            break
        take = min(size, left / p)
        sh += take
        cost += take * p
        fee += rate * take * p * (1 - p)
        left -= take * p
    return sh, cost, fee


def depth(asks: list, cap: float) -> float:
    return sum(p * s for p, s in asks if p <= cap + 1e-9)


def fair(bid: float | None, ask: float | None) -> float:
    """Сколько доля стоит сейчас: середина стакана, а если стакан пустой или разъехался больше 10 центов — цена, по которой купят."""
    if bid is not None and ask is not None and ask - bid <= .1 + 1e-9:
        return (bid + ask) / 2
    return bid or 0.0


def item_name(q: str, g: str, title: str) -> str:
    """Как назвать исход внутри события: короткая подпись, а если её нет — вопрос целиком."""
    q, g = (q or "").strip(), (g or "").strip()
    return g or ("" if q == (title or "").strip() else q)


class Engine:
    def __init__(self, api, notify=None):
        self.api = api
        self.notify = notify                    # куда слать сообщения: async (вид, текст)
        self.queue: list = []                   # (когда, номер сигнала) — следующие взгляды на стакан
        self.last_settle = 0.0

    # ------------------------------------------------------------ сигнал ---
    def on_signal(self, w: str, sec: str, cond: str, side: int, ts: int, p0: float, usd: float, now: float) -> int | None:
        """Специалист набрал $20 в исходе: записать и решить, копируем ли. Возвращает номер сигнала."""
        m = S.market(cond)
        if m is None:
            return None
        why = self._refuse(w, sec, cond, side, ts, m["eid"])
        wait = config.SECTIONS[sec].wait
        if why is None and now > ts + wait:
            why = "поздно увидели"
        status = "skip" if why else "wait"
        c = S.run("INSERT OR IGNORE INTO signals(ts,seen,w,sec,eid,cond,side,p0,usd,status,reason,expires,done_ts) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (int(ts), int(now), w, sec, m["eid"], cond, side, p0, usd, status, why, int(ts + wait), int(now) if why else None))
        if not c.rowcount:
            return None
        sid = c.lastrowid
        if status == "wait" or why in ("против другого специалиста", "пауза"):
            self.plan(sid, now)
        return sid

    def _refuse(self, w: str, sec: str, cond: str, side: int, ts: int, eid: int) -> str | None:
        """Почему не копируем (правила архива), или None."""
        if sec not in S.get("sections"):
            return "раздел выключен"
        q = ("SELECT 1 FROM cum c JOIN watch h ON h.w=c.w AND h.sec=? AND h.until IS NULL WHERE c.cond=? AND c.side=? AND c.w<>? "
             "AND (c.sig_ts<? OR c.sig_ts=? AND c.w<?) LIMIT 1")
        if S.one(q, (sec, cond, side, w, ts, ts, w)):
            return "уже покупал другой специалист"
        if S.one(q, (sec, cond, 1 - side, w, ts, ts, w)):
            return "против другого специалиста"
        if S.one("SELECT 1 FROM bets WHERE cond=?", (cond,)):
            return "уже есть ставка на этот рынок"
        if S.get("paused"):
            return "пауза"
        return None

    # ------------------------------------------------------- взгляд на стакан ---
    def plan(self, sid: int, at: float) -> None:
        heapq.heappush(self.queue, (at, sid))

    def restore(self, now: float) -> int:
        """После перезапуска: поднять сигналы, у которых ещё не кончилось время наблюдения."""
        self.queue.clear()
        rows = S.all_("SELECT id FROM signals WHERE (status IN ('wait','bought') OR reason IN ('против другого специалиста','пауза')) AND ts>?",
                      (int(now) - OFFS[-1],)) + S.all_("SELECT id FROM signals WHERE status='wait' AND ts<=?", (int(now) - OFFS[-1],))
        for r in rows:
            self.plan(r["id"], now)
        return len(rows)

    @staticmethod
    def next_look(s, now: float) -> float | None:
        """Когда снова смотреть: пока ждём цену — часто, потом только в отметках пути."""
        age = now - s["ts"]
        marks = [s["ts"] + o for o in OFFS if s["ts"] + o > now + 1]
        at = marks[0] if marks else None
        if s["status"] == "wait":
            step = 60 if age < 900 else 180 if age < 3600 else 600
            at = min(at or 9e18, now + step, max(s["expires"], now + 1))
        return at

    async def due(self, now: float | None = None) -> int:
        """Посмотреть все стаканы, которым пора."""
        n = 0
        while self.queue and self.queue[0][0] <= (now or time.time()):
            _, sid = heapq.heappop(self.queue)
            s = S.one("SELECT * FROM signals WHERE id=?", (sid,))
            if s is None:
                continue
            t = now or time.time()
            try:
                await self.look(s, t)
            except Exception as exc:  # noqa: BLE001 — стакан не прочитался: посмотрим через минуту
                log.warning("Сигнал %s: %s", sid, exc)
                self.plan(sid, t + 60)
                continue
            n += 1
            s = S.one("SELECT * FROM signals WHERE id=?", (sid,))
            at = self.next_look(s, t)
            if at is not None:
                self.plan(sid, at)
        return n

    async def look(self, s, now: float) -> None:
        m = S.market(s["cond"])
        b = await self.api.book(m["t0"] if s["side"] == 0 else m["t1"])
        if b is None:
            if s["status"] == "wait":
                self._skip(s, "рынок закрылся", now)
            return
        ask = b["asks"][0][0] if b["asks"] else None
        bid = b["bids"][0][0] if b["bids"] else None
        dep = depth(b["asks"], cap_of(s["p0"]))
        age = now - s["ts"]
        for o in OFFS:                              # отметка пути: первая ещё не записанная, к которой успели
            late = max(MAX_LATE, .1 * o)
            if o <= age <= o + late or (o == 0 and s["seen"] >= now - late):
                S.run("INSERT OR IGNORE INTO path VALUES(?,?,?,?,?)", (s["id"], o, bid, ask, round(dep, 2)))
        if ask is not None:
            S.run("UPDATE signals SET bid=coalesce(bid,?), ask=coalesce(ask,?), best=min(coalesce(best,9),?) WHERE id=?", (bid, ask, ask, s["id"]))
        if s["status"] != "wait":
            return
        if now > s["expires"] + MAX_LATE:           # бот стоял, время вышло: покупать уже нельзя, даже если цена подходит
            return self._skip(s, "поздно увидели", now)
        why = self._refuse(s["w"], s["sec"], s["cond"], s["side"], s["ts"], s["eid"])
        if why == "пауза":                          # сняли с паузы до срока — ещё можем успеть
            pass
        elif why:
            return self._skip(s, why, now)
        elif S.one("SELECT count(*) c FROM bets WHERE eid=?", (s["eid"],))["c"] >= config.MAX_PER_EVENT:
            return self._skip(s, f"уже {config.MAX_PER_EVENT} ставки на это событие", now)
        elif ask is not None and ask < config.PRICE[0]:
            return self._skip(s, "цена упала ниже 0.15", now)
        elif ask is not None and ask <= cap_of(s["p0"]) + 1e-9 and dep >= S.get("stake") * MIN_PART:
            return await self.buy(s, m, b["asks"], bid, now)
        if now >= s["expires"]:
            self._skip(s, "дороже предела" if ask is not None and ask > cap_of(s["p0"]) else "мало продавцов", now)

    @staticmethod
    def _skip(s, why: str, now: float) -> None:
        S.run("UPDATE signals SET status='skip', reason=?, done_ts=? WHERE id=?", (why, int(now), s["id"]))

    # ------------------------------------------------------------- покупка ---
    async def buy(self, s, m, asks: list, bid: float | None, now: float) -> None:
        cap, stake = cap_of(s["p0"]), float(S.get("stake"))
        sh, cost, fee = fill(asks, cap, stake, m["fee"])
        big = {}
        for x in TEST_STAKES:                       # сколько вошло бы крупной ставкой и по какой средней цене
            a, c, f = fill(asks, cap, x, m["fee"])
            big[x] = [round(c, 2), round(c / a, 4) if a else None]
        outcome = m["o0"] if s["side"] == 0 else m["o1"]
        with S.tx():
            c = S.run("INSERT OR IGNORE INTO bets(sig,ts,w,sec,eid,cond,side,slug,title,item,outcome,p0,ask,price,shares,cost,fee,stake,status,mark,"
                      "mark_ts,big) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'open',?,?,?)",
                      (s["id"], int(now), s["w"], s["sec"], s["eid"], s["cond"], s["side"], m["slug"], m["title"],
                       item_name(m["q"], m["g"], m["title"]), outcome, s["p0"], asks[0][0], cost / sh, sh, cost, fee, stake, fair(bid, asks[0][0]), int(now),
                       json.dumps(big)))
            if not c.rowcount:
                return self._skip(s, "уже есть ставка на этот рынок", now)
            S.run("UPDATE signals SET status='bought', done_ts=? WHERE id=?", (int(now), s["id"]))
        await self._say("buy", c.lastrowid)

    async def _say(self, kind: str, bet_id: int) -> None:
        if self.notify is None:
            return
        try:
            await self.notify(kind, S.one("SELECT * FROM bets WHERE id=?", (bet_id,)))
        except Exception as exc:  # noqa: BLE001 — сообщение не ушло: ставка всё равно записана
            log.warning("Сообщение не ушло: %s", exc)

    # ---------------------------------------------------------------- итоги ---
    async def settle(self, now: float | None = None) -> int:
        """Проверить открытые ставки: решился ли рынок и сколько сейчас дают."""
        now = now or time.time()
        rows = S.all_("SELECT id,cond,side,shares,cost,fee FROM bets WHERE status='open'")
        if not rows:
            self.last_settle = now
            return 0
        conds = sorted({r["cond"] for r in rows})
        done = {m["conditionId"]: S.result_of(m) for m in await self.api.markets(conds, True)}
        left = [c for c in conds if done.get(c) is None]
        live = {m["conditionId"]: m for m in await self.api.markets(left, False)} if left else {}
        n = 0
        for r in rows:
            res = done.get(r["cond"])
            if res is not None:
                win = res if r["side"] == 0 else 1 - res
                pay = r["shares"] * win
                S.run("UPDATE bets SET status=?, payout=?, pnl=?, closed_ts=?, mark=?, mark_ts=? WHERE id=? AND status='open'",
                      ("won" if win == 1 else "lost" if win == 0 else "half", pay, pay - r["cost"] - r["fee"], int(now), win, int(now), r["id"]))
                n += 1
                await self._say("end", r["id"])
            elif r["cond"] in live:
                m = live[r["cond"]]
                b, a = m.get("bestBid"), m.get("bestAsk")
                if r["side"] == 1:                            # цены биржа даёт для первого исхода: у второго всё наоборот
                    b, a = (None if a is None else 1 - a), (None if b is None else 1 - b)
                S.run("UPDATE bets SET mark=?, mark_ts=? WHERE id=?", (fair(b, a), int(now), r["id"]))
        self.last_settle = now
        return n

    # ------------------------------------------------ специалист вышел сам ---
    @staticmethod
    def on_sold(w: str, cond: str, side: int, ts: int, price: float, share: float) -> None:
        """Запомнить, когда специалист продал больше половины: потом проверим, стоит ли выходить вместе с ним."""
        if share >= .5:
            S.run("UPDATE bets SET src_sold_ts=?, src_sold_p=? WHERE w=? AND cond=? AND side=? AND src_sold_ts IS NULL AND status='open'",
                  (int(ts), price, w, cond, side))
