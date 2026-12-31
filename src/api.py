"""
Публичные данные Polymarket, только чтение, без ключей:
  data-api  — сделки и позиции кошельков, все сделки рынка;
  gamma     — события, метки, рынки, итоги;
  clob      — стакан.
У каждого адреса своя очередь, чтобы не упираться в лимиты биржи.
"""
from __future__ import annotations
import asyncio
import logging
import time

import httpx

log = logging.getLogger("api")

BASE = {"data": "https://data-api.polymarket.com/v2", "gamma": "https://gamma-api.polymarket.com",
        "clob": "https://clob.polymarket.com"}
RATE = {"data": 6.0, "gamma": 4.0, "clob": 6.0}      # запросов в секунду (лимиты биржи в несколько раз выше)
TRIES = 5


class ApiError(Exception):
    def __init__(self, code: int, text: str = ""):
        super().__init__(f"{code}: {text}" if code else text)
        self.code = code


class Gate:
    """Очередь: не чаще rate запросов в секунду."""
    def __init__(self, rate: float):
        self.gap, self.next = 1 / rate, 0.0

    async def wait(self) -> None:
        now = time.monotonic()
        at = max(now, self.next)
        self.next = at + self.gap
        if at > now:
            await asyncio.sleep(at - now)


class Api:
    def __init__(self, client: httpx.AsyncClient | None = None):
        self.c = client or httpx.AsyncClient(
            timeout=httpx.Timeout(30, connect=10), follow_redirects=True,
            limits=httpx.Limits(max_connections=8, max_keepalive_connections=8),
            headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
        self.gate = {k: Gate(v) for k, v in RATE.items()}
        self.n = 0                   # запросов всего
        self.errors = 0              # неудачных попыток всего
        self.last_ok = 0.0
        self.last_err = ""

    async def close(self) -> None:
        await self.c.aclose()

    def _fail(self, text: str) -> None:
        self.errors += 1
        self.last_err = text[:200]

    async def get(self, kind: str, path: str, params: list):
        for i in range(TRIES):
            await self.gate[kind].wait()
            self.n += 1
            pause = min(20.0, 1.5 * 2 ** i)
            try:
                r = await self.c.get(BASE[kind] + path, params=params)
            except httpx.HTTPError as exc:
                self._fail(f"{kind}{path}: {type(exc).__name__}")
                await asyncio.sleep(pause)
                continue
            if r.status_code == 200:
                try:
                    d = r.json()
                except ValueError:
                    self._fail(f"{kind}{path}: ответ не разобрать")
                    await asyncio.sleep(pause)
                    continue
                self.last_ok = time.time()
                return d
            if r.status_code in (400, 404, 422):
                raise ApiError(r.status_code, f"{kind}{path}: {r.text[:150]}")
            self._fail(f"{kind}{path}: код {r.status_code}")
            try:
                pause = max(pause, float(r.headers.get("Retry-After") or 0))
            except ValueError:
                pass
            await asyncio.sleep(min(60.0, pause))
        raise ApiError(0, f"{kind}{path}: нет ответа ({self.last_err})")

    # ------------------------------------------------------------- data-api ---
    async def _pages(self, path: str, params: list, max_rows: int) -> tuple[list, bool]:
        """Все строки по курсору. Второе значение — True, если упёрлись в max_rows и взяли не всё."""
        out: list = []
        cur = None
        while True:
            d = await self.get("data", path, params + ([("cursor", cur)] if cur else []))
            rows = d.get("data") or []
            out += rows
            cur = (d.get("pagination") or {}).get("next_cursor")
            if not cur or not rows:
                return out, False
            if len(out) >= max_rows:
                return out, True

    async def trades_user(self, w: str, start: int, max_rows: int = 5000) -> tuple[list, bool]:
        """Сделки кошелька с момента start (мельче $1 не нужны), новые — первыми."""
        q = [("user", w), ("taker_only", "false"), ("filter_type", "CASH"), ("filter_amount", "1"),
             ("start", str(int(start))), ("limit", "500")]
        rows, cut = await self._pages("/trades", q, max_rows)
        return [r for r in rows if (r.get("proxy_wallet") or w) == w], cut

    async def positions(self, w: str, max_rows: int = 6000) -> list:
        """Открытые позиции кошелька."""
        rows, _ = await self._pages("/positions", [("user", w), ("status", "OPEN"), ("limit", "1000")], max_rows)
        return [r for r in rows if (r.get("proxy_wallet") or w) == w]

    async def trades_markets(self, conds: list[str], max_rows: int = 1_500_000):
        """Все сделки рынков (до 20 штук), страницами."""
        q = [("condition", ",".join(conds)), ("taker_only", "false"), ("filter_type", "CASH"), ("filter_amount", "1"),
             ("side", "BUY"), ("limit", "1000")]
        cur, n = None, 0
        while True:
            d = await self.get("data", "/trades", q + ([("cursor", cur)] if cur else []))
            rows = d.get("data") or []
            yield rows
            n += len(rows)
            cur = (d.get("pagination") or {}).get("next_cursor")
            if not cur or not rows or n >= max_rows:
                return

    # ---------------------------------------------------------------- gamma ---
    async def events_by_slug(self, slugs: list[str]) -> list:
        out = []
        for i in range(0, len(slugs), 20):
            d = await self.get("gamma", "/events", [("slug", s) for s in slugs[i:i + 20]])
            out += d if isinstance(d, list) else d.get("events") or []
        return out

    async def events(self, tag: int, closed: bool, end_min: str | None = None, vol_min: int | None = None):
        """События метки, страницами по 20: внутри каждого — все его рынки, большая страница заняла бы десятки мегабайт памяти."""
        q = [("tag_id", str(tag)), ("closed", "true" if closed else "false"), ("limit", "20")]
        if end_min:
            q.append(("end_date_min", end_min))
        if vol_min:
            q.append(("volume_min", str(vol_min)))
        cur = None
        while True:
            d = await self.get("gamma", "/events/keyset", q + ([("after_cursor", cur)] if cur else []))
            ev = d.get("events") or []
            yield ev
            cur = d.get("next_cursor")
            if not cur or not ev:
                return

    async def markets(self, conds: list[str], closed: bool) -> list:
        out = []
        for i in range(0, len(conds), 20):
            q = [("limit", "100")] + [("condition_ids", c) for c in conds[i:i + 20]] + ([("closed", "true")] if closed else [])
            d = await self.get("gamma", "/markets/keyset", q)
            out += d.get("markets") or []
        return out

    # ----------------------------------------------------------------- clob ---
    async def book(self, token: str) -> dict | None:
        """Стакан исхода: asks — от дешёвых к дорогим, bids — от дорогих к дешёвым. None — стакана нет (рынок закрыт)."""
        try:
            d = await self.get("clob", "/book", [("token_id", token)])
        except ApiError as exc:
            if exc.code in (400, 404):
                return None
            raise
        lv = lambda k, rev: sorted(((float(x["price"]), float(x["size"])) for x in d.get(k) or []), reverse=rev)
        return {"asks": lv("asks", False), "bids": lv("bids", True)}
