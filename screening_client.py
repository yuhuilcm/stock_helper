from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import json
import math
import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from stock_client import StockQuote, fetch_stocks


STRATEGIES = {
    "尾盘选股": "关注涨幅约 2%～5%、成交活跃、换手充分、量比放大、接近日内高点且短期均线偏强的股票。非尾盘时段也可使用，结果代表当前快照。",
    "趋势突破": "关注短期均线多头、价格位于 MA20 上方、量比放大、60 日趋势向上且接近日内高点的股票。",
    "超跌反弹": "关注 60 日明显回调、RSI 偏低、当日开始反弹、量比回升或重新站上 MA5 的股票，注意下跌风险仍可能持续。",
}
FIELDS = "f2,f3,f6,f8,f10,f12,f13,f14,f15,f16,f17,f18,f20,f23,f24"
UNIVERSE = "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23"


class ScreeningError(Exception):
    pass


@dataclass(frozen=True)
class Snapshot:
    secid: str
    symbol: str
    name: str
    price: float
    change_percent: float
    amount: float
    turnover_rate: float
    volume_ratio: float
    high: float | None
    low: float | None
    market_cap: float | None
    sixty_day_change: float | None


@dataclass(frozen=True)
class ScreenedStock:
    quote: StockQuote
    score: float
    reasons: tuple[str, ...]


def _number(value: object, default: float = 0.0) -> float:
    return float(value) if isinstance(value, (int, float)) else default


def _optional(value: object) -> float | None:
    return float(value) if isinstance(value, (int, float)) else None


def _as_float(value: object) -> float | None:
    try:
        return float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _fetch_sina_page(sort_field: str, descending: bool, page: int, timeout: int) -> list[dict]:
    sort_names = {"f6": "amount", "f10": "turnoverratio", "f8": "turnoverratio", "f3": "changepercent", "f24": "changepercent"}
    params = urlencode({
        "page": page,
        "num": 100,
        "sort": sort_names[sort_field],
        "asc": 0 if descending else 1,
        "node": "hs_a",
        "symbol": "",
    })
    url = f"https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeData?{params}"
    request = Request(url, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn/"})
    try:
        with urlopen(request, timeout=timeout) as response:
            rows = json.loads(response.read().decode("utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ScreeningError(f"新浪候选行情获取失败：{exc}") from exc
    converted: list[dict] = []
    for row in rows:
        market = 1 if str(row.get("symbol", "")).startswith("sh") else 0
        market_cap = _as_float(row.get("mktcap"))
        converted.append({
            "f2": _as_float(row.get("trade")),
            "f3": _as_float(row.get("changepercent")),
            "f6": _as_float(row.get("amount")),
            "f8": _as_float(row.get("turnoverratio")),
            "f10": None,
            "f12": row.get("code"),
            "f13": market,
            "f14": row.get("name"),
            "f15": _as_float(row.get("high")),
            "f16": _as_float(row.get("low")),
            "f20": market_cap * 10000 if market_cap is not None else None,
            "f23": _as_float(row.get("pb")),
            "f24": None,
        })
    return converted


def _fetch_page(sort_field: str, descending: bool, page: int, timeout: int) -> list[dict]:
    params = {
        "pn": page,
        "pz": 100,
        "po": 1 if descending else 0,
        "np": 1,
        "fltt": 2,
        "invt": 2,
        "fid": sort_field,
        "fs": UNIVERSE,
        "fields": FIELDS,
    }
    query = urlencode(params)
    last_error: Exception | None = None
    for scheme in ("https", "http"):
        url = f"{scheme}://push2.eastmoney.com/api/qt/clist/get?{query}"
        request = Request(url, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"})
        for attempt in range(2):
            try:
                with urlopen(request, timeout=timeout) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                return (payload.get("data") or {}).get("diff") or []
            except (OSError, json.JSONDecodeError) as exc:
                last_error = exc
                time.sleep(0.3 * (attempt + 1))
    try:
        return _fetch_sina_page(sort_field, descending, page, timeout)
    except ScreeningError as exc:
        raise ScreeningError(f"{last_error}；{exc}") from exc


def _requests_for(method: str) -> list[tuple[str, bool, int]]:
    if method == "超跌反弹":
        return [("f24", False, 1), ("f24", False, 2), ("f6", True, 1)]
    if method == "趋势突破":
        return [("f3", True, 1), ("f3", True, 2), ("f10", True, 1), ("f6", True, 1)]
    return [("f6", True, 1), ("f6", True, 2), ("f10", True, 1), ("f8", True, 1)]


def _snapshot(row: dict) -> Snapshot | None:
    symbol = str(row.get("f12") or "")
    market = row.get("f13")
    if not symbol or not isinstance(market, (int, float)):
        return None
    return Snapshot(
        secid=f"{int(market)}.{symbol}",
        symbol=symbol,
        name=str(row.get("f14") or symbol),
        price=_number(row.get("f2")),
        change_percent=_number(row.get("f3")),
        amount=_number(row.get("f6")),
        turnover_rate=_number(row.get("f8")),
        volume_ratio=_number(row.get("f10"), 1.0),
        high=_optional(row.get("f15")),
        low=_optional(row.get("f16")),
        market_cap=_optional(row.get("f20")),
        sixty_day_change=_optional(row.get("f24")),
    )


def _pre_score(item: Snapshot, method: str) -> float:
    activity = min(math.log10(max(item.amount, 1)) - 8, 3) * 5
    if method == "超跌反弹":
        reference_change = item.sixty_day_change if item.sixty_day_change is not None else item.change_percent
        decline = max(-reference_change, 0)
        rebound = max(item.change_percent, -1) * 3
        return decline + rebound + min(item.volume_ratio, 3) * 5 + activity
    if method == "趋势突破":
        return (
            min(item.change_percent, 10) * 2
            + min(item.volume_ratio, 4) * 7
            + min(item.turnover_rate, 15)
            + max(item.sixty_day_change or 0, 0) * 0.2
            + activity
        )
    ideal_change = max(0, 20 - abs(item.change_percent - 3.5) * 5)
    return ideal_change + min(item.volume_ratio, 4) * 6 + min(item.turnover_rate, 15) + activity


def _eligible(item: Snapshot, method: str) -> bool:
    if (
        item.price <= 1
        or item.amount < 1e8
        or (item.market_cap or 0) < 2e9
        or "ST" in item.name.upper()
        or "退" in item.name
    ):
        return False
    if method == "超跌反弹":
        reference_change = item.sixty_day_change if item.sixty_day_change is not None else item.change_percent
        return (
            reference_change < 0
            and item.change_percent > -8
            and item.turnover_rate >= 1
            and item.volume_ratio >= 0.7
        )
    if method == "趋势突破":
        return (
            1 <= item.change_percent <= 15
            and item.amount >= 2e8
            and item.turnover_rate >= 2
            and item.volume_ratio >= 1
        )
    return (
        0.3 <= item.change_percent <= 8
        and item.amount >= 2e8
        and item.turnover_rate >= 2
        and item.volume_ratio >= 0.8
    )


def _near_high(quote: StockQuote) -> float:
    if quote.price is None or quote.high is None or quote.low is None or quote.high <= quote.low:
        return 0
    return (quote.price - quote.low) / (quote.high - quote.low)


def _score(quote: StockQuote, method: str) -> ScreenedStock:
    price = quote.price or 0
    change = quote.change_percent or 0
    turnover = quote.turnover_rate or 0
    ratio = quote.volume_ratio or 0
    rsi = quote.rsi14
    score = 0.0
    reasons: list[str] = []

    if method == "超跌反弹":
        if rsi is not None and rsi <= 35:
            score += 30
            reasons.append(f"RSI14={rsi:.1f}，处于超卖区")
        elif rsi is not None and rsi <= 45:
            score += 15
            reasons.append(f"RSI14={rsi:.1f}，相对偏弱")
        decline = -(quote.sixty_day_change or 0)
        if decline >= 15:
            score += 20
            reasons.append(f"60日回调{decline:.1f}%")
        elif decline > 0:
            score += 8
        if change > 0:
            score += 15
            reasons.append(f"当日反弹{change:.2f}%")
        if quote.ma5 is not None and price >= quote.ma5:
            score += 10
            reasons.append("价格重新站上MA5")
        if ratio >= 1:
            score += 10
            reasons.append(f"量比{ratio:.2f}")
        if quote.low and price >= quote.low * 1.02:
            score += 10
            reasons.append("价格脱离日内低点")
    elif method == "趋势突破":
        if quote.ma5 is not None and quote.ma10 is not None and quote.ma20 is not None:
            if quote.ma5 >= quote.ma10 >= quote.ma20:
                score += 30
                reasons.append("MA5、MA10、MA20呈多头排列")
            if price >= quote.ma20:
                score += 10
                reasons.append("价格位于MA20上方")
        if ratio >= 1.5:
            score += 20
            reasons.append(f"量比{ratio:.2f}，成交放大")
        elif ratio >= 1:
            score += 10
        if change >= 2:
            score += 15
            reasons.append(f"当日上涨{change:.2f}%")
        if (quote.sixty_day_change or 0) > 0:
            score += 10
            reasons.append(f"60日涨幅{quote.sixty_day_change:.2f}%")
        if _near_high(quote) >= 0.8:
            score += 15
            reasons.append("收盘价接近日内高位")
    else:
        if 2 <= change <= 5:
            score += 25
            reasons.append(f"涨幅{change:.2f}%，处于尾盘策略关注区")
        elif change > 0:
            score += 10
        if 5 <= turnover <= 12:
            score += 20
            reasons.append(f"换手率{turnover:.2f}%")
        elif turnover >= 2:
            score += 10
        if ratio >= 1.2:
            score += 15
            reasons.append(f"量比{ratio:.2f}")
        if _near_high(quote) >= 0.7:
            score += 15
            reasons.append("价格接近日内高点")
        if quote.ma5 is not None and quote.ma10 is not None and quote.ma20 is not None:
            if quote.ma5 >= quote.ma10 >= quote.ma20:
                score += 25
                reasons.append("短期均线多头")
            elif price >= quote.ma20:
                score += 10
        if (quote.amount or 0) >= 5e8:
            score += 10
            reasons.append("成交额较充足")

    if not reasons:
        reasons.append("综合成交活跃度与趋势评分")
    return ScreenedStock(quote, round(score, 2), tuple(reasons[:3]))


def screen_stocks(method: str, timeout: int) -> list[ScreenedStock]:
    if method not in STRATEGIES:
        raise ScreeningError("未知选股方法")
    requests = _requests_for(method)
    rows: list[list[dict]] = []
    page_errors: list[str] = []
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = {executor.submit(_fetch_page, *args, timeout): args for args in requests}
        for future in as_completed(futures):
            try:
                rows.append(future.result())
            except ScreeningError as exc:
                page_errors.append(str(exc))
    if not rows:
        raise ScreeningError(page_errors[0] if page_errors else "候选股行情为空")

    snapshots = {item.secid: item for row in rows for data in row if (item := _snapshot(data))}
    candidates = [item for item in snapshots.values() if _eligible(item, method)]
    candidates.sort(key=lambda item: _pre_score(item, method), reverse=True)
    selected = candidates[:20]
    if len(selected) < 5:
        raise ScreeningError("当前候选池符合条件的股票不足 5 只，请稍后重试")

    quotes, errors = fetch_stocks([item.secid for item in selected], timeout, include_technicals=True)
    ranked = [_score(quote, method) for quote in quotes.values()]
    ranked.sort(key=lambda item: (item.score, item.quote.amount or 0), reverse=True)
    if len(ranked) < 5:
        detail = "；".join(errors.values()) if errors else "行情数据不足"
        raise ScreeningError(f"可用候选股票不足 5 只：{detail}")
    return ranked[:5]
