from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
import re
from typing import Any
from urllib.parse import urlencode
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET


class NewsFetchError(Exception):
    pass


@dataclass(frozen=True)
class NewsItem:
    category: str
    title: str
    link: str
    source: str
    published: datetime | None
    summary: str


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def _clean_html(value: str) -> str:
    parser = _TextExtractor()
    parser.feed(value or "")
    parser.close()
    return re.sub(r"\s+", " ", " ".join(parser.parts)).strip()


def _child_text(item: ET.Element, name: str) -> str:
    child = item.find(name)
    if child is None or child.text is None:
        return ""
    return child.text.strip()


def _parse_date(value: str) -> datetime | None:
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed
    except (TypeError, ValueError):
        return None


def parse_rss(content: bytes, category: str, limit: int) -> list[NewsItem]:
    try:
        root = ET.fromstring(content)
    except ET.ParseError as exc:
        raise NewsFetchError(f"新闻源返回了无法解析的内容：{exc}") from exc

    items: list[NewsItem] = []
    seen_links: set[str] = set()
    for element in root.findall(".//item"):
        title = _clean_html(_child_text(element, "title"))
        link = _child_text(element, "link")
        if not title or not link.startswith(("https://", "http://")) or link in seen_links:
            continue

        source = _clean_html(_child_text(element, "source")) or "未知来源"
        source_suffix = f" - {source}"
        if title.endswith(source_suffix):
            title = title[: -len(source_suffix)].strip()

        seen_links.add(link)
        items.append(
            NewsItem(
                category=category,
                title=title,
                link=link,
                source=source,
                published=_parse_date(_child_text(element, "pubDate")),
                summary=_clean_html(_child_text(element, "description")),
            )
        )

    items.sort(
        key=lambda item: item.published.timestamp() if item.published else 0,
        reverse=True,
    )
    return items[:limit]


def fetch_feed(feed: dict[str, Any], timeout: int, limit: int) -> list[NewsItem]:
    category = str(feed["category"])
    url = str(feed.get("url") or "")
    if not url:
        query = urlencode(
            {
                "q": str(feed["query"]),
                "hl": "zh-CN",
                "gl": "CN",
                "ceid": "CN:zh-Hans",
            }
        )
        url = f"https://news.google.com/rss/search?{query}"

    request = Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) GlobalNewsDesktop/1.0",
            "Accept": "application/rss+xml, application/xml, text/xml",
        },
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            content = response.read(5_000_001)
        if len(content) > 5_000_000:
            raise NewsFetchError("新闻源响应过大")
        return parse_rss(content, category, limit)
    except NewsFetchError:
        raise
    except OSError as exc:
        raise NewsFetchError(f"网络请求失败：{exc}") from exc


def fetch_all(
    feeds: list[dict[str, Any]], timeout: int, limit: int
) -> tuple[dict[str, list[NewsItem]], dict[str, str]]:
    results: dict[str, list[NewsItem]] = {}
    errors: dict[str, str] = {}
    if not feeds:
        return results, errors

    with ThreadPoolExecutor(max_workers=min(len(feeds), 6)) as executor:
        futures = {
            executor.submit(fetch_feed, feed, timeout, int(feed.get("limit", limit))): str(feed["category"])
            for feed in feeds
        }
        for future in as_completed(futures):
            category = futures[future]
            try:
                results[category] = future.result()
            except Exception as exc:
                errors[category] = str(exc) or exc.__class__.__name__
    return results, errors
