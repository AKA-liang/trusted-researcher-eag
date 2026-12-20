from datetime import date

import httpx
import pytest

from trusted_researcher.acquisition.vertical_connectors import (
    NominatimConnector,
    OpenMeteoConnector,
    SECEDGARConnector,
    TheSportsDBConnector,
    VerticalKind,
)


@pytest.mark.asyncio
async def test_open_meteo_place_to_forecast_pipeline() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/search":
            return httpx.Response(
                200,
                json={"results": [{"name": "Shanghai", "latitude": 31.23, "longitude": 121.47, "timezone": "Asia/Shanghai"}]},
            )
        assert request.url.params["latitude"] == "31.23"
        return httpx.Response(
            200,
            json={
                "latitude": 31.23,
                "longitude": 121.47,
                "timezone": "Asia/Shanghai",
                "generationtime_ms": 0.4,
                "daily": {
                    "time": ["2026-07-21"],
                    "temperature_2m_max": [35.0],
                    "temperature_2m_min": [27.0],
                },
                "hourly": {"time": ["2026-07-21T00:00"]},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        connector = OpenMeteoConnector(
            client,
            geocoding_endpoint="https://geo.test/v1/search",
            forecast_endpoint="https://weather.test/v1/forecast",
        )
        locations, forecast = await connector.weather_for_place("Shanghai")
    assert locations.vertical == VerticalKind.LOCAL
    assert forecast.vertical == VerticalKind.WEATHER
    assert forecast.records[0]["temperature_2m_max"] == 35.0
    assert forecast.diagnostics["hourly_record_count"] == 1


@pytest.mark.asyncio
async def test_nominatim_sends_identifying_user_agent_and_keeps_address_details() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["User-Agent"] == "research@example.test"
        assert request.url.params["addressdetails"] == "1"
        return httpx.Response(200, json=[{"place_id": 1, "display_name": "The Bund", "lat": "31.24", "lon": "121.49"}])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await NominatimConnector(
            client, endpoint="https://nominatim.test/search", user_agent="research@example.test"
        ).search("The Bund")
    assert result.records[0]["place_id"] == 1
    assert "rate_limit" in result.diagnostics["usage_policy"]


@pytest.mark.asyncio
async def test_sec_ticker_resolution_and_company_facts_are_primary_records() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["User-Agent"] == "Research research@example.test"
        if request.url.path.endswith("company_tickers.json"):
            return httpx.Response(200, json={"0": {"ticker": "ACME", "cik_str": 1234, "title": "Acme"}})
        assert request.url.path.endswith("CIK0000001234.json")
        return httpx.Response(
            200,
            json={
                "entityName": "Acme",
                "facts": {
                    "us-gaap": {
                        "Revenue": {
                            "label": "Revenue",
                            "units": {"USD": [{"fy": 2025, "val": 125, "filed": "2026-02-01", "end": "2025-12-31"}]},
                        }
                    }
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await SECEDGARConnector(
            client,
            user_agent="Research research@example.test",
            sec_base_url="https://sec.test",
            data_base_url="https://data.sec.test",
        ).company_facts(ticker="ACME")
    assert result.records[0]["concept"] == "Revenue"
    assert result.records[0]["val"] == 125
    assert result.diagnostics["source_kind"] == "primary_regulatory_xbrl"


@pytest.mark.asyncio
async def test_sports_event_search_redacts_key_from_persisted_source_url() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert "/secret-key/searchevents.php" in request.url.path
        return httpx.Response(200, json={"event": [{"idEvent": "1", "strEvent": "A vs B"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await TheSportsDBConnector(
            client, "secret-key", base_url="https://sports.test/api/v1/json"
        ).search_events("A vs B", event_date=date(2026, 7, 21))
    assert result.records[0]["idEvent"] == "1"
    assert "secret-key" not in result.source_url
    assert "{api_key}" in result.source_url
