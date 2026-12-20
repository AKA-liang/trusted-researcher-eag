"""Deterministic public market-history routes derived from explicit identifiers."""

from __future__ import annotations

from dataclasses import dataclass
import calendar
from datetime import UTC, date, datetime, timedelta
import re
from urllib.parse import urlencode


_EXCHANGE_SUFFIXES = {
    "KRX": ".KS",
    "KOSPI": ".KS",
    "KOSDAQ": ".KQ",
    "SSE": ".SS",
    "SHSE": ".SS",
    "SZSE": ".SZ",
    "HKEX": ".HK",
    "TSE": ".T",
    "NASDAQ": "",
    "NYSE": "",
    "AMEX": "",
}
_IDENTIFIER = re.compile(
    r"(?i)(?<![A-Z0-9])(" + "|".join(_EXCHANGE_SUFFIXES) + r")\s*[:：]?\s*([A-Z0-9.]{1,12})(?![A-Z0-9])"
)
_PRICE_MARKERS = (
    "share price",
    "stock price",
    "price history",
    "historical price",
    "drawdown",
    "股价",
    "股票价格",
    "历史价格",
    "涨跌",
    "回撤",
    "峰值",
    "谷值",
)


@dataclass(frozen=True, slots=True)
class MarketDataRoute:
    exchange: str
    identifier: str
    symbol: str
    url: str
    start_date: date
    end_date: date
    provider: str = "yahoo_finance_chart"


def _utc_epoch(day: date) -> int:
    return int(datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp())


def _subtract_months(day: date, months: int) -> date:
    total = day.year * 12 + day.month - 1 - months
    year, month_index = divmod(total, 12)
    month = month_index + 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def derive_market_data_routes(
    question: str,
    *,
    as_of: date,
    subject_entities: list[str] | tuple[str, ...] = (),
) -> tuple[MarketDataRoute, ...]:
    """Return routes when a price need and an intake-verified identifier are present.

    The price requirement must still come from the question.  Exchange identifiers may come
    from the question or the auditable scope card; this avoids losing a ticker that intake
    resolved before planning without guessing identifiers inside the connector.
    """

    lowered = question.casefold()
    if not any(marker in lowered for marker in _PRICE_MARKERS):
        return ()
    start_date = as_of - timedelta(days=365)
    month_match = re.search(r"(?:past|previous|过去|近)\s*(\d{1,3})\s*(?:months?|个月|月)", lowered)
    year_match = re.search(r"(?:past|previous|过去|近)\s*(\d{1,2})\s*(?:years?|年)", lowered)
    if month_match:
        months = max(1, min(int(month_match.group(1)), 120))
        start_date = _subtract_months(as_of, months)
    elif year_match:
        years = max(1, min(int(year_match.group(1)), 10))
        start_date = _subtract_months(as_of, years * 12)
    # Chart period2 is exclusive. Include the as-of trading session.
    end_date = as_of + timedelta(days=1)
    routes: list[MarketDataRoute] = []
    seen: set[str] = set()
    identifier_corpus = "\n".join((question, *subject_entities))
    for match in _IDENTIFIER.finditer(identifier_corpus):
        exchange = match.group(1).upper()
        identifier = match.group(2).upper()
        if exchange == "HKEX" and identifier.isdigit():
            identifier = identifier.zfill(4)
        symbol = f"{identifier}{_EXCHANGE_SUFFIXES[exchange]}"
        if symbol in seen:
            continue
        seen.add(symbol)
        if exchange in {"KRX", "KOSPI", "KOSDAQ"}:
            params = urlencode(
                {
                    "startDateTime": f"{start_date:%Y%m%d}0000",
                    "endDateTime": f"{as_of:%Y%m%d}2359",
                }
            )
            url = (
                f"https://api.stock.naver.com/chart/domestic/item/{identifier}/day?{params}"
            )
            provider = "naver_finance_chart"
        else:
            # No robots-compatible unauthenticated route is currently known for
            # these exchanges. Do not silently fall back to Yahoo/Stooq endpoints
            # whose robots policies disallow this agent.
            continue
        routes.append(
            MarketDataRoute(
                exchange=exchange,
                identifier=identifier,
                symbol=symbol,
                url=url,
                start_date=start_date,
                end_date=as_of,
                provider=provider,
            )
        )
    return tuple(routes)
