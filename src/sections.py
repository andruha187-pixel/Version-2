"""К какому разделу относится событие — по его меткам. Порядок проверок тот же, что в расчёте на архиве."""
from __future__ import annotations
import re

from config import SECTIONS

_FIN = {"equities", "stocks", "finance", "commodities", "indicies", "forex", "treasuries", "ipo", "ipos"}
_POL = {"politics", "geopolitics"}
_ECO = {"economy", "fed", "fed-rates", "inflation", "macro-indicators"}
_TECH = {"tech", "ai", "big-tech", "science"}
_GEO = {"geopolitics", "middle-east", "ukraine", "iran", "israel", "macro-geopolitics"}
_ELE = {"elections", "global-elections", "primaries", "us-presidential-election", "world-elections"}
_PO2 = {"politics", "trump", "congress", "trump-cabinet", "courts"}
_CUL = {"pop-culture", "movies", "music", "awards", "celebrities", "box-office", "youtube", "reality-tv", "games"}


def classify(tags) -> str:
    """Раздел события: ключ из SECTIONS или пустая строка, если за таким не следим."""
    s = set(tags)
    if "weather" in s or "up-or-down" in s or s & {"sports", "esports"}:
        return ""
    if "mention-markets" in s:
        return "mentions"
    if s & {"tweets-markets", "earnings"}:
        return ""
    if s & _FIN and not s & _POL:
        return "finance"
    if s & _ECO:
        return ""
    if s & {"crypto", "crypto-prices"} and not s & _POL:
        return ""
    if s & _TECH and not s & _POL:
        return "tech"
    if s & _GEO or s & _ELE or s & _PO2:
        return ""
    return "culture" if s & _CUL else ""


# События, которые точно не наши: их слаги не спрашиваем у биржи (таких у некоторых кошельков сотни в день).
# В архиве ни одно событие четырёх разделов под эти шаблоны не попало.
_ALIEN = re.compile(r"-updown-\d+[mh]-\d+$|^(highest|lowest)-temperature-|"
                    r"^(nba|nfl|mlb|nhl|cfb|cbb|cwbb|wnba|cs2|lol|dota2|val|epl|ucl|uel|lal|bun|sea|fl1|mls|atp|wta|ufc|itf)-.+-\d{4}-\d{2}-\d{2}")


def alien(slug: str) -> bool:
    return bool(_ALIEN.search(slug or ""))


def sec_name(key: str) -> str:
    s = SECTIONS.get(key)
    return f"{s.icon} {s.name}" if s else key
