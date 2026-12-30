from __future__ import annotations

import base64
from html.parser import HTMLParser
import json
import re
from typing import Any
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen


USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
SUMMARY_LIMIT = 320
SKIP_TAGS = {"script", "style", "noscript", "svg", "nav", "footer", "header", "aside", "form"}
NOISE_PATTERN = re.compile(
    r"责任编辑|免责声明|版权声明|版权所有|点击.{0,8}(关注|查看|阅读)|扫码|"
    r"打开.{0,6}(APP|App|客户端)|阅读更多|举报/反馈|海量资讯|仅供读者参考|"
    r"不构成投资建议|特别声明|本文转自|更多精彩内容"
)


class ArticleFetchError(Exception):
    pass


def _read_url(url: str, timeout: int, max_bytes: int, data: bytes | None = None) -> tuple[str, bytes, str]:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
        "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.7",
    }
    if data is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded;charset=UTF-8"
    request = Request(url, data=data, headers=headers)
    try:
        with urlopen(request, timeout=timeout) as response:
            content = response.read(max_bytes + 1)
            charset = response.headers.get_content_charset() or ""
            final_url = response.url
    except OSError as exc:
        raise ArticleFetchError(f"读取网页失败：{exc}") from exc
    if len(content) > max_bytes:
        raise ArticleFetchError("网页内容过大，无法自动提取")
    return final_url, content, charset


def _decode_html(content: bytes, charset: str) -> str:
    if not charset:
        match = re.search(br"<meta[^>]+charset=[\"']?\s*([a-zA-Z0-9_-]+)", content[:20000], re.I)
        charset = match.group(1).decode("ascii", "ignore") if match else "utf-8"
    try:
        return content.decode(charset, "replace")
    except LookupError:
        return content.decode("utf-8", "replace")


def _direct_url_from_token(token: str) -> str | None:
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
    except (ValueError, TypeError):
        return None
    match = re.search(rb"https?://[\x21-\x7e]+", raw)
    if not match:
        return None
    return match.group(0).decode("ascii", "ignore")


def resolve_google_news_url(url: str, timeout: int) -> str:
    parsed = urlsplit(url)
    if parsed.hostname != "news.google.com" or "/articles/" not in parsed.path:
        return url
    token = parsed.path.rstrip("/").split("/")[-1]
    direct_url = _direct_url_from_token(token)
    if direct_url:
        return direct_url

    _, content, charset = _read_url(url, timeout, 2_000_000)
    page = _decode_html(content, charset)
    timestamp_match = re.search(r'data-n-a-ts="([^"]+)"', page)
    signature_match = re.search(r'data-n-a-sg="([^"]+)"', page)
    if not timestamp_match or not signature_match:
        raise ArticleFetchError("无法解析新闻的原始地址")

    inner = json.dumps(
        [
            "garturlreq",
            [
                ["X", "X", ["X", "X"], None, None, 1, 1, "US:en", None, 1, None, None, None, None, None, 0, 1],
                "X",
                "X",
                1,
                [1, 1, 1],
                1,
                1,
                None,
                0,
                0,
                None,
                0,
            ],
            token,
            int(timestamp_match.group(1)),
            signature_match.group(1),
        ],
        separators=(",", ":"),
    )
    form = json.dumps([[["Fbv4je", inner, None, "generic"]]], separators=(",", ":"))
    data = urlencode({"f.req": form}).encode("ascii")
    _, response_bytes, response_charset = _read_url(
        "https://news.google.com/_/DotsSplashUi/data/batchexecute?rpcids=Fbv4je",
        timeout,
        200_000,
        data,
    )
    response = _decode_html(response_bytes, response_charset)
    for line in response.splitlines():
        if not line.startswith("[["):
            continue
        try:
            entries = json.loads(line)
            for entry in entries:
                if len(entry) > 2 and entry[0] == "wrb.fr" and entry[1] == "Fbv4je":
                    payload = json.loads(entry[2])
                    original_url = payload[1]
                    if payload[0] == "garturlres" and original_url.startswith(("https://", "http://")):
                        return original_url
        except (json.JSONDecodeError, IndexError, KeyError, TypeError):
            continue
    raise ArticleFetchError("新闻源没有返回原始地址")


class _ArticleParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.descriptions: list[str] = []
        self.paragraphs: list[str] = []
        self.json_texts: list[str] = []
        self.skip_depth = 0
        self.in_paragraph = False
        self.paragraph_parts: list[str] = []
        self.in_json = False
        self.json_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attributes = {key.lower(): (value or "") for key, value in attrs}
        if tag == "meta":
            key = (attributes.get("property") or attributes.get("name") or "").lower()
            content = _clean(attributes.get("content", ""))
            if key in {"description", "og:description", "twitter:description"} and content:
                self.descriptions.append(content)
        if tag == "script" and attributes.get("type", "").lower() == "application/ld+json":
            self.in_json = True
            self.json_parts = []
        if tag in SKIP_TAGS:
            self.skip_depth += 1
        if tag == "p" and self.skip_depth == 0:
            if self.in_paragraph:
                self._finish_paragraph()
            self.in_paragraph = True
            self.paragraph_parts = []
        elif tag == "br" and self.in_paragraph:
            self.paragraph_parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag == "p" and self.in_paragraph:
            self._finish_paragraph()
        if tag == "script" and self.in_json:
            self._finish_json()
        if tag in SKIP_TAGS:
            self.skip_depth = max(0, self.skip_depth - 1)

    def handle_data(self, data: str) -> None:
        if self.in_json:
            self.json_parts.append(data)
        elif self.in_paragraph and self.skip_depth == 0:
            self.paragraph_parts.append(data)

    def _finish_paragraph(self) -> None:
        text = _clean(" ".join(self.paragraph_parts))
        if text:
            self.paragraphs.append(text)
        self.in_paragraph = False
        self.paragraph_parts = []

    def _finish_json(self) -> None:
        try:
            value = json.loads("".join(self.json_parts))
            self.json_texts.extend(_find_json_text(value))
        except json.JSONDecodeError:
            pass
        self.in_json = False
        self.json_parts = []


def _clean(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def _find_json_text(value: Any) -> list[str]:
    texts: list[str] = []
    if isinstance(value, dict):
        for key, child in value.items():
            if key in {"articleBody", "description"} and isinstance(child, str):
                texts.append(_clean(child))
            elif isinstance(child, (dict, list)):
                texts.extend(_find_json_text(child))
    elif isinstance(value, list):
        for child in value:
            texts.extend(_find_json_text(child))
    return texts


def _normalized(value: str) -> str:
    return "".join(character.lower() for character in value if character.isalnum())


def _shorten(value: str, limit: int = SUMMARY_LIMIT) -> str:
    if len(value) <= limit:
        return value
    cutoff = max(value.rfind(mark, 180, limit) for mark in ("。", "！", "？", ";", "；"))
    if cutoff < 180:
        cutoff = limit
    else:
        cutoff += 1
    return value[:cutoff].rstrip() + "…"


def extract_summary(page: str, title: str) -> str:
    parser = _ArticleParser()
    try:
        parser.feed(page)
        parser.close()
    except Exception as exc:
        raise ArticleFetchError("网页结构无法解析") from exc

    title_normalized = _normalized(title)
    candidates = parser.descriptions + parser.json_texts + parser.paragraphs
    selected: list[str] = []
    normalized_selected: set[str] = set()
    for candidate in candidates:
        candidate = _clean(candidate)
        normalized = _normalized(candidate)
        if len(normalized) < 25 or normalized == title_normalized or normalized in normalized_selected:
            continue
        if NOISE_PATTERN.search(candidate):
            continue
        if title_normalized and normalized.startswith(title_normalized) and len(normalized) < len(title_normalized) + 20:
            continue
        if any(normalized in existing or existing in normalized for existing in normalized_selected):
            continue
        normalized_selected.add(normalized)
        selected.append(candidate)
        if sum(len(part) for part in selected) >= SUMMARY_LIMIT:
            break

    if not selected:
        raise ArticleFetchError("该网页没有可自动提取的正文")
    return _shorten(" ".join(selected))


def fetch_article_summary(url: str, title: str, timeout: int) -> str:
    original_url = resolve_google_news_url(url, timeout)
    _, content, charset = _read_url(original_url, timeout, 5_000_000)
    page = _decode_html(content, charset)
    return extract_summary(page, title)
