"""Structured finance, weather, sports, and local-data connectors."""

from __future__ import annotations

from datetime import UTC, date, datetime
from enum import StrEnum
import os
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, Field


class VerticalKind(StrEnum):
    FINANCE = "finance"
    WEATHER = "weather"
    SPORTS = "sports"
    LOCAL = "local"


class VerticalConnectorError(RuntimeError):
    def __init__(self, code: str, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


class StructuredVerticalResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    vertical: VerticalKind
    provider: str
    operation: str
    source_url: str
    retrieved_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    records: list[dict[str, Any]]
    raw_payload: dict[str, Any] | list[Any]
    diagnostics: dict[str, Any] = Field(default_factory=dict)


def _json(response: httpx.Response, provider: str) -> dict[str, Any] | list[Any]:
    if response.status_code >= 400:
        code = "rate_limited" if response.status_code == 429 else "authentication_failed" if response.status_code in {401, 403} else "provider_http_error"
        raise VerticalConnectorError(code, f"{provider} HTTP {response.status_code}", status_code=response.status_code)
    try:
        payload = response.json()
    except ValueError as error:
        raise VerticalConnectorError("invalid_json", f"{provider} returned invalid JSON") from error
    if not isinstance(payload, (dict, list)):
        raise VerticalConnectorError("invalid_payload", f"{provider} returned a non-object payload")
    return payload


class OpenMeteoConnector:
    provider = "open_meteo"

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        geocoding_endpoint: str = "https://geocoding-api.open-meteo.com/v1/search",
        forecast_endpoint: str = "https://api.open-meteo.com/v1/forecast",
    ) -> None:
        self.client = client
        self.geocoding_endpoint = geocoding_endpoint
        self.forecast_endpoint = forecast_endpoint

    async def geocode(
        self,
        name: str,
        *,
        language: str = "en",
        country_code: str | None = None,
        count: int = 10,
    ) -> StructuredVerticalResult:
        params: dict[str, Any] = {"name": name, "count": min(max(count, 1), 100), "language": language, "format": "json"}
        if country_code:
            params["countryCode"] = country_code.upper()
        response = await self.client.get(self.geocoding_endpoint, params=params, timeout=30)
        payload = _json(response, self.provider)
        assert isinstance(payload, dict)
        records = [item for item in payload.get("results") or [] if isinstance(item, dict)]
        return StructuredVerticalResult(
            vertical=VerticalKind.LOCAL,
            provider=self.provider,
            operation="geocode",
            source_url=str(response.url),
            records=records,
            raw_payload=payload,
            diagnostics={"result_count": len(records), "coordinate_system": "WGS84"},
        )

    async def forecast(
        self,
        latitude: float,
        longitude: float,
        *,
        timezone: str = "auto",
        forecast_days: int = 7,
        hourly: tuple[str, ...] = ("temperature_2m", "precipitation_probability", "weather_code", "wind_speed_10m"),
        daily: tuple[str, ...] = ("weather_code", "temperature_2m_max", "temperature_2m_min", "precipitation_sum"),
    ) -> StructuredVerticalResult:
        params = {
            "latitude": latitude,
            "longitude": longitude,
            "timezone": timezone,
            "forecast_days": min(max(forecast_days, 1), 16),
            "hourly": ",".join(hourly),
            "daily": ",".join(daily),
        }
        response = await self.client.get(self.forecast_endpoint, params=params, timeout=30)
        payload = _json(response, self.provider)
        assert isinstance(payload, dict)
        daily_payload = payload.get("daily") or {}
        daily_times = daily_payload.get("time") or [] if isinstance(daily_payload, dict) else []
        records: list[dict[str, Any]] = []
        for index, day in enumerate(daily_times):
            record = {"time": day}
            for key, values in daily_payload.items():
                if key == "time" or not isinstance(values, list):
                    continue
                record[key] = values[index] if index < len(values) else None
            records.append(record)
        return StructuredVerticalResult(
            vertical=VerticalKind.WEATHER,
            provider=self.provider,
            operation="forecast",
            source_url=str(response.url),
            records=records,
            raw_payload=payload,
            diagnostics={
                "latitude": payload.get("latitude"),
                "longitude": payload.get("longitude"),
                "timezone": payload.get("timezone"),
                "daily_record_count": len(records),
                "hourly_record_count": len((payload.get("hourly") or {}).get("time") or []),
                "model_generation_time_ms": payload.get("generationtime_ms"),
            },
        )

    async def weather_for_place(self, name: str, *, language: str = "en", country_code: str | None = None, forecast_days: int = 7) -> tuple[StructuredVerticalResult, StructuredVerticalResult]:
        locations = await self.geocode(name, language=language, country_code=country_code, count=5)
        if not locations.records:
            raise VerticalConnectorError("location_not_found", f"Open-Meteo found no location for: {name}")
        location = locations.records[0]
        forecast = await self.forecast(
            float(location["latitude"]),
            float(location["longitude"]),
            timezone=str(location.get("timezone") or "auto"),
            forecast_days=forecast_days,
        )
        return locations, forecast


class NominatimConnector:
    provider = "openstreetmap_nominatim"

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        endpoint: str = "https://nominatim.openstreetmap.org/search",
        user_agent: str | None = None,
    ) -> None:
        self.client = client
        self.endpoint = endpoint
        self.user_agent = user_agent or os.environ.get("NOMINATIM_USER_AGENT", "trusted-researcher-local-dev/0.1")

    async def search(
        self,
        query: str,
        *,
        limit: int = 10,
        country_codes: tuple[str, ...] = (),
    ) -> StructuredVerticalResult:
        params: dict[str, Any] = {
            "q": query,
            "format": "jsonv2",
            "addressdetails": 1,
            "extratags": 1,
            "namedetails": 1,
            "limit": min(max(limit, 1), 50),
        }
        if country_codes:
            params["countrycodes"] = ",".join(code.casefold() for code in country_codes)
        response = await self.client.get(
            self.endpoint,
            params=params,
            headers={"User-Agent": self.user_agent},
            timeout=30,
        )
        payload = _json(response, self.provider)
        assert isinstance(payload, list)
        records = [item for item in payload if isinstance(item, dict)]
        return StructuredVerticalResult(
            vertical=VerticalKind.LOCAL,
            provider=self.provider,
            operation="place_search",
            source_url=str(response.url),
            records=records,
            raw_payload=payload,
            diagnostics={
                "result_count": len(records),
                "coordinate_system": "WGS84",
                "usage_policy": "caller_must_cache_and_rate_limit_public_instance",
            },
        )


class SECEDGARConnector:
    provider = "sec_edgar"

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        user_agent: str | None = None,
        sec_base_url: str = "https://www.sec.gov",
        data_base_url: str = "https://data.sec.gov",
    ) -> None:
        self.client = client
        self.user_agent = user_agent or os.environ.get("SEC_USER_AGENT", "TrustedResearcher local-dev research@example.invalid")
        self.sec_base_url = sec_base_url.rstrip("/")
        self.data_base_url = data_base_url.rstrip("/")

    @property
    def headers(self) -> dict[str, str]:
        return {"User-Agent": self.user_agent, "Accept-Encoding": "gzip, deflate", "Host": url_host(self.data_base_url)}

    async def resolve_ticker(self, ticker: str) -> dict[str, Any]:
        endpoint = f"{self.sec_base_url}/files/company_tickers.json"
        response = await self.client.get(endpoint, headers={"User-Agent": self.user_agent}, timeout=30)
        payload = _json(response, self.provider)
        assert isinstance(payload, dict)
        normalized = ticker.strip().casefold()
        for item in payload.values():
            if isinstance(item, dict) and str(item.get("ticker", "")).casefold() == normalized:
                return item
        raise VerticalConnectorError("ticker_not_found", f"SEC ticker not found: {ticker}")

    async def company_facts(self, *, ticker: str | None = None, cik: str | int | None = None) -> StructuredVerticalResult:
        if cik is None:
            if not ticker:
                raise ValueError("ticker or cik is required")
            company = await self.resolve_ticker(ticker)
            cik = company["cik_str"]
        cik_value = f"{int(cik):010d}"
        endpoint = f"{self.data_base_url}/api/xbrl/companyfacts/CIK{cik_value}.json"
        response = await self.client.get(endpoint, headers={"User-Agent": self.user_agent}, timeout=60)
        payload = _json(response, self.provider)
        assert isinstance(payload, dict)
        records: list[dict[str, Any]] = []
        for taxonomy, concepts in (payload.get("facts") or {}).items():
            if not isinstance(concepts, dict):
                continue
            for concept, fact in concepts.items():
                if not isinstance(fact, dict):
                    continue
                for unit, values in (fact.get("units") or {}).items():
                    if not isinstance(values, list):
                        continue
                    for value in values:
                        if not isinstance(value, dict):
                            continue
                        records.append(
                            {
                                "taxonomy": taxonomy,
                                "concept": concept,
                                "label": fact.get("label"),
                                "unit": unit,
                                **value,
                            }
                        )
        records.sort(key=lambda item: (str(item.get("filed", "")), str(item.get("end", ""))), reverse=True)
        return StructuredVerticalResult(
            vertical=VerticalKind.FINANCE,
            provider=self.provider,
            operation="company_facts",
            source_url=endpoint,
            records=records,
            raw_payload=payload,
            diagnostics={
                "cik": cik_value,
                "entity_name": payload.get("entityName"),
                "fact_record_count": len(records),
                "source_kind": "primary_regulatory_xbrl",
            },
        )

    async def submissions(self, cik: str | int) -> StructuredVerticalResult:
        cik_value = f"{int(cik):010d}"
        endpoint = f"{self.data_base_url}/submissions/CIK{cik_value}.json"
        response = await self.client.get(endpoint, headers={"User-Agent": self.user_agent}, timeout=30)
        payload = _json(response, self.provider)
        assert isinstance(payload, dict)
        recent = (payload.get("filings") or {}).get("recent") or {}
        keys = [key for key, value in recent.items() if isinstance(value, list)] if isinstance(recent, dict) else []
        length = max((len(recent[key]) for key in keys), default=0)
        records = [{key: recent[key][index] if index < len(recent[key]) else None for key in keys} for index in range(length)]
        return StructuredVerticalResult(
            vertical=VerticalKind.FINANCE,
            provider=self.provider,
            operation="submissions",
            source_url=endpoint,
            records=records,
            raw_payload=payload,
            diagnostics={"cik": cik_value, "filing_count": len(records), "source_kind": "primary_regulatory_filing_index"},
        )


def url_host(value: str) -> str:
    from urllib.parse import urlsplit

    return urlsplit(value).hostname or "data.sec.gov"


class TheSportsDBConnector:
    provider = "the_sports_db"

    def __init__(self, client: httpx.AsyncClient, api_key: str | None = None, *, base_url: str = "https://www.thesportsdb.com/api/v1/json") -> None:
        self.client = client
        self.api_key = api_key or os.environ.get("THESPORTSDB_API_KEY", "123")
        self.base_url = base_url.rstrip("/")

    async def _get(self, endpoint: str, params: dict[str, Any], operation: str) -> StructuredVerticalResult:
        url = f"{self.base_url}/{self.api_key}/{endpoint}"
        response = await self.client.get(url, params=params, timeout=30)
        payload = _json(response, self.provider)
        assert isinstance(payload, dict)
        records: list[dict[str, Any]] = []
        for key in ("event", "events", "teams", "leagues"):
            value = payload.get(key)
            if isinstance(value, list):
                records.extend(item for item in value if isinstance(item, dict))
        # Never persist the key-bearing URL as provenance.
        source_url = f"{self.base_url}/{{api_key}}/{endpoint}?{response.url.query.decode(errors='replace')}"
        return StructuredVerticalResult(
            vertical=VerticalKind.SPORTS,
            provider=self.provider,
            operation=operation,
            source_url=source_url,
            records=records,
            raw_payload=payload,
            diagnostics={"result_count": len(records), "api_version": "v1", "free_key": self.api_key == "123"},
        )

    async def search_events(self, name: str, *, season: str | None = None, event_date: date | None = None) -> StructuredVerticalResult:
        params: dict[str, Any] = {"e": name}
        if season:
            params["s"] = season
        if event_date:
            params["d"] = event_date.isoformat()
        return await self._get("searchevents.php", params, "search_events")

    async def events_by_day(self, event_date: date, *, sport: str | None = None, league: str | None = None) -> StructuredVerticalResult:
        params: dict[str, Any] = {"d": event_date.isoformat()}
        if sport:
            params["s"] = sport
        if league:
            params["l"] = league
        return await self._get("eventsday.php", params, "events_by_day")
