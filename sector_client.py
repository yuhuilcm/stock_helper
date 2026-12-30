from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
import json
from pathlib import Path
from urllib.request import Request, urlopen

from paths import RESOURCE_DIR
from screening_client import ScreenedStock
from stock_client import StockQuote, fetch_stocks


SECTOR_MAP_PATH = RESOURCE_DIR / "sector_etf_map.json"


class SectorFetchError(Exception):
    pass


@dataclass(frozen=True)
class SectorSignal:
    name: str
    etf_secid: str
    change_percent: float
    return5: float
    return20: float
    volume_ratio: float
    near_high: float
    persistence: int
    amount: float
    score: float = 0.0


def _load_map() -> list[dict]:
    with SECTOR_MAP_PATH.open("r", encoding="utf-8") as file:
        return json.load(file)


def _tencent_symbol(secid: str) -> str:
    market, code = secid.split(".", 1)
    return ("sh" if market == "1" else "sz") + code


def _fetch_etf_history(secid: str, timeout: int) -> list[dict]:
    symbol = _tencent_symbol(secid)
    url = f"https://proxy.finance.qq.com/ifzqgtimg/appstock/app/fqkline/get?param={symbol},day,,,70,qfq"
    request = Request(url, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"})
    try:
        with urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
        data = (payload.get("data") or {}).get(symbol) or {}
        rows = data.get("qfqday") or data.get("day") or []
        history = [
            {
                "close": float(row[2]), "high": float(row[3]),
                "low": float(row[4]), "volume": float(row[5]),
            }
            for row in rows if len(row) >= 6
        ]
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise SectorFetchError(f"{secid} 历史行情获取失败：{exc}") from exc
    if len(history) < 22:
        raise SectorFetchError(f"{secid} 历史行情不足")
    return history


def _percentile(values: list[float], target: float) -> float:
    return sum(value <= target for value in values) / len(values) * 100 if values else 0.0


def _build_signal(name: str, quote: StockQuote, history: list[dict]) -> SectorSignal:
    if quote.price is None or quote.price <= 0:
        raise SectorFetchError("ETF 当前价不可用")
    closes = [item["close"] for item in history]
    volumes = [item["volume"] for item in history]
    previous_volumes = volumes[-6:-1]
    volume_ratio = (
        (quote.volume or 0) / (sum(previous_volumes) / len(previous_volumes))
        if previous_volumes and sum(previous_volumes)
        else 1.0
    )
    near_high = (
        (quote.price - quote.low) / (quote.high - quote.low)
        if quote.high is not None and quote.low is not None and quote.high > quote.low
        else 0.0
    )
    daily_returns = [closes[index] / closes[index - 1] - 1 for index in range(1, len(closes)) if closes[index - 1]]
    return SectorSignal(
        name=name,
        etf_secid=quote.secid,
        change_percent=quote.change_percent or 0.0,
        return5=(quote.price / closes[-6] - 1) * 100,
        return20=(quote.price / closes[-21] - 1) * 100,
        volume_ratio=volume_ratio,
        near_high=near_high,
        persistence=sum(value > 0 for value in daily_returns[-3:]),
        amount=quote.amount or 0.0,
    )


def _score_signals(signals: list[SectorSignal]) -> list[SectorSignal]:
    metrics = {
        "change": [item.change_percent for item in signals],
        "return5": [item.return5 for item in signals],
        "return20": [item.return20 for item in signals],
        "volume": [item.volume_ratio for item in signals],
        "near_high": [item.near_high for item in signals],
        "persistence": [float(item.persistence) for item in signals],
    }
    scored = []
    for item in signals:
        score = (
            0.30 * _percentile(metrics["change"], item.change_percent)
            + 0.25 * _percentile(metrics["return5"], item.return5)
            + 0.15 * _percentile(metrics["return20"], item.return20)
            + 0.10 * _percentile(metrics["volume"], item.volume_ratio)
            + 0.10 * _percentile(metrics["near_high"], item.near_high)
            + 0.10 * _percentile(metrics["persistence"], float(item.persistence))
        )
        scored.append(replace(item, score=score))
    return scored


def select_sector_etfs(timeout: int) -> list[ScreenedStock]:
    mapping = _load_map()
    secids = [item["etf_secid"] for item in mapping]
    quotes, _ = fetch_stocks(secids, timeout, include_technicals=False)
    signals: list[SectorSignal] = []
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = {
            executor.submit(_fetch_etf_history, item["etf_secid"], timeout): item
            for item in mapping if item["etf_secid"] in quotes
        }
        for future in as_completed(futures):
            item = futures[future]
            quote = quotes[item["etf_secid"]]
            try:
                signals.append(_build_signal(item["sector_name"], quote, future.result()))
            except (SectorFetchError, ValueError, IndexError, ZeroDivisionError):
                pass
    if len(signals) < 5:
        raise SectorFetchError("可用行业 ETF 不足 5 个，请稍后重试")

    scored = sorted(_score_signals(signals), key=lambda item: (item.score, item.amount), reverse=True)[:5]
    results: list[ScreenedStock] = []
    for signal in scored:
        quote = quotes[signal.etf_secid]
        reasons = (
            f"{signal.name}行业ETF轮动强度 {signal.score:.0f}",
            f"当日 {signal.change_percent:+.2f}% / 5日 {signal.return5:+.2f}% / 20日 {signal.return20:+.2f}%",
            f"成交量比 {signal.volume_ratio:.2f}，近3日上涨 {signal.persistence} 天",
        )
        results.append(ScreenedStock(quote, round(signal.score, 2), reasons))
    return results
