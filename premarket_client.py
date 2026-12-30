from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import json
import re
import time
from urllib.parse import quote
from urllib.request import Request, urlopen


SECTORS = (
    ("纳斯达克100", ("QQQ",)),
    ("道琼斯", ("DIA",)),
    ("半导体", ("SMH",)),
    ("CPO/光通信", ("COHR", "LITE", "FN", "AAOI")),
    ("创新药", ("XBI",)),
    ("人工智能", ("AIQ",)),
    ("云计算", ("SKYY",)),
    ("软件", ("IGV",)),
    ("机器人", ("BOTZ",)),
    ("新能源汽车", ("DRIV",)),
    ("科技", ("XLK",)),
    ("金融", ("XLF",)),
    ("能源", ("XLE",)),
    ("医疗保健", ("XLV",)),
    ("国防军工", ("ITA",)),
)
FALLBACK_COMPANIES = (
    ("英伟达", "NVDA"), ("苹果", "AAPL"), ("微软", "MSFT"), ("亚马逊", "AMZN"),
    ("谷歌A", "GOOGL"), ("Meta", "META"), ("博通", "AVGO"), ("特斯拉", "TSLA"),
    ("AMD", "AMD"), ("奈飞", "NFLX"), ("Palantir", "PLTR"), ("英特尔", "INTC"),
    ("美光科技", "MU"), ("高通", "QCOM"), ("应用材料", "AMAT"), ("Arm", "ARM"),
    ("超微电脑", "SMCI"), ("Coinbase", "COIN"), ("Strategy", "MSTR"), ("摩根大通", "JPM"),
)
CHINESE_COMPANY_NAMES = {
    "NVDA": "英伟达", "AAPL": "苹果", "MSFT": "微软", "AMZN": "亚马逊",
    "GOOGL": "谷歌A", "GOOG": "谷歌", "META": "Meta", "AVGO": "博通",
    "TSLA": "特斯拉", "AMD": "超威半导体", "NFLX": "奈飞", "PLTR": "帕兰提尔",
    "INTC": "英特尔", "MU": "美光科技", "QCOM": "高通", "AMAT": "应用材料",
    "ARM": "Arm", "SMCI": "超微电脑", "COIN": "Coinbase", "MSTR": "Strategy",
    "JPM": "摩根大通", "NIO": "蔚来", "NOK": "诺基亚", "AAL": "美国航空",
    "SNDK": "闪迪", "NBIS": "Nebius集团", "SPCX": "SpaceX", "ANT": "Anthropic",
    "CRWV": "CoreWeave", "IREN": "IREN", "GRAB": "Grab", "WULF": "TeraWulf",
    "CIFR": "Cipher Digital", "SOFI": "SoFi", "NU": "Nu Holdings",
}
SESSION_LABELS = {"pre": "盘前", "regular": "盘中", "post": "盘后", "closed": "休市", "error": "暂无"}


class PremarketFetchError(Exception):
    pass


@dataclass(frozen=True)
class PremarketQuote:
    name: str
    symbol: str
    session: str
    price: float | None
    change: float | None
    change_percent: float | None
    regular_price: float | None
    updated: datetime | None
    components: str = ""

    @property
    def session_label(self) -> str:
        return SESSION_LABELS.get(self.session, self.session)

    @property
    def page_url(self) -> str:
        if self.components:
            return ""
        return f"https://finance.yahoo.com/quote/{quote(self.symbol)}"


def _fetch_chart(symbol: str, timeout: int) -> dict:
    last_error: Exception | None = None
    for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
        url = (
            f"https://{host}/v8/finance/chart/{quote(symbol)}"
            "?range=1d&interval=1m&includePrePost=true"
        )
        request = Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
        try:
            with urlopen(request, timeout=timeout) as response:
                content = response.read(3_000_001)
            if len(content) > 3_000_000:
                raise PremarketFetchError("盘前行情响应过大")
            payload = json.loads(content.decode("utf-8"))
            result = (payload.get("chart", {}).get("result") or [None])[0]
            if not result:
                raise PremarketFetchError("没有返回行情数据")
            return result
        except (OSError, json.JSONDecodeError, PremarketFetchError) as exc:
            last_error = exc
            time.sleep(0.2)
    raise PremarketFetchError(f"盘前行情请求失败：{last_error}")


def _number(value: object) -> float | None:
    return float(value) if isinstance(value, (int, float)) else None


def _inside(now: float, period: dict | None) -> bool:
    if not period:
        return False
    return period.get("start", 0) <= now < period.get("end", 0)


def parse_chart(result: dict, symbol: str, now: float | None = None) -> PremarketQuote:
    meta = result.get("meta") or {}
    now = time.time() if now is None else now
    periods = meta.get("currentTradingPeriod") or {}
    regular_price = _number(meta.get("regularMarketPrice"))
    previous_close = _number(meta.get("previousClose")) or _number(meta.get("chartPreviousClose"))
    extended_price = _number(meta.get("fulldayPrice"))

    timestamps = result.get("timestamp") or []
    quote_data = (result.get("indicators", {}).get("quote") or [{}])[0]
    closes = quote_data.get("close") or []
    valid_times = [timestamp for timestamp, close in zip(timestamps, closes) if close is not None]
    latest_time = max(valid_times) if valid_times else _number(meta.get("regularMarketTime"))
    updated = datetime.fromtimestamp(latest_time, timezone.utc) if latest_time else None

    if _inside(now, periods.get("pre")):
        session = "pre"
        price = extended_price
        change = _number(meta.get("fulldayChange"))
        change_percent = _number(meta.get("fulldayChangePercent"))
    elif _inside(now, periods.get("regular")):
        session = "regular"
        price = regular_price
        change = price - previous_close if price is not None and previous_close is not None else None
        change_percent = _number(meta.get("regularMarketChangePercent"))
        if change_percent is None and change is not None and previous_close:
            change_percent = change / previous_close * 100
    elif _inside(now, periods.get("post")):
        session = "post"
        price = extended_price
        change = _number(meta.get("fulldayChange"))
        change_percent = _number(meta.get("fulldayChangePercent"))
    else:
        session = "closed"
        price = regular_price
        change = price - previous_close if price is not None and previous_close is not None else None
        change_percent = change / previous_close * 100 if change is not None and previous_close else None

    if price is None:
        raise PremarketFetchError("当前时段没有可用价格")
    return PremarketQuote(
        name=symbol,
        symbol=symbol,
        session=session,
        price=price,
        change=change,
        change_percent=change_percent,
        regular_price=regular_price,
        updated=updated,
    )


def fetch_one(name: str, symbol: str, timeout: int) -> PremarketQuote:
    quote_data = parse_chart(_fetch_chart(symbol, timeout), symbol)
    return replace(quote_data, name=name)


def _empty_quote(name: str, symbol: str, components: str = "") -> PremarketQuote:
    return PremarketQuote(name, symbol, "error", None, None, None, None, None, components)


def fetch_hot_companies(timeout: int) -> list[tuple[str, str]]:
    last_error: Exception | None = None
    for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
        url = (
            f"https://{host}/v1/finance/screener/predefined/saved"
            "?formatted=false&scrIds=most_actives&count=20&start=0"
        )
        try:
            request = Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
            with urlopen(request, timeout=timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
            rows = (payload.get("finance", {}).get("result") or [{}])[0].get("quotes") or []
            companies: list[tuple[str, str]] = []
            for row in rows:
                symbol = str(row.get("symbol") or "")
                if not symbol or row.get("quoteType", "EQUITY") != "EQUITY":
                    continue
                name = str(row.get("shortName") or row.get("displayName") or row.get("longName") or symbol)
                companies.append((name, symbol))
                if len(companies) == 20:
                    return companies
            raise PremarketFetchError("热门公司榜单没有返回足够数据")
        except (OSError, json.JSONDecodeError, PremarketFetchError) as exc:
            last_error = exc
    raise PremarketFetchError(f"热门公司榜单获取失败：{last_error}")


def fetch_chinese_names(symbols: list[str], timeout: int) -> dict[str, str]:
    if not symbols:
        return {}
    query = ",".join(f"us{symbol}" for symbol in symbols)
    request = Request(
        f"https://qt.gtimg.cn/q={query}",
        headers={"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"},
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            text = response.read(1_000_001).decode("gb18030", "replace")
    except OSError as exc:
        raise PremarketFetchError(f"中文公司名获取失败：{exc}") from exc
    names: dict[str, str] = {}
    for match in re.finditer(r'v_us([A-Za-z0-9.]+)="([^"]*)"', text):
        fields = match.group(2).split("~")
        if len(fields) > 1 and fields[1]:
            names[match.group(1)] = fields[1]
    return names


def fetch_board(
    timeout: int,
) -> tuple[list[PremarketQuote], list[PremarketQuote], dict[str, str]]:
    errors: dict[str, str] = {}
    try:
        companies = fetch_hot_companies(timeout)
    except PremarketFetchError as exc:
        companies = list(FALLBACK_COMPANIES)
        errors["热门榜单"] = str(exc)
    try:
        chinese_names = fetch_chinese_names([symbol for _, symbol in companies], timeout)
    except PremarketFetchError as exc:
        chinese_names = {}
        errors["中文公司名"] = str(exc)
    companies = [
        (CHINESE_COMPANY_NAMES.get(symbol) or chinese_names.get(symbol) or name, symbol)
        for name, symbol in companies
    ]
    definitions = [(name, symbol) for name, symbols in SECTORS for symbol in symbols]
    definitions += companies
    symbols = list(dict.fromkeys(symbol for _, symbol in definitions))
    quotes: dict[str, PremarketQuote] = {}

    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = {executor.submit(_fetch_chart, symbol, timeout): symbol for symbol in symbols}
        for future in as_completed(futures):
            symbol = futures[future]
            try:
                quotes[symbol] = parse_chart(future.result(), symbol)
            except Exception as exc:
                errors[symbol] = str(exc) or exc.__class__.__name__

    sector_rows: list[PremarketQuote] = []
    for name, component_symbols in SECTORS:
        available = [quotes[symbol] for symbol in component_symbols if symbol in quotes]
        if len(component_symbols) == 1:
            row = available[0] if available else _empty_quote(name, component_symbols[0])
            sector_rows.append(replace(row, name=name))
            continue
        changes = [item.change_percent for item in available if item.change_percent is not None]
        if not available or not changes:
            sector_rows.append(_empty_quote(name, "等权组合", "+".join(component_symbols)))
            continue
        sessions = {item.session for item in available}
        sector_rows.append(
            PremarketQuote(
                name=name,
                symbol=f"{len(available)}/{len(component_symbols)} 等权",
                session=available[0].session if len(sessions) == 1 else "closed",
                price=None,
                change=None,
                change_percent=sum(changes) / len(changes),
                regular_price=None,
                updated=max((item.updated for item in available if item.updated), default=None),
                components="+".join(component_symbols),
            )
        )

    company_rows = [
        replace(quotes[symbol], name=name) if symbol in quotes else _empty_quote(name, symbol)
        for name, symbol in companies
    ]
    return sector_rows, company_rows, errors
