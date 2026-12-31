"""
Копи-бот: тест без денег.

Фоновые задачи:
  watch   — раз в минуту новые сделки специалистов (src/watcher.py), сигналы и правила — src/engine.py;
  look    — стаканы по сигналам: ждём цену, «покупаем», записываем, как цена шла дальше;
  settle  — итоги открытых ставок, раз в 10 минут;
  base    — раз в сутки дочитывает закрытые события; первого числа пересобирает список специалистов (src/specialists.py);
  report  — сводка за сутки;
  health  — предупреждает, если Polymarket не отвечает;
  tg      — меню и сообщения. Нет Telegram — бот всё равно работает и пишет в лог.
"""
from __future__ import annotations
import asyncio
import datetime as dt
import logging
import time
from zoneinfo import ZoneInfo

from telegram.error import InvalidToken, TelegramError

import config
from src import reporting, specialists, storage as S, telegram_ui as ui
from src.api import Api
from src.engine import Engine
from src.watcher import Watcher, day_of

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
for _n in ("httpx", "httpcore", "telegram", "telegram.ext"):       # их INFO печатает адреса запросов, а в адресе Telegram — токен бота
    logging.getLogger(_n).setLevel(logging.WARNING)
log = logging.getLogger("copybot")
_tz = ZoneInfo(config.TZ)


def local(now: float) -> dt.datetime:
    return dt.datetime.fromtimestamp(now, _tz)


class Bot:
    def __init__(self, api=None):
        self.api = api or Api()
        self.engine = Engine(self.api, ui.on_bet)
        self.watcher = Watcher(self.api, self.engine)
        self.ask_update = asyncio.Event()
        self.updating = False
        self.down = False

    def start_state(self, now: float) -> None:
        if S.get("first_run") is None:
            S.put("first_run", int(now))
        if not S.one("SELECT 1 FROM watch LIMIT 1"):
            r = specialists.refresh_list(now)
            log.info("Список специалистов: %d", r["all"])
        self.watcher.load_conds()
        n = self.engine.restore(now)
        if n:
            log.info("Подняты сигналы после перезапуска: %d", n)
        ui.BOT.update(watcher=self.watcher, engine=self.engine, api=self.api, update=self.request_update)

    def request_update(self) -> bool:
        if self.updating or self.ask_update.is_set():
            return False
        self.ask_update.set()
        return True

    # ------------------------------------------------------------- задачи ---
    async def loop(self, name: str, step, pause: float) -> None:
        """Вечный цикл: сбой одного шага не останавливает бота."""
        while True:
            t = time.monotonic()
            try:
                await step()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("Сбой в задаче %s", name)
                await asyncio.sleep(5)
            await asyncio.sleep(max(.5, pause - (time.monotonic() - t)))

    async def watch(self) -> None:
        was = self.api.n
        n = await self.watcher.cycle()
        S.day_add(day_of(time.time()), reqs=self.api.n - was)
        if n:
            log.info("Новых сигналов: %d", n)

    async def look(self) -> None:
        await self.engine.due()

    async def settle(self) -> None:
        n = await self.engine.settle()
        if n:
            log.info("Закрыто ставок: %d", n)

    async def base(self) -> None:
        now = time.time()
        d = local(now)
        today = d.strftime("%Y-%m-%d")
        manual = self.ask_update.is_set()
        if not manual and (d.hour < config.BASE_HOUR or S.get("base_day") == today):
            return
        self.updating = True
        try:
            r = await specialists.update_base(self.api, now, deep=manual or d.weekday() == 0)
            S.put("base_day", today)
            S.prune(now)
            if manual or S.get("list_month") != d.strftime("%Y-%m"):
                await self.new_list(now, r)
        except Exception as exc:  # noqa: BLE001
            log.exception("База специалистов не обновилась")
            if manual:
                await ui.notify(f"⚠️ Список не обновился: {ui.esc(str(exc)[:300])}. Старый список работает дальше, попробую ещё раз ночью.")
            else:
                await asyncio.sleep(1800)
        finally:
            self.updating = False
            if manual:
                self.ask_update.clear()

    async def new_list(self, now: float, r: dict) -> None:
        x = specialists.refresh_list(now)
        lines = [f"👥 <b>Список специалистов обновлён</b>: {x['all']} (новых {len(x['new'])}, выбыли {len(x['gone'])}). Дочитано событий: {r['events']}."]
        for nm, ks in (("Новые", x["new"]), ("Выбыли", x["gone"])):
            if ks:
                lines.append(f"{nm}: " + ", ".join(f"{config.SECTIONS[s].icon} {ui.person(w)}" for w, s in ks[:15]) + (f" и ещё {len(ks) - 15}" if len(ks) > 15 else ""))
        await ui.notify("\n".join(lines))

    async def report(self) -> None:
        now = time.time()
        d = local(now)
        today = d.strftime("%Y-%m-%d")
        if d.hour != config.REPORT_HOUR or S.get("report_day") == today:
            return
        if S.get("notify") != "off" and S.one("SELECT 1 FROM signals LIMIT 1"):
            await ui.notify(reporting.daily_text(now))      # не ушло — попробуем через минуту, пока идёт этот час
        S.put("report_day", today)

    async def health(self) -> None:
        w, now = self.watcher, time.time()
        if w.busy or not w.last_ok:
            return
        late = now - w.last_ok
        if late > 900 and not self.down:
            self.down = True
            await ui.notify(f"⚠️ Polymarket не отвечает уже {ui.ago(late)}: {ui.esc(self.api.last_err)}. Продолжаю пробовать, сделки потом дочитаю.")
        elif late < 300 and self.down:
            self.down = False
            await ui.notify("✅ Связь с Polymarket восстановилась, пропущенные сделки дочитаны.")

    async def tg(self) -> None:
        """Telegram: при сбое сети пробуем снова, торговый тест при этом идёт."""
        if not config.TELEGRAM_BOT_TOKEN:
            log.warning("TELEGRAM_BOT_TOKEN не задан: работаю без Telegram")
            await asyncio.Event().wait()
        hello = False
        while True:
            app = ui.build_app()
            try:
                async with app:
                    await app.start()
                    try:
                        await app.updater.start_polling()
                        if not hello:
                            hello = True
                            try:
                                await ui.notify(ui.startup_text(), markup=ui.main_markup())
                            except TelegramError as exc:
                                log.warning("Стартовое сообщение не ушло: %s", exc)
                        await asyncio.Event().wait()
                    finally:
                        if app.updater.running:
                            await app.updater.stop()
                        await app.stop()
            except InvalidToken:
                log.error("Telegram не принял TELEGRAM_BOT_TOKEN: проверь переменную")
                await asyncio.sleep(300)
            except TelegramError as exc:
                log.warning("Telegram не отвечает: %s", exc)
                await asyncio.sleep(15)
            except Exception:  # noqa: BLE001 — меню не должно останавливать тест
                log.exception("Telegram: неожиданный сбой")
                await asyncio.sleep(30)

    async def run(self) -> None:
        self.start_state(time.time())
        jobs = [self.tg(), self.loop("watch", self.watch, config.POLL_SEC), self.loop("look", self.look, 3), self.loop("settle", self.settle, config.SETTLE_SEC),
                self.loop("base", self.base, 20), self.loop("report", self.report, 60), self.loop("health", self.health, 60)]
        await asyncio.gather(*jobs)


async def main() -> None:
    S.init()
    log.info("Копи-бот v%s, база %s%s", config.VERSION, config.DB_FILE, " (новая)" if S.WAS_NEW else "")
    await Bot().run()


if __name__ == "__main__":
    asyncio.run(main())
