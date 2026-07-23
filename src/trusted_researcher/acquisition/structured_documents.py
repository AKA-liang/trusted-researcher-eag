"""Deterministic normalization for public JSON, RSS/Atom, sitemap, and XML documents."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlsplit
from urllib.parse import urlencode

from lxml import etree, html as lxml_html


@dataclass(frozen=True, slots=True)
class StructuredDocument:
    kind: str
    markdown: bytes
    item_count: int
    discovery_only: bool
    truncated: bool = False


def _clean_markup(value: str) -> str:
    value = value.strip()
    if not value:
        return ""
    try:
        root = lxml_html.fromstring(f"<div>{value}</div>")
        return " ".join(" ".join(root.itertext()).split())
    except (TypeError, ValueError):
        return " ".join(value.split())


def _json_lines(value: Any, *, max_items: int) -> tuple[list[str], int, bool]:
    lines: list[str] = ["# Structured JSON response"]
    seen = 0
    truncated = False

    def visit(item: Any, path: str, depth: int) -> None:
        nonlocal seen, truncated
        if seen >= max_items:
            truncated = True
            return
        if depth > 12:
            lines.append(f"- {path}: [maximum depth reached]")
            seen += 1
            return
        if isinstance(item, dict):
            for key in sorted(item, key=lambda entry: str(entry)):
                visit(item[key], f"{path}.{key}" if path else str(key), depth + 1)
        elif isinstance(item, list):
            for index, child in enumerate(item):
                visit(child, f"{path}[{index}]", depth + 1)
        else:
            rendered = json.dumps(item, ensure_ascii=False) if item is not None else "null"
            lines.append(f"- {path or 'value'}: {rendered}")
            seen += 1

    visit(value, "", 0)
    return lines, seen, truncated


def _sse_official_document(value: Any, *, max_items: int) -> StructuredDocument | None:
    """Render SSE public API records with followable official links."""

    if not isinstance(value, dict) or value.get("sqlId") not in {
        "SH_XM_LB",
        "GP_COMMON_FILE_SEARCH",
    } and not any(key in value for key in ("result", "pageHelp")):
        return None
    records: list[Any] = []
    if isinstance(value.get("result"), list):
        records.extend(value["result"])
    page_help = value.get("pageHelp")
    if isinstance(page_help, dict) and isinstance(page_help.get("data"), list):
        records.extend(page_help["data"])
    records = [record for record in records if isinstance(record, dict)]
    if not records or not any(
        any(key in record for key in ("stockAuditNum", "auditId", "filePath", "URL"))
        for record in records
    ):
        return None

    lines = ["# Shanghai Stock Exchange official issuance/listing records"]
    emitted = 0
    for record in records[:max_items]:
        title = str(
            record.get("fileTitle")
            or record.get("title")
            or record.get("stockAuditName")
            or record.get("companyName")
            or "Official SSE record"
        )
        audit_id = str(record.get("stockAuditNum") or record.get("auditId") or "").strip()
        file_path = str(record.get("filePath") or record.get("URL") or "").strip()
        link = ""
        if file_path:
            if file_path.startswith("http://") or file_path.startswith("https://"):
                link = file_path
            elif file_path.startswith("/disclosure/announcement/"):
                link = f"https://static.sse.com.cn/stock{file_path}"
            else:
                link = f"https://static.sse.com.cn{file_path}"
        elif audit_id:
            link = (
                "https://query.sse.com.cn/commonSoaQuery.do?"
                + urlencode(
                    {
                        "sqlId": "GP_COMMON_FILE_SEARCH",
                        "auditId": audit_id,
                        "marketType": "1,2",
                        "isPagination": "false",
                    }
                )
            )
        lines.append(f"## [{title}]({link})" if link else f"## {title}")
        for key in (
            "stockAuditNum", "auditId", "currStatus", "registeResult", "updateDate",
            "fileUpdTime", "fileVersion", "fileTypeMap", "companyCode", "security_Code",
        ):
            if record.get(key) not in (None, ""):
                lines.append(f"- {key}: {record[key]}")
        emitted += 1
    return StructuredDocument(
        kind="sse_official_records",
        markdown=("\n".join(lines) + "\n").encode("utf-8"),
        item_count=emitted,
        discovery_only=False,
        truncated=len(records) > max_items,
    )


def _market_chart_document(value: Any, *, max_items: int) -> StructuredDocument | None:
    """Normalize Yahoo-compatible chart JSON into dated, auditable OHLC evidence."""

    if not isinstance(value, dict):
        return None
    chart = value.get("chart")
    if not isinstance(chart, dict) or not isinstance(chart.get("result"), list) or not chart["result"]:
        return None
    result = chart["result"][0]
    if not isinstance(result, dict):
        return None
    timestamps = result.get("timestamp")
    indicators = result.get("indicators")
    if not isinstance(timestamps, list) or not isinstance(indicators, dict):
        return None
    quotes = indicators.get("quote")
    if not isinstance(quotes, list) or not quotes or not isinstance(quotes[0], dict):
        return None
    quote = quotes[0]
    meta = result.get("meta") if isinstance(result.get("meta"), dict) else {}
    offset = int(meta.get("gmtoffset") or 0)
    local_timezone = timezone(timedelta(seconds=offset))
    rows: list[dict[str, Any]] = []
    for index, timestamp in enumerate(timestamps):
        if not isinstance(timestamp, (int, float)):
            continue
        record = {
            "date": datetime.fromtimestamp(timestamp, UTC).astimezone(local_timezone).date().isoformat(),
        }
        for field in ("open", "high", "low", "close", "volume"):
            values = quote.get(field)
            record[field] = values[index] if isinstance(values, list) and index < len(values) else None
        if record["close"] is not None:
            rows.append(record)
    if not rows:
        return None
    truncated = len(rows) > max_items
    rows = rows[:max_items]
    closes = [float(row["close"]) for row in rows]
    peak_index = max(range(len(rows)), key=lambda index: closes[index])
    trough_index = min(range(peak_index, len(rows)), key=lambda index: closes[index])
    changes = [
        ((closes[index] / closes[index - 1]) - 1.0, index)
        for index in range(1, len(rows))
        if closes[index - 1] != 0
    ]
    lines = [
        "# Structured market price history",
        f"- Symbol: {meta.get('symbol')}",
        f"- Exchange: {meta.get('fullExchangeName') or meta.get('exchangeName')}",
        f"- Currency: {meta.get('currency')}",
        f"- Exchange timezone: {meta.get('exchangeTimezoneName')}",
        f"- First observation: {rows[0]['date']} close={rows[0]['close']}",
        f"- Latest observation: {rows[-1]['date']} close={rows[-1]['close']}",
        f"- Period return: {((closes[-1] / closes[0]) - 1.0) * 100:.4f}%",
        f"- Maximum close: {rows[peak_index]['date']} close={rows[peak_index]['close']}",
        f"- Minimum close: {min(rows, key=lambda row: float(row['close']))['date']} close={min(closes)}",
        (
            f"- Maximum peak-to-subsequent-trough drawdown: "
            f"{((closes[trough_index] / closes[peak_index]) - 1.0) * 100:.4f}% "
            f"from {rows[peak_index]['date']} to {rows[trough_index]['date']}"
        ),
    ]
    if changes:
        largest_down = sorted(changes)[:5]
        largest_up = sorted(changes, reverse=True)[:5]
        lines.append(
            "- Largest down sessions: "
            + "; ".join(f"{rows[index]['date']} {change * 100:.4f}%" for change, index in largest_down)
        )
        lines.append(
            "- Largest up sessions: "
            + "; ".join(f"{rows[index]['date']} +{change * 100:.4f}%" for change, index in largest_up)
        )
    lines.extend(
        [
            "",
            "## Daily observations",
            "| Date | Open | High | Low | Close | Volume |",
            "|---|---:|---:|---:|---:|---:|",
            *[
                f"| {row['date']} | {row['open']} | {row['high']} | {row['low']} | {row['close']} | {row['volume']} |"
                for row in rows
            ],
        ]
    )
    return StructuredDocument(
        kind="market_chart",
        markdown=("\n".join(lines) + "\n").encode("utf-8"),
        item_count=len(rows),
        discovery_only=False,
        truncated=truncated,
    )


def _naver_market_chart_document(
    value: Any, *, max_items: int, source_url: str | None
) -> StructuredDocument | None:
    if not isinstance(value, list) or not value or not isinstance(value[0], dict):
        return None
    required = {"localDate", "closePrice", "openPrice", "highPrice", "lowPrice"}
    if not required.issubset(value[0]):
        return None
    timestamps: list[int] = []
    quote = {"open": [], "high": [], "low": [], "close": [], "volume": []}
    for item in value:
        if not isinstance(item, dict) or not required.issubset(item):
            continue
        try:
            day = datetime.strptime(str(item["localDate"]), "%Y%m%d").replace(tzinfo=UTC)
        except ValueError:
            continue
        timestamps.append(int(day.timestamp()))
        quote["open"].append(item.get("openPrice"))
        quote["high"].append(item.get("highPrice"))
        quote["low"].append(item.get("lowPrice"))
        quote["close"].append(item.get("closePrice"))
        quote["volume"].append(item.get("accumulatedTradingVolume"))
    if not timestamps:
        return None
    symbol_match = re.search(r"/item/([A-Za-z0-9.]+)/day", urlsplit(source_url or "").path)
    symbol = symbol_match.group(1) if symbol_match else "unknown"
    compatible = {
        "chart": {
            "result": [
                {
                    "meta": {
                        "symbol": symbol,
                        "currency": "KRW",
                        "fullExchangeName": "Korea Exchange",
                        "gmtoffset": 32_400,
                        "exchangeTimezoneName": "Asia/Seoul",
                    },
                    "timestamp": timestamps,
                    "indicators": {"quote": [quote]},
                }
            ]
        }
    }
    return _market_chart_document(compatible, max_items=max_items)


def _local_name(element: etree._Element) -> str:
    return etree.QName(element.tag).localname.casefold() if isinstance(element.tag, str) else ""


def _child_text(element: etree._Element, name: str) -> str:
    for child in element.iterchildren():
        if _local_name(child) == name.casefold():
            return " ".join("".join(child.itertext()).split())
    return ""


def _xml_document(body: bytes, *, max_items: int) -> StructuredDocument:
    parser = etree.XMLParser(resolve_entities=False, no_network=True, recover=True, huge_tree=False)
    root = etree.fromstring(body, parser=parser)
    root_name = _local_name(root)
    if root_name in {"urlset", "sitemapindex"}:
        locations = [
            " ".join("".join(element.itertext()).split())
            for element in root.iter()
            if _local_name(element) == "loc"
        ]
        truncated = len(locations) > max_items
        locations = locations[:max_items]
        lines = ["# Sitemap", *[f"- [{url}]({url})" for url in locations if url]]
        return StructuredDocument(
            kind="sitemap",
            markdown=("\n".join(lines) + "\n").encode("utf-8"),
            item_count=len(locations),
            discovery_only=True,
            truncated=truncated,
        )
    entries = [element for element in root.iter() if _local_name(element) in {"item", "entry"}]
    if root_name in {"rss", "feed"} or entries:
        truncated = len(entries) > max_items
        lines = ["# Public feed"]
        for entry in entries[:max_items]:
            title = _child_text(entry, "title") or "Untitled entry"
            link = _child_text(entry, "link")
            if not link:
                for child in entry.iterchildren():
                    if _local_name(child) == "link" and child.get("href"):
                        link = child.get("href", "")
                        break
            published = (
                _child_text(entry, "published")
                or _child_text(entry, "updated")
                or _child_text(entry, "pubdate")
            )
            description = _clean_markup(
                _child_text(entry, "description")
                or _child_text(entry, "summary")
            )
            lines.append(f"## [{title}]({link})" if link else f"## {title}")
            if published:
                lines.append(f"- Published: {published}")
            if description:
                lines.append(description[:2000])
        return StructuredDocument(
            kind="feed",
            markdown=("\n\n".join(lines) + "\n").encode("utf-8"),
            item_count=min(len(entries), max_items),
            discovery_only=True,
            truncated=truncated,
        )
    lines = ["# Structured XML response"]
    count = 0
    truncated = False
    for element in root.iter():
        if count >= max_items:
            truncated = True
            break
        if len(element) or not (element.text or "").strip():
            continue
        value = " ".join((element.text or "").split())
        lines.append(f"- {_local_name(element)}: {value}")
        count += 1
    return StructuredDocument(
        kind="xml",
        markdown=("\n".join(lines) + "\n").encode("utf-8"),
        item_count=count,
        discovery_only=False,
        truncated=truncated,
    )


def normalize_structured_document(
    body: bytes,
    content_type: str,
    *,
    max_items: int = 10_000,
    source_url: str | None = None,
) -> StructuredDocument:
    normalized_type = content_type.split(";", 1)[0].strip().casefold()
    if normalized_type == "application/json" or normalized_type.endswith("+json"):
        value = json.loads(body.decode("utf-8-sig", errors="strict"))
        sse_document = _sse_official_document(value, max_items=max_items)
        if sse_document is not None:
            return sse_document
        naver_chart = _naver_market_chart_document(
            value, max_items=max_items, source_url=source_url
        )
        if naver_chart is not None:
            return naver_chart
        market_chart = _market_chart_document(value, max_items=max_items)
        if market_chart is not None:
            return market_chart
        lines, count, truncated = _json_lines(value, max_items=max_items)
        return StructuredDocument(
            kind="json",
            markdown=("\n".join(lines) + "\n").encode("utf-8"),
            item_count=count,
            discovery_only=False,
            truncated=truncated,
        )
    if normalized_type in {
        "application/xml",
        "text/xml",
        "application/rss+xml",
        "application/atom+xml",
    } or body.lstrip().startswith(b"<"):
        return _xml_document(body, max_items=max_items)
    raise ValueError(f"unsupported structured content type: {content_type}")
