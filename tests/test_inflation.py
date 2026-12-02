"""Tests for ``tools.inflation``."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import httpx
import pytest
import respx

from mcp_cbr_rates import client
from mcp_cbr_rates.errors import CbrApiError, CbrParseError, CbrValidationError
from mcp_cbr_rates.tools import inflation

from .conftest import load_fixture


@pytest.fixture(autouse=True)
def compact_fixture_start(monkeypatch) -> None:
    # Keep unit fixtures short. The upstream history starts in September 2013.
    monkeypatch.setattr(client, "INFLATION_FROM", date(2025, 10, 1))


@pytest.mark.asyncio
async def test_inflation_happy_path_filters_by_year(tool_ctx) -> None:
    html = load_fixture("inflation.html")
    with respx.mock(base_url="https://www.cbr.ru") as router:
        route = router.get("/hd_base/infl/").mock(
            return_value=httpx.Response(200, content=html)
        )
        data = await inflation(tool_ctx, year_from=2026, year_to=2026)
        assert dict(route.calls.last.request.url.params) == {
            "UniDbQuery.From": "01.10.2025",
            "UniDbQuery.Posted": "True",
            "UniDbQuery.To": date.today().strftime("%d.%m.%Y"),
        }
    assert len(data.points) == 3
    assert {p.month for p in data.points} == {1, 2, 3}
    march = next(p for p in data.points if p.month == 3)
    assert march.cpi_yoy_pct == Decimal("10.34")


@pytest.mark.asyncio
async def test_inflation_accepts_current_numeric_month_format(tool_ctx, monkeypatch) -> None:
    monkeypatch.setattr(client, "INFLATION_FROM", date(2026, 5, 1))
    html = b"""
    <table class="data">
      <tr><th>Date</th><th>Target</th><th>Key rate</th><th>Inflation</th></tr>
      <tr><td>06.2026</td><td>4,00</td><td>14,25</td><td>6,02</td></tr>
      <tr><td>05.2026</td><td></td><td>14,50</td><td>5,31</td></tr>
    </table>
    """
    with respx.mock(base_url="https://www.cbr.ru") as router:
        router.get("/hd_base/infl/").mock(
            return_value=httpx.Response(200, content=html)
        )
        data = await inflation(tool_ctx, year_from=2026, year_to=2026)

    assert [(point.month, point.cpi_yoy_pct) for point in data.points] == [
        (5, Decimal("5.31")),
        (6, Decimal("6.02")),
    ]


@pytest.mark.asyncio
async def test_inflation_raises_when_table_format_is_unrecognized(tool_ctx) -> None:
    html = b'<table class="data"><tr><td>unexpected</td><td>1</td><td>2</td></tr></table>'
    with respx.mock(base_url="https://www.cbr.ru") as router:
        router.get("/hd_base/infl/").mock(
            return_value=httpx.Response(200, content=html)
        )
        with pytest.raises(CbrParseError, match="no recognizable monthly observations"):
            await inflation(tool_ctx, year_from=2026, year_to=2026)


@pytest.mark.asyncio
async def test_inflation_returns_full_range_when_unspecified(tool_ctx) -> None:
    html = load_fixture("inflation.html")
    with respx.mock(base_url="https://www.cbr.ru") as router:
        router.get("/hd_base/infl/").mock(
            return_value=httpx.Response(200, content=html)
        )
        data = await inflation(tool_ctx, year_from=2025, year_to=2026)
    assert len(data.points) == 6
    assert data.points[0].year == 2025
    assert data.points[-1].year == 2026


@pytest.mark.asyncio
async def test_inflation_inverted_years_raises_validation_error(tool_ctx) -> None:
    with pytest.raises(CbrValidationError):
        await inflation(tool_ctx, year_from=2026, year_to=2024)


@pytest.mark.asyncio
async def test_inflation_5xx_raises_api_error(tool_ctx) -> None:
    with respx.mock(base_url="https://www.cbr.ru") as router:
        router.get("/hd_base/infl/").mock(
            return_value=httpx.Response(500, content=b"err")
        )
        with pytest.raises(CbrApiError):
            await inflation(tool_ctx, year_from=2026, year_to=2026)


@pytest.mark.asyncio
async def test_inflation_caches_full_dataset(tool_ctx) -> None:
    html = load_fixture("inflation.html")
    with respx.mock(base_url="https://www.cbr.ru") as router:
        route = router.get("/hd_base/infl/").mock(
            return_value=httpx.Response(200, content=html)
        )
        await inflation(tool_ctx, year_from=2026, year_to=2026)
        await inflation(tool_ctx, year_from=2025, year_to=2025)
    assert route.call_count == 1


@pytest.mark.asyncio
async def test_inflation_filters_out_years_outside_range(tool_ctx) -> None:
    html = load_fixture("inflation.html")
    with respx.mock(base_url="https://www.cbr.ru") as router:
        router.get("/hd_base/infl/").mock(
            return_value=httpx.Response(200, content=html)
        )
        data = await inflation(tool_ctx, year_from=2030, year_to=2031)
        before_history = await inflation(tool_ctx, year_from=2006, year_to=2010)
    assert data.points == []
    assert before_history.points == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "error"),
    [
        ("drop_first_month", "did not include the start"),
        ("drop_interior_month", "incomplete monthly range"),
        ("duplicate_month", "duplicate month"),
        ("invalid_value", "invalid monthly observation"),
        ("missing_table_end", "no recognizable monthly observations"),
    ],
)
async def test_inflation_rejects_incomplete_history(tool_ctx, change, error) -> None:
    text = load_fixture("inflation.html").decode()
    if change == "missing_table_end":
        html = text.split("</table>")[0]
    elif change == "invalid_value":
        html = text.replace("10,34", "Нет данных")
    else:
        month = "октябрь" if change == "drop_first_month" else "ноябрь"
        row = next(line for line in text.splitlines() if month in line)
        replacement = row + "\n" + row if change == "duplicate_month" else ""
        html = text.replace(row, replacement)
    with respx.mock(base_url="https://www.cbr.ru") as router:
        router.get("/hd_base/infl/").mock(
            return_value=httpx.Response(200, content=html.encode())
        )
        with pytest.raises(CbrParseError, match=error):
            await inflation(tool_ctx, year_from=2025, year_to=2026)
    assert await tool_ctx.history_cache.get("inflation:full") is None


@pytest.mark.asyncio
async def test_inflation_fails_when_body_exceeds_budget(tool_ctx, monkeypatch) -> None:
    monkeypatch.setattr(client, "_INFLATION_MAX_BYTES", 16)
    with respx.mock(base_url="https://www.cbr.ru") as router:
        router.get("/hd_base/infl/").mock(
            return_value=httpx.Response(200, content=load_fixture("inflation.html"))
        )
        with pytest.raises(CbrParseError, match="response size limit"):
            await inflation(tool_ctx, year_from=2025, year_to=2026)
