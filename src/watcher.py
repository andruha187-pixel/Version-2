"""
Слежение за специалистами: раз в минуту читаем их новые сделки из публичной ленты Polymarket.

Перед первым опросом кошелька запоминаем, что у него уже куплено (открытые позиции и покупки за 30 дней): в проверке на архиве
ставкой считалась только первая покупка исхода, и докупки старых позиций бот за сигнал не принимает.
Сделки появляются в ленте с задержкой от секунд до минут, поэтому каждый опрос захватывает и последние 15 минут, а уже учтённые
сделки пропускает (таблица recent).
"""
from __future__ import annotations
import asyncio
import datetime as dt
import logging
import time

import config
from src import specialists, storage as S
from src.sections import alien, classify

log = logging.getLogger("watcher")

BASE_DAYS = 30
PARALLEL = 4
RETRY_EVENT = 900                # событие без нужного рынка спрашиваем снова не чаще (секунд)


def day_of(now: float) -> str:
    return dt.datetime.fromtimestamp(now, dt.timezone.utc).strftime("%Y-%m-%d")


class Watcher:
    def __init__(self, api, engine, notify=None):
        self.api = api
        self.engine = engine
        self.notify = notify                    # async (текст)
        self.conds: dict[str, tuple[int, str]] = {}     # рынок -> (событие, раздел)
        self.skip: dict[str, float] = {}        # чужие события (слаг -> когда узнали)
        self.asked: dict[str, float] = {}       # когда спрашивали событие, в котором не нашлось рынка
        self.failed: dict[str, float] = {}      # у кого не вышло прочитать купленное: повторим через 10 минут
        self.last_ok = 0.0
        self.last_cycle = 0.0                   # сколько секунд занял последний круг
        self.progress = ""                      # что происходит при запуске — для экрана
        self.busy = False

    # -------------------------------------------------------------- рынки ---
    def load_conds(self) -> None:
        self.conds = {r["cond"]: (r["eid"], r["sec"]) for r in S.all_("SELECT m.cond, m.eid, e.sec FROM markets m JOIN events e USING(eid)")}

    async def catalog(self, now: float) -> int:
        """Все открытые события наших разделов: нужны, чтобы разобрать, что у специалистов уже куплено."""
        n = 0
        for s in config.SECTIONS.values():
            for tag in s.tags:
                async for page in self.api.events(tag, False):
                    for e in page:
                        sec = classify(t.get("slug") for t in e.get("tags") or [])
                        if sec:
                            S.add_event(e, sec)
                            n += 1
                    await asyncio.sleep(0)
        self.load_conds()
        S.put("catalog_ts", int(now))
        return n

    async def learn(self, slugs: set[str], now: float) -> None:
        """Новые события: спросить метки и запомнить — наше или чужое."""
        ask = [s for s in slugs if now - self.asked.get(s, 0) > RETRY_EVENT]
        if not ask:
            return
        for s in ask:
            self.asked[s] = now
        got = await self.api.events_by_slug(ask)
        for e in got:
            sec = classify(t.get("slug") for t in e.get("tags") or [])
            if sec:
                S.add_event(e, sec)
                for r in S.all_("SELECT cond FROM markets WHERE eid=?", (int(e["id"]),)):
                    self.conds[r["cond"]] = (int(e["id"]), sec)
            else:
                self.skip[e.get("slug") or ""] = now
        if len(self.skip) > 20000:
            for k in sorted(self.skip, key=self.skip.get)[:10000]:
                del self.skip[k]
        if len(self.asked) > 20000:
            self.asked = {k: v for k, v in self.asked.items() if now - v < RETRY_EVENT}

    # -------------------------------------------------------------- начало ---
    async def baseline(self, w: str, now: float) -> None:
        """Что у кошелька уже куплено к моменту now."""
        rows, _ = await self.api.trades_user(w, int(now) - BASE_DAYS * config.DAY, 15000)
        pos = await self.api.positions(w)
        S.run("DELETE FROM cum WHERE w=?", (w,))
        S.run("DELETE FROM recent WHERE w=?", (w,))
        self.apply(w, [r for r in rows if r["condition_id"] in self.conds], now, quiet=True)
        with S.tx():
            for p in pos:                       # позиции старше 30 дней: в сделках их уже нет
                if p["condition_id"] not in self.conds:
                    continue
                side = int(p["outcome_index"])
                r = S.one("SELECT cost,sig_ts FROM cum WHERE w=? AND cond=? AND side=?", (w, p["condition_id"], side))
                avg, size = float(p.get("avg_price") or 0), float(p.get("total_size") or p.get("current_size") or 0)
                cost = avg * size
                first = int(p.get("first_entry_at") or 0)
                if not avg or r is not None and cost <= r["cost"] * 1.02 + 1:
                    continue
                sig = first if cost >= config.FIRST_USD and first < now - (BASE_DAYS - 1) * config.DAY else (r["sig_ts"] if r else None)
                if cost >= config.FIRST_USD and sig is None:
                    sig = first or int(now) - BASE_DAYS * config.DAY
                S.run("INSERT INTO cum(w,cond,side,cost,sh,sig_ts,p0) VALUES(?,?,?,?,?,?,?) ON CONFLICT(w,cond,side) DO UPDATE SET cost=excluded.cost, "
                      "sh=excluded.sh, sig_ts=excluded.sig_ts, p0=excluded.p0", (w, p["condition_id"], side, cost, size, sig, avg if sig else None))
            last = max((int(r["timestamp"]) for r in rows), default=None)
            S.run("INSERT INTO wstate VALUES(?,?,?,?) ON CONFLICT(w) DO UPDATE SET base_ts=excluded.base_ts, last_poll=excluded.last_poll, "
                  "last_trade=excluded.last_trade", (w, int(now), int(now), last))

    async def prepare(self, fixed: float | None = None) -> int:
        """Запомнить купленное у тех, кого ещё не смотрели. Свежие покупки (пока не вышло время ожидания) — уже сигналы."""
        now = fixed or time.time()
        act = specialists.active()
        new = [w for w in act if S.one("SELECT 1 FROM wstate WHERE w=? AND base_ts IS NOT NULL", (w,)) is None
               and now - self.failed.get(w, 0) >= 600]
        if not new:
            return 0
        self.busy = True
        try:
            if now - (S.get("catalog_ts", 0) or 0) > 12 * config.HOUR or not self.conds:
                self.progress = "читаю открытые рынки"
                await self.catalog(now)
            sem, done = asyncio.Semaphore(PARALLEL), [0]

            async def one(w):
                async with sem:
                    try:
                        await self.baseline(w, now)
                        self.failed.pop(w, None)
                    except Exception as exc:  # noqa: BLE001 — не вышло: попробуем позже
                        self.failed[w] = now
                        log.warning("Кошелёк %s: %s", w, exc)
                    done[0] += 1
                    self.progress = f"читаю, что у них уже куплено: {done[0]} из {len(new)}"
            await asyncio.gather(*(one(w) for w in new))
            ready = {w for w in new if S.one("SELECT 1 FROM wstate WHERE w=? AND base_ts IS NOT NULL", (w,))}
            fresh = []
            for w in ready:
                for r in S.all_("SELECT cond,side,sig_ts,p0,cost FROM cum WHERE w=? AND sig_ts>?", (w, int(now) - 12 * config.HOUR)):
                    fresh.append((r["sig_ts"], w, r["cond"], r["side"], r["p0"], r["cost"]))
            for ts, w, cond, side, p0, cost in sorted(fresh):
                self.signal(w, cond, side, ts, p0, cost, fixed or time.time())
            return len(ready)
        finally:
            self.progress = ""
            self.busy = False

    # --------------------------------------------------------------- сделки ---
    @staticmethod
    def key(r: dict) -> str:
        return f"{r['transaction_hash'][-24:]}|{str(r['token_id'])[-8:]}|{r['side'][0]}|{float(r['size']):.4f}|{float(r['price']):.4f}"

    def fresh(self, w: str, rows: list, now: float) -> list:
        """Убрать сделки, которые уже учли. Две одинаковые в одной транзакции — это две сделки, поэтому считаем штуки."""
        cnt: dict[str, list] = {}
        for r in rows:
            cnt.setdefault(self.key(r), []).append(r)
        was = {r["k"]: r["n"] for r in S.all_("SELECT k,n FROM recent WHERE w=?", (w,))}
        out, put = [], []
        for k, rs in cnt.items():
            n = len(rs) - was.get(k, 0)
            if n > 0:
                out += rs[:n]
                if int(rs[0]["timestamp"]) > now - 2 * config.HOUR:
                    put.append((w, k, len(rs), int(rs[0]["timestamp"])))
        if put:
            S.many("INSERT INTO recent VALUES(?,?,?,?) ON CONFLICT(w,k) DO UPDATE SET n=excluded.n", put)
        return out

    def apply(self, w: str, rows: list, now: float, quiet: bool = False) -> list:
        """Учесть новые сделки кошелька (rows — в любом порядке). Возвращает сигналы: (время, рынок, сторона, цена, $)."""
        out = []
        with S.tx():
            for r in sorted(self.fresh(w, rows, now), key=lambda x: int(x["timestamp"])):
                cond, side, ts = r["condition_id"], int(r["outcome_index"]), int(r["timestamp"])
                p, z = float(r["price"]), float(r["size"])
                c = S.one("SELECT * FROM cum WHERE w=? AND cond=? AND side=?", (w, cond, side))
                if r["side"] == "SELL":
                    if c is not None:
                        S.run("UPDATE cum SET sold=sold+? WHERE w=? AND cond=? AND side=?", (z, w, cond, side))
                        self.engine.on_sold(w, cond, side, ts, p, (c["sold"] + z) / max(c["sh"], 1e-9))
                    continue
                cost, sh = (c["cost"] if c else 0) + p * z, (c["sh"] if c else 0) + z
                sig, p0 = (c["sig_ts"], c["p0"]) if c else (None, None)
                if sig is None and cost >= config.FIRST_USD:
                    sig, p0 = ts, cost / sh
                    out.append((ts, cond, side, p0, cost))
                S.run("INSERT INTO cum(w,cond,side,cost,sh,sig_ts,p0) VALUES(?,?,?,?,?,?,?) ON CONFLICT(w,cond,side) DO UPDATE SET cost=excluded.cost, "
                      "sh=excluded.sh, sig_ts=excluded.sig_ts, p0=excluded.p0", (w, cond, side, cost, sh, sig, p0))
        return [] if quiet else out

    def signal(self, w: str, cond: str, side: int, ts: int, p0: float, usd: float, now: float) -> bool:
        """Передать дальше, если кошелёк — специалист именно в этом разделе. True — записан новый сигнал."""
        eid, sec = self.conds[cond]
        if not S.one("SELECT 1 FROM watch WHERE w=? AND sec=? AND until IS NULL", (w, sec)):
            return False
        return self.engine.on_signal(w, sec, cond, side, ts, p0, usd, now) is not None

    # ----------------------------------------------------------------- круг ---
    @staticmethod
    def turn(st, now: float) -> bool:
        """Пора ли опросить: кто торгует — каждый круг, кто затих на 3 дня — раз в 5 минут, на две недели — раз в 20."""
        quiet = now - (st["last_trade"] or 0)
        gap = 0 if quiet < 3 * config.DAY else 300 if quiet < 14 * config.DAY else 1200
        return now - (st["last_poll"] or 0) >= gap - 5

    async def cycle(self, now: float | None = None) -> int:
        """Один круг: новые сделки всех, кому пора. Возвращает число новых сигналов."""
        fixed, t0 = now, time.time()
        now = now or t0
        await self.prepare(fixed)
        act = specialists.active()
        st = {r["w"]: r for r in S.all_("SELECT * FROM wstate WHERE base_ts IS NOT NULL")}
        due = [w for w in act if w in st and self.turn(st[w], now)]
        sem = asyncio.Semaphore(PARALLEL)
        got: list[tuple[str, list, int]] = []
        errs = [0]

        async def one(w):
            async with sem:
                t = int(fixed or time.time())
                try:
                    rows, cut = await self.api.trades_user(w, min(st[w]["last_poll"], t) - config.OVERLAP, 20000)
                except Exception as exc:  # noqa: BLE001 — не ответили: в следующий круг прочтём с того же места
                    errs[0] += 1
                    log.warning("Сделки %s: %s", w, exc)
                    return
                if cut:
                    log.warning("Кошелёк %s: сделок слишком много, часть пропущена", w)
                got.append((w, rows, t))
        await asyncio.gather(*(one(w) for w in due))

        unknown = {r.get("event_slug") or "" for _, rows, _ in got for r in rows if r["condition_id"] not in self.conds}
        unknown = {s for s in unknown if s and s not in self.skip and not alien(s)}
        if unknown:
            try:
                await self.learn(unknown, now)
            except Exception as exc:  # noqa: BLE001 — узнаем в следующий круг: сделки ещё 15 минут будут в опросе
                log.warning("Новые события: %s", exc)
                for s in unknown:
                    self.asked.pop(s, None)
        sig, n_tr, n_sig = [], 0, 0
        with S.tx():                            # круг записывается целиком или никак: после сбоя прочтём с того же места
            for w, rows, t in got:
                mine = [r for r in rows if r["condition_id"] in self.conds]
                for x in self.apply(w, mine, now):
                    sig.append((x[0], w, *x[1:]))
                n_tr += len(mine)
                last = max((int(r["timestamp"]) for r in rows), default=0)
                S.run("UPDATE wstate SET last_poll=?, last_trade=max(coalesce(last_trade,0),?) WHERE w=?", (t, last, w))
                nm = next((r.get("name") for r in rows if r.get("name")), None)
                if nm:
                    S.run("INSERT INTO names VALUES(?,?) ON CONFLICT(w) DO UPDATE SET name=excluded.name", (w, nm))
            for ts, w, cond, side, p0, usd in sorted(sig):
                n_sig += self.signal(w, cond, side, ts, p0, usd, fixed or time.time())
        if got or not due:
            gap = now - self.last_ok if self.last_ok else 0
            self.last_ok = now
            S.day_add(day_of(now), polls=1, trades=n_tr, errors=errs[0], gap=int(gap), slow=round(time.time() - t0, 1))
        else:
            S.day_add(day_of(now), errors=errs[0])
        self.last_cycle = time.time() - t0
        return n_sig
