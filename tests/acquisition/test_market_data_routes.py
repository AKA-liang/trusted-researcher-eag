from datetime import date

from trusted_researcher.acquisition.market_data_routes import derive_market_data_routes


def test_explicit_krx_identifier_and_price_request_produces_replayable_chart_route() -> None:
    routes = derive_market_data_routes(
        "调查 SK hynix（KRX: 000660）过去12个月股价、峰值、谷值和回撤",
        as_of=date(2026, 7, 22),
    )
    assert len(routes) == 1
    route = routes[0]
    assert route.symbol == "000660.KS"
    assert route.start_date == date(2025, 7, 22)
    assert route.end_date == date(2026, 7, 22)
    assert route.provider == "naver_finance_chart"
    assert route.url.startswith(
        "https://api.stock.naver.com/chart/domestic/item/000660/day?"
    )
    assert "startDateTime=202507220000" in route.url


def test_company_name_without_explicit_market_identifier_does_not_guess_a_symbol() -> None:
    assert derive_market_data_routes(
        "调查海力士最近的股价波动", as_of=date(2026, 7, 22)
    ) == ()


def test_scope_card_identifier_can_unlock_route_without_guessing() -> None:
    routes = derive_market_data_routes(
        "Investigate the company's stock price volatility",
        as_of=date(2026, 7, 22),
        subject_entities=["SK hynix", "KRX: 000660"],
    )
    assert len(routes) == 1
    assert routes[0].provider == "naver_finance_chart"
    assert routes[0].identifier == "000660"


def test_non_price_question_does_not_create_finance_route() -> None:
    assert derive_market_data_routes(
        "总结 KRX: 000660 的隐私政策", as_of=date(2026, 7, 22)
    ) == ()
