from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import json
import re
import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen
import threading

try:
    import requests
    from requests.adapters import HTTPAdapter
except ImportError:
    requests = None
    HTTPAdapter = None

_HTTP_LOCAL = threading.local()


def _http_session():
    """线程本地长连接会话：复用 TCP/TLS 连接，避免高并发扫描时反复握手被服务端断连。"""
    if requests is None:
        return None
    sess = getattr(_HTTP_LOCAL, "session", None)
    if sess is None:
        sess = requests.Session()
        adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16, max_retries=0)
        sess.mount("https://", adapter)
        sess.mount("http://", adapter)
        sess.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"})
        _HTTP_LOCAL.session = sess
    return sess


QUOTE_URL = "https://push2.eastmoney.com/api/qt/ulist.np/get"
KLINE_URLS = (
    "https://push2his.eastmoney.com/api/qt/stock/kline/get",
    "http://push2his.eastmoney.com/api/qt/stock/kline/get",
)
QUOTE_FIELDS = (
    "f2,f3,f4,f5,f6,f7,f8,f9,f10,f12,f13,f14,f15,f16,f17,f18,"
    "f20,f21,f23,f24,f25,f124"
)


class StockFetchError(Exception):
    pass


@dataclass(frozen=True)
class StockQuote:
    secid: str
    symbol: str
    name: str
    market: str
    price: float | None
    change: float | None
    change_percent: float | None
    open: float | None
    high: float | None
    low: float | None
    previous_close: float | None
    volume: float | None
    amount: float | None
    amplitude: float | None
    turnover_rate: float | None
    volume_ratio: float | None
    pe: float | None
    pb: float | None
    total_market_cap: float | None
    sixty_day_change: float | None
    year_change: float | None
    updated: datetime | None
    ma5: float | None = None
    ma10: float | None = None
    ma20: float | None = None
    ma60: float | None = None
    rsi14: float | None = None
    macd_dif: float | None = None
    macd_signal: float | None = None
    macd_hist: float | None = None
    technical_error: str = ""

    @property
    def page_url(self) -> str:
        return f"https://quote.eastmoney.com/unify/r/{self.secid}"


def _number(value: object) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _fetch_json(url: str, timeout: int, referer: str = "https://quote.eastmoney.com/") -> dict:
    sess = _http_session()
    headers = {"Referer": referer, "Accept": "application/json,text/plain,*/*"}
    if sess is not None:
        last_err: Exception | None = None
        for attempt in range(2):
            try:
                r = sess.get(url, headers=headers, timeout=(min(3.0, float(timeout)), float(timeout)))
                if r.status_code != 200:
                    raise StockFetchError(f"HTTP {r.status_code}")
                if len(r.content) > 3_000_000:
                    raise StockFetchError("行情接口响应过大")
                return r.json()
            except Exception as exc:
                last_err = exc
                if attempt == 0:
                    time.sleep(0.15)
        raise StockFetchError(f"行情请求失败：{last_err}") from last_err

    request = Request(url, headers={"User-Agent": "Mozilla/5.0", **headers})
    for attempt in range(2):
        try:
            with urlopen(request, timeout=timeout) as response:
                content = response.read(3_000_001)
            return json.loads(content.decode("utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            if attempt == 1:
                raise StockFetchError(f"行情请求失败：{exc}") from exc
            time.sleep(0.2)
    raise StockFetchError("行情请求失败")


def candidate_secids(user_input: str) -> list[str]:
    symbol = re.sub(r"\s+", "", user_input).upper().replace(":", "")
    if re.fullmatch(r"\d{1,3}\.[A-Z0-9.-]+", symbol):
        return [symbol]
    for prefix, market in (("SH", "1"), ("SZ", "0"), ("BJ", "0"), ("HK", "116")):
        if symbol.startswith(prefix):
            code = symbol[len(prefix) :]
            if not code.isdigit():
                raise StockFetchError("股票代码格式不正确")
            if market == "116":
                code = code.zfill(5)
            return [f"{market}.{code}"]
    if symbol.startswith("US"):
        symbol = symbol[2:]
    if re.fullmatch(r"[A-Z][A-Z0-9.-]{0,11}", symbol):
        return [f"{market}.{symbol}" for market in (105, 106, 107)]
    if not symbol.isdigit():
        raise StockFetchError("请输入股票代码，例如 600519、00700 或 AAPL")
    if len(symbol) in (4, 5):
        return [f"116.{symbol.zfill(5)}"]
    if len(symbol) != 6:
        raise StockFetchError("A 股代码应为 6 位，港股代码应为 4～5 位")
    if symbol.startswith(("5", "6")) or (symbol.startswith("9") and not symbol.startswith("920")):
        market = 1
    else:
        market = 0
    return [f"{market}.{symbol}"]


def _market_name(market: int) -> str:
    if market == 116:
        return "港股"
    if market in (105, 106, 107):
        return "美股"
    return "A股"


def _fetch_eastmoney_quotes(secids: list[str], timeout: int) -> dict[str, StockQuote]:
    if not secids:
        return {}
    query = urlencode(
        {
            "secids": ",".join(secids),
            "fltt": 2,
            "invt": 2,
            "fields": QUOTE_FIELDS,
        }
    )
    payload = _fetch_json(f"{QUOTE_URL}?{query}", timeout)
    data = payload.get("data") or {}
    rows = data.get("diff") or []
    quotes: dict[str, StockQuote] = {}
    for row in rows:
        symbol = str(row.get("f12") or "")
        market_value = row.get("f13")
        if not symbol or not isinstance(market_value, (int, float)):
            continue
        market = int(market_value)
        secid = f"{market}.{symbol}"
        timestamp = _number(row.get("f124"))
        quotes[secid] = StockQuote(
            secid=secid,
            symbol=symbol,
            name=str(row.get("f14") or symbol),
            market=_market_name(market),
            price=_number(row.get("f2")),
            change=_number(row.get("f4")),
            change_percent=_number(row.get("f3")),
            open=_number(row.get("f17")),
            high=_number(row.get("f15")),
            low=_number(row.get("f16")),
            previous_close=_number(row.get("f18")),
            volume=_number(row.get("f5")),
            amount=_number(row.get("f6")),
            amplitude=_number(row.get("f7")),
            turnover_rate=_number(row.get("f8")),
            volume_ratio=_number(row.get("f10")),
            pe=_number(row.get("f9")),
            pb=_number(row.get("f23")),
            total_market_cap=_number(row.get("f20")),
            sixty_day_change=_number(row.get("f24")),
            year_change=_number(row.get("f25")),
            updated=datetime.fromtimestamp(timestamp, timezone.utc) if timestamp else None,
        )
    return quotes


def _tencent_symbol(secid: str) -> str:
    market, code = secid.split(".", 1)
    if market == "1":
        return f"sh{code}"
    if market == "0":
        prefix = "bj" if code.startswith(("4", "8", "920")) else "sz"
        return f"{prefix}{code}"
    if market == "116":
        return f"hk{code}"
    return f"us{code}"


def _tencent_float(fields: list[str], index: int) -> float | None:
    try:
        return float(fields[index]) if fields[index] else None
    except (IndexError, ValueError):
        return None


def _tencent_date(value: str) -> datetime | None:
    for pattern in ("%Y%m%d%H%M%S", "%Y/%m/%d %H:%M:%S"):
        try:
            return datetime.strptime(value, pattern).replace(tzinfo=timezone(timedelta(hours=8)))
        except ValueError:
            pass
    return None


def _parse_tencent_quote(key: str, fields: list[str]) -> StockQuote | None:
    if len(fields) < 47 or not fields[1] or not fields[2]:
        return None
    name = fields[1]
    raw_symbol = fields[2]
    if key.startswith("sh"):
        market, symbol = 1, raw_symbol
    elif key.startswith(("sz", "bj")):
        market, symbol = 0, raw_symbol
    elif key.startswith("hk"):
        market, symbol = 116, raw_symbol
    else:
        if raw_symbol.endswith(".OQ"):
            market, symbol = 105, raw_symbol[:-3]
        elif raw_symbol.endswith(".N"):
            market, symbol = 106, raw_symbol[:-2]
        elif raw_symbol.endswith(".A"):
            market, symbol = 107, raw_symbol[:-2]
        else:
            market, symbol = 105, raw_symbol

    amount = _tencent_float(fields, 37)
    if market in (0, 1):
        transaction = fields[35].split("/") if len(fields) > 35 else []
        if len(transaction) >= 3:
            try:
                amount = float(transaction[2])
            except ValueError:
                pass
        pe = _tencent_float(fields, 52) or _tencent_float(fields, 39)
        pb = _tencent_float(fields, 46)
        turnover = _tencent_float(fields, 38)
        volume_ratio = _tencent_float(fields, 49)
        year_change = _tencent_float(fields, 62)
        market_cap = _tencent_float(fields, 44)
    elif market == 116:
        pe = _tencent_float(fields, 39)
        pb = _tencent_float(fields, 58)
        turnover = _tencent_float(fields, 59)
        volume_ratio = None
        year_change = _tencent_float(fields, 61)
        market_cap = _tencent_float(fields, 44)
    else:
        pe = _tencent_float(fields, 39)
        pb = None
        turnover = _tencent_float(fields, 38)
        volume_ratio = _tencent_float(fields, 64)
        year_change = _tencent_float(fields, 61)
        market_cap = _tencent_float(fields, 45)

    return StockQuote(
        secid=f"{market}.{symbol}",
        symbol=symbol,
        name=name,
        market=_market_name(market),
        price=_tencent_float(fields, 3),
        change=_tencent_float(fields, 31),
        change_percent=_tencent_float(fields, 32),
        open=_tencent_float(fields, 5),
        high=_tencent_float(fields, 33),
        low=_tencent_float(fields, 34),
        previous_close=_tencent_float(fields, 4),
        volume=_tencent_float(fields, 36),
        amount=amount,
        amplitude=_tencent_float(fields, 43),
        turnover_rate=turnover,
        volume_ratio=volume_ratio,
        pe=pe,
        pb=pb,
        total_market_cap=market_cap * 1e8 if market_cap is not None else None,
        sixty_day_change=None,
        year_change=year_change,
        updated=_tencent_date(fields[30] if len(fields) > 30 else ""),
    )


def _fetch_tencent_quotes(secids: list[str], timeout: int) -> dict[str, StockQuote]:
    symbols = list(dict.fromkeys(_tencent_symbol(secid) for secid in secids))
    if not symbols:
        return {}
    url = f"https://qt.gtimg.cn/q={','.join(symbols)}"
    sess = _http_session()
    try:
        if sess is not None:
            r = sess.get(url, headers={"Referer": "https://gu.qq.com/"}, timeout=(min(3.0, float(timeout)), float(timeout)))
            r.raise_for_status()
            raw = r.content
        else:
            req = Request(url, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"})
            with urlopen(req, timeout=timeout) as response:
                raw = response.read(2_000_001)
    except Exception as exc:
        raise StockFetchError(f"备用行情请求失败：{exc}") from exc
    if len(raw) > 2_000_000:
        raise StockFetchError("备用行情接口响应过大")
    text = raw.decode("gb18030", "replace")
    quotes: dict[str, StockQuote] = {}
    for match in re.finditer(r'v_([A-Za-z0-9]+)="([^"]*)"', text):
        quote = _parse_tencent_quote(match.group(1), match.group(2).split("~"))
        if quote:
            quotes[quote.secid] = quote
    return quotes


_em_quote_backoff_until = 0.0


def fetch_quotes(secids: list[str], timeout: int) -> dict[str, StockQuote]:
    """主行情接口故障时熔断 60 秒直连备用源，避免高频刷新每次白等超时。"""
    global _em_quote_backoff_until
    if not secids:
        return {}
    eastmoney_error: Exception | None = None
    quotes: dict[str, StockQuote] = {}
    if time.monotonic() >= _em_quote_backoff_until:
        try:
            quotes = _fetch_eastmoney_quotes(secids, min(timeout, 6))
        except StockFetchError as exc:
            eastmoney_error = exc
            _em_quote_backoff_until = time.monotonic() + 60.0
    missing = [secid for secid in secids if secid not in quotes]
    if missing:
        try:
            quotes.update(_fetch_tencent_quotes(missing, min(timeout, 8)))
        except StockFetchError as fallback_error:
            if not quotes:
                raise StockFetchError(f"{eastmoney_error or '主行情无数据'}；{fallback_error}") from fallback_error
    return quotes


def _ema(values: list[float], period: int) -> list[float]:
    alpha = 2 / (period + 1)
    result = [values[0]]
    for value in values[1:]:
        result.append(alpha * value + (1 - alpha) * result[-1])
    return result


def _rsi(closes: list[float], period: int = 14) -> float | None:
    if len(closes) <= period:
        return None
    changes = [closes[index] - closes[index - 1] for index in range(1, len(closes))]
    average_gain = sum(max(change, 0) for change in changes[:period]) / period
    average_loss = sum(max(-change, 0) for change in changes[:period]) / period
    for change in changes[period:]:
        average_gain = (average_gain * (period - 1) + max(change, 0)) / period
        average_loss = (average_loss * (period - 1) + max(-change, 0)) / period
    if average_loss == 0:
        return 100.0 if average_gain else 50.0
    relative_strength = average_gain / average_loss
    return 100 - 100 / (1 + relative_strength)


def calculate_technicals(closes: list[float]) -> dict[str, float | None]:
    def moving_average(period: int) -> float | None:
        return sum(closes[-period:]) / period if len(closes) >= period else None

    if not closes:
        return {
            "ma5": None,
            "ma10": None,
            "ma20": None,
            "ma60": None,
            "rsi14": None,
            "macd_dif": None,
            "macd_signal": None,
            "macd_hist": None,
        }
    ema12 = _ema(closes, 12)
    ema26 = _ema(closes, 26)
    macd_line = [fast - slow for fast, slow in zip(ema12, ema26)]
    signal_line = _ema(macd_line, 9)
    dif = macd_line[-1]
    signal = signal_line[-1]
    return {
        "ma5": moving_average(5),
        "ma10": moving_average(10),
        "ma20": moving_average(20),
        "ma60": moving_average(60),
        "rsi14": _rsi(closes),
        "macd_dif": dif,
        "macd_signal": signal,
        "macd_hist": 2 * (dif - signal),
    }


def _tencent_closes(secid: str, timeout: int) -> list[float]:
    if _is_kline_blocked():
        raise StockFetchError("腾讯K线冷却中（已切备用源）")
    symbol = _tencent_symbol(secid)
    url = f"https://proxy.finance.qq.com/ifzqgtimg/appstock/app/fqkline/get?param={symbol},day,,,120,qfq"
    payload = _fetch_json(url, timeout, referer="https://gu.qq.com/")
    data = (payload.get("data") or {}).get(symbol) or {}
    rows = data.get("qfqday") or data.get("day") or []
    closes = [float(row[2]) for row in rows if len(row) >= 3]
    if not closes:
        raise StockFetchError("备用接口没有可用的日线数据")
    return closes


def _technical_values(quote: StockQuote, closes: list[float]) -> dict[str, float | None]:
    values = calculate_technicals(closes)
    if quote.sixty_day_change is None and len(closes) > 60 and closes[-61]:
        values["sixty_day_change"] = (closes[-1] / closes[-61] - 1) * 100
    return values


def add_technicals(quote: StockQuote, timeout: int) -> StockQuote:
    query = urlencode(
        {
            "secid": quote.secid,
            "klt": 101,
            "fqt": 1,
            "lmt": 120,
            "end": 20500101,
            "fields1": "f1,f2,f3,f4,f5,f6",
            "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
        }
    )
    last_error: Exception | None = None
    # 优先使用统一 K 线通道（长连接 + 缓存 + 腾讯/新浪自动容错）
    try:
        kdata = fetch_kline_data(quote.secid, 120, min(timeout, 6), include_periods=False)
        closes = [float(r[2]) for r in kdata.get("daily", []) if r and r[2]]
        if closes:
            return replace(quote, **_technical_values(quote, closes))
    except Exception as exc:
        last_error = exc
    # 兼容旧入口
    try:
        closes = _tencent_closes(quote.secid, min(timeout, 6))
        return replace(quote, **_technical_values(quote, closes))
    except (StockFetchError, ValueError, IndexError, TypeError) as exc:
        last_error = exc
    for base_url in KLINE_URLS:
        try:
            payload = _fetch_json(f"{base_url}?{query}", timeout)
            data = payload.get("data") or {}
            rows = data.get("klines") or []
            closes = [float(row.split(",")[2]) for row in rows if len(row.split(",")) >= 3]
            if not closes:
                raise StockFetchError("没有可用的日线数据")
            return replace(quote, **_technical_values(quote, closes))
        except (StockFetchError, ValueError, IndexError) as exc:
            last_error = exc
    try:
        closes = _tencent_closes(quote.secid, timeout)
        return replace(quote, **_technical_values(quote, closes))
    except (StockFetchError, ValueError, IndexError, TypeError) as exc:
        return replace(quote, technical_error=f"{last_error or '主日线接口失败'}；{exc}")


def fetch_stock(user_input: str, timeout: int) -> StockQuote:
    candidates = candidate_secids(user_input)
    quotes = fetch_quotes(candidates, timeout)
    for secid in candidates:
        if secid in quotes:
            return add_technicals(quotes[secid], timeout)
    raise StockFetchError("未找到该股票，请检查代码；也可使用 sh600519、hk00700、usAAPL 格式")


def fetch_stocks(
    secids: list[str],
    timeout: int,
    include_technicals: bool = True,
    previous: dict[str, StockQuote] | None = None,
) -> tuple[dict[str, StockQuote], dict[str, str]]:
    if not secids:
        return {}, {}
    try:
        quotes = fetch_quotes(secids, timeout)
    except StockFetchError as exc:
        return {}, {secid: str(exc) for secid in secids}
    results: dict[str, StockQuote] = {}
    errors: dict[str, str] = {secid: "未返回行情" for secid in secids if secid not in quotes}
    if not quotes:
        return results, errors
    if not include_technicals:
        technical_fields = (
            "ma5", "ma10", "ma20", "ma60", "rsi14",
            "macd_dif", "macd_signal", "macd_hist", "technical_error",
        )
        for secid, quote in quotes.items():
            old_quote = (previous or {}).get(secid)
            if old_quote:
                values = {field: getattr(old_quote, field) for field in technical_fields}
                quotes[secid] = replace(quote, **values)
        return quotes, errors

    with ThreadPoolExecutor(max_workers=min(len(quotes), 2)) as executor:
        futures = {executor.submit(add_technicals, quote, timeout): secid for secid, quote in quotes.items()}
        for future in as_completed(futures):
            secid = futures[future]
            try:
                quote = future.result()
                results[secid] = quote
                if quote.technical_error:
                    errors[secid] = quote.technical_error
            except Exception as exc:
                errors[secid] = str(exc) or exc.__class__.__name__
    return results, errors


def _tencent_kline_symbols(secid: str) -> list[str]:
    market, code = secid.split(".", 1)
    if market == "105":
        return [f"us{code}.OQ", f"us{code}.N", f"us{code}.A", f"us{code}"]
    if market == "106":
        return [f"us{code}.N", f"us{code}"]
    if market == "107":
        return [f"us{code}.A", f"us{code}"]
    return [_tencent_symbol(secid)]


_TENCENT_KLINE_BLOCKED_UNTIL = 0.0
_KLINE_BREAKER_LOCK = threading.Lock()
PRO_KLINE_CACHE: dict[tuple[str, int, bool], tuple[float, dict]] = {}


def _is_kline_blocked() -> bool:
    return time.monotonic() < _TENCENT_KLINE_BLOCKED_UNTIL


def _trigger_kline_cooldown(seconds: float = 180.0) -> None:
    global _TENCENT_KLINE_BLOCKED_UNTIL
    with _KLINE_BREAKER_LOCK:
        _TENCENT_KLINE_BLOCKED_UNTIL = max(_TENCENT_KLINE_BLOCKED_UNTIL, time.monotonic() + seconds)


def _fetch_kline_json(url: str, timeout: float) -> dict:
    """K线专用请求：一旦命中腾讯 501 WAF 立即触发熔断并抛错，绝不原地重试扩大封禁。"""
    sess = _http_session()
    if sess is not None:
        try:
            r = sess.get(url, headers={"Referer": "https://gu.qq.com/", "Accept": "application/json,*/*"}, timeout=(min(2.5, timeout), timeout))
            if r.status_code == 501:
                _trigger_kline_cooldown(180.0)
                raise StockFetchError("HTTP 501 WAF cooldown")
            if r.status_code != 200:
                raise StockFetchError(f"HTTP {r.status_code}")
            return r.json()
        except StockFetchError:
            raise
        except Exception as exc:
            raise StockFetchError(f"kline fetch error: {exc}") from exc
    return _fetch_json(url, timeout, referer="https://gu.qq.com/")


def _sina_symbol_for_secid(secid: str) -> str | None:
    market, code = secid.split(".", 1)
    if market == "1":
        return f"sh{code}"
    if market == "0":
        return f"bj{code}" if code.startswith(("4", "8", "920")) else f"sz{code}"
    return None


def _fetch_sina_daily(secid: str, datalen: int, timeout: float = 6.0) -> list[tuple]:
    sym = _sina_symbol_for_secid(secid)
    if not sym:
        return []
    url = (
        "https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
        f"CN_MarketData.getKLineData?symbol={sym}&scale=240&ma=no&datalen={int(datalen)}"
    )
    payload = _fetch_json(url, timeout, referer="https://finance.sina.com.cn/")
    if not isinstance(payload, list):
        return []
    bars = []
    for row in payload:
        try:
            bars.append((
                str(row["day"])[:10],
                float(row["open"]),
                float(row["close"]),
                float(row["high"]),
                float(row["low"]),
                float(row["volume"]) / 100.0,
            ))
        except (KeyError, TypeError, ValueError):
            continue
    return bars


def _aggregate_bars(daily: list, mode: str, limit: int) -> list:
    """由日K本地合成周K/月K：开取首、收取尾、高取最大、低取最小、量累加。"""
    groups: dict[tuple, list] = {}
    order: list[tuple] = []
    for bar in daily:
        d = bar[0][:10]
        try:
            dt = datetime.strptime(d, "%Y-%m-%d").date()
        except ValueError:
            continue
        key = tuple(dt.isocalendar()[:2]) if mode == "week" else (dt.year, dt.month)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(bar)
    out = []
    for key in order[-limit:]:
        rows = groups[key]
        out.append((
            rows[-1][0],
            rows[0][1],
            rows[-1][2],
            max(r[3] for r in rows),
            min(r[4] for r in rows),
            sum(r[5] for r in rows),
        ))
    return out


def fetch_kline_data(secid: str, limit: int = 120, timeout: int = 8, include_periods: bool = True) -> dict[str, list]:
    """并发获取日K、分时、周K、月K与五档盘口。

    数据源策略：腾讯前复权 K 线为主；若命中 501 WAF 自动开启 180 秒熔断，
    切到新浪日K并在本地合成周K/月K，保证任何情况下 K 线都能快速展示。
    """
    cache_key = (secid, int(limit), bool(include_periods))
    cached = PRO_KLINE_CACHE.get(cache_key)
    ttl = 40.0 if include_periods else 25.0
    if cached and time.monotonic() - cached[0] < ttl:
        return cached[1]
    if len(PRO_KLINE_CACHE) > 600:
        cutoff = time.monotonic() - ttl
        for k in [k for k, v in PRO_KLINE_CACHE.items() if v[0] < cutoff]:
            PRO_KLINE_CACHE.pop(k, None)

    def fetch_minute() -> list:
        market = secid.split(".", 1)[0]
        if market not in ("105", "106", "107"):
            symbol = _tencent_symbol(secid)
            url = f"https://proxy.finance.qq.com/ifzqgtimg/appstock/app/minute/query?code={symbol}"
            try:
                payload = _fetch_json(url, min(timeout, 5), referer="https://gu.qq.com/")
                raw_rows = (((payload.get("data") or {}).get(symbol) or {}).get("data") or {}).get("data") or []
                prev_vol = 0.0
                minute_rows = []
                for item in raw_rows:
                    parts = str(item).split()
                    if len(parts) < 2 or len(parts[0]) != 4:
                        continue
                    try:
                        price = float(parts[1])
                        cum_vol = float(parts[2]) if len(parts) > 2 else 0.0
                    except ValueError:
                        continue
                    inc_vol = max(0.0, cum_vol - prev_vol)
                    prev_vol = cum_vol
                    minute_rows.append((parts[0], price, inc_vol))
                return minute_rows
            except Exception:
                return []
        return []

    def fetch_book_safe() -> dict:
        try:
            return fetch_quote_books([secid], min(timeout, 5)).get(secid, {})
        except Exception:
            return {}

    # 1) 熔断期间：直接走新浪（单次请求同时覆盖日/周/月），分时单独取腾讯
    if _is_kline_blocked():
        daily_all = _fetch_sina_daily(secid, max(limit, 640) if include_periods else limit, min(timeout, 6))
        if not daily_all:
            for sym in _tencent_kline_symbols(secid):
                try:
                    payload = _fetch_kline_json(f"https://proxy.finance.qq.com/ifzqgtimg/appstock/app/fqkline/get?param={sym},day,,,{limit},qfq", min(timeout, 5))
                    d0 = (payload.get("data") or {}).get(sym) or {}
                    rows = d0.get("qfqday") or d0.get("day") or []
                    daily_all = [(str(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])) for r in rows if len(r) >= 6]
                    if daily_all:
                        break
                except Exception:
                    continue
        if not daily_all:
            raise StockFetchError(f"暂无该标的日线数据：{secid}")
        minute = fetch_minute()
        book = fetch_book_safe() if include_periods else {}
        res = {
            "daily": daily_all[-limit:],
            "minute": minute,
            "weekly": _aggregate_bars(daily_all, "week", 120) if include_periods else [],
            "monthly": _aggregate_bars(daily_all, "month", 120) if include_periods else [],
            "book": book,
        }
        PRO_KLINE_CACHE[cache_key] = (time.monotonic(), res)
        return res

    # 2) 正常路径：腾讯多请求并发，任一请求 501 立即触发全局熔断
    def fetch_daily_tx() -> list:
        last_error: Exception | None = None
        for host in ("https://proxy.finance.qq.com/ifzqgtimg", "https://ifzq.gtimg.cn", "https://web.ifzq.gtimg.cn"):
            for symbol in _tencent_kline_symbols(secid):
                url = f"{host}/appstock/app/fqkline/get?param={symbol},day,,,{limit},qfq"
                try:
                    payload = _fetch_kline_json(url, min(timeout, 6))
                    data = (payload.get("data") or {}).get(symbol) or {}
                    rows = data.get("qfqday") or data.get("day") or []
                    parsed = []
                    for row in rows:
                        if len(row) < 6:
                            continue
                        try:
                            parsed.append((str(row[0]), float(row[1]), float(row[2]), float(row[3]), float(row[4]), float(row[5])))
                        except (TypeError, ValueError):
                            continue
                    if parsed:
                        return parsed[-limit:]
                except StockFetchError as exc:
                    last_error = exc
                    if "501" in str(exc):
                        raise
                except Exception as exc:
                    last_error = exc
        raise StockFetchError(f"tencent daily failed: {last_error or 'empty'}")

    def fetch_period_tx(period: str) -> list:
        for symbol in _tencent_kline_symbols(secid):
            url = f"https://proxy.finance.qq.com/ifzqgtimg/appstock/app/fqkline/get?param={symbol},{period},,,120,qfq"
            try:
                payload = _fetch_kline_json(url, min(timeout, 5))
                data = (payload.get("data") or {}).get(symbol) or {}
                rows = data.get(f"qfq{period}") or data.get(period) or []
                parsed = []
                for row in rows:
                    if len(row) < 6:
                        continue
                    try:
                        parsed.append((str(row[0]), float(row[1]), float(row[2]), float(row[3]), float(row[4]), float(row[5])))
                    except (TypeError, ValueError):
                        continue
                if parsed:
                    return parsed[-120:]
            except Exception:
                if _is_kline_blocked():
                    return []
                continue
        return []

    daily: list = []
    weekly: list = []
    monthly: list = []
    if include_periods:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=5) as ex:
            f_day = ex.submit(fetch_daily_tx)
            f_min = ex.submit(fetch_minute)
            f_wk = ex.submit(fetch_period_tx, "week")
            f_mo = ex.submit(fetch_period_tx, "month")
            f_bk = ex.submit(fetch_book_safe)
            try:
                daily = f_day.result()
            except Exception:
                daily = []
            minute = f_min.result()
            weekly = f_wk.result()
            monthly = f_mo.result()
            book = f_bk.result()
    else:
        try:
            daily = fetch_daily_tx()
        except Exception:
            daily = []
        minute = fetch_minute()
        book = {}

    # 腾讯日线失败（含刚触发熔断或偶发异常）→ 新浪兜底合成
    if not daily:
        daily_all = _fetch_sina_daily(secid, max(limit, 640) if include_periods else limit, min(timeout, 6))
        if not daily_all:
            raise StockFetchError(f"暂无该标的日线数据：{secid}")
        daily = daily_all[-limit:]
        if include_periods:
            if not weekly:
                weekly = _aggregate_bars(daily_all, "week", 120)
            if not monthly:
                monthly = _aggregate_bars(daily_all, "month", 120)
            if not book:
                book = fetch_book_safe()

    res = {"daily": daily, "minute": minute, "weekly": weekly, "monthly": monthly, "book": book}
    PRO_KLINE_CACHE[cache_key] = (time.monotonic(), res)
    return res

# === PRO_FEATURES_START ===


PRO_BOARD_CACHE: dict[str, tuple[float, object]] = {}
TX_RANK_BASE = "https://proxy.finance.qq.com/cgi/cgi-bin/rank"


def _secid_from_tx_code(code: str) -> str:
    if code.startswith("sh"):
        return "1." + code[2:]
    if code.startswith("bj"):
        return "0." + code[2:]
    if code.startswith("sz"):
        return "0." + code[2:]
    return code


def _fnum(value: object) -> float | None:
    try:
        if value is None or value == "" or value == "-":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _normalize_board_item(row: dict) -> dict:
    lead = row.get("lzg") or {}
    zgb = str(row.get("zgb") or "0/0").split("/")
    try:
        up_cnt, tot_cnt = int(zgb[0]), int(zgb[-1])
    except (ValueError, IndexError):
        up_cnt, tot_cnt = 0, 0
    turnover_wan = _fnum(row.get("turnover")) or 0.0
    main_inflow_wan = _fnum(row.get("zljlr")) or 0.0
    main_inflow_d5_wan = _fnum(row.get("zljlr_d5"))
    lead_code = str(lead.get("code") or "")
    return {
        "code": str(row.get("code") or ""),
        "name": str(row.get("name") or ""),
        "price": _fnum(row.get("zxj")),
        "change": _fnum(row.get("zd")),
        "change_pct": _fnum(row.get("zdf")) or 0.0,
        "turnover_rate": _fnum(row.get("hsl")),
        "volume_ratio": _fnum(row.get("lb")),
        "amount_yuan": turnover_wan * 1e4,
        "up_count": up_cnt,
        "total_count": tot_cnt,
        "main_inflow": main_inflow_wan * 1e4,
        "main_inflow_d5": main_inflow_d5_wan * 1e4 if main_inflow_d5_wan is not None else None,
        "change_d5": _fnum(row.get("zdf_d5")),
        "change_d20": _fnum(row.get("zdf_d20")),
        "change_d60": _fnum(row.get("zdf_d60")),
        "lead_secid": _secid_from_tx_code(lead_code) if "." not in lead_code else lead_code,
        "lead_name": str(lead.get("name") or "—"),
        "lead_change_pct": _fnum(lead.get("zdf")),
    }


def fetch_boards(board_type: str = "hy", timeout: int = 8, force: bool = False) -> list[dict]:
    """获取板块排行（hy 一级行业 / hy2 二级行业 / gn 概念），带主力净流入与领涨股，自动分页。"""
    if board_type not in ("hy", "hy2", "gn"):
        raise ValueError(f"未知板块类型：{board_type}")
    cache_key = f"boards:{board_type}"
    cached = PRO_BOARD_CACHE.get(cache_key)
    if not force and cached and time.monotonic() - cached[0] < 12:
        return list(cached[1])

    def fetch_page(offset: int) -> tuple[list, int]:
        query = urlencode({
            "board_type": board_type, "sort_type": "PriceRatio",
            "direct": "down", "offset": offset, "count": 200,
        })
        payload = _fetch_json(f"{TX_RANK_BASE}/pt/getRank?{query}", timeout, referer="https://gu.qq.com/")
        if payload.get("code") != 0:
            raise StockFetchError(f"板块接口返回错误：{payload.get('msg')}")
        data = payload.get("data") or {}
        return data.get("rank_list") or [], int(data.get("total") or 0)

    first_rows, total = fetch_page(0)
    pages = [first_rows]
    offsets = list(range(200, min(total, 1000), 200))
    if offsets:
        with ThreadPoolExecutor(max_workers=4) as pool:
            for rows, _tot in pool.map(fetch_page, offsets):
                pages.append(rows)
    seen: dict[str, dict] = {}
    for raw_list in pages:
        for item in raw_list:
            norm = _normalize_board_item(item)
            if norm["code"]:
                seen[norm["code"]] = norm
    result = list(seen.values())
    PRO_BOARD_CACHE[cache_key] = (time.monotonic(), result)
    return list(result)


def _normalize_board_stock(row: dict) -> dict:
    code = str(row.get("code") or "")
    secid = _secid_from_tx_code(code)
    price = _fnum(row.get("zxj"))
    change = _fnum(row.get("zd"))
    prev_close = round(price - change, 4) if (price is not None and change is not None) else None
    turnover_wan = _fnum(row.get("turnover")) or 0.0
    inflow_wan = _fnum(row.get("zljlr")) or 0.0
    in5 = _fnum(row.get("zllr_d5"))
    out5 = _fnum(row.get("zllc_d5"))
    inflow_d5 = (in5 - out5) * 1e4 if (in5 is not None and out5 is not None) else None
    symbol = secid.split(".", 1)[1]
    name = str(row.get("name") or "")
    raw_type = str(row.get("stock_type") or "")
    market = "A股"
    return {
        "code": code,
        "secid": secid,
        "symbol": symbol,
        "name": name,
        "market": market,
        "price": price,
        "change": change,
        "previous_close": prev_close,
        "change_pct": _fnum(row.get("zdf")) or 0.0,
        "turnover_rate": _fnum(row.get("hsl")),
        "volume_ratio": _fnum(row.get("lb")),
        "amplitude": _fnum(row.get("zf")),
        "amount_yuan": turnover_wan * 1e4,
        "pe": _fnum(row.get("pe_ttm")),
        "pb": _fnum(row.get("pn")),
        "market_cap": (_fnum(row.get("zsz")) or 0.0) * 1e8 or None,
        "main_inflow": inflow_wan * 1e4 if row.get("zljlr") is not None else None,
        "main_inflow_d5": inflow_d5,
        "change_d5": _fnum(row.get("zdf_d5")),
        "change_d20": _fnum(row.get("zdf_d20")),
    }


def fetch_board_stocks(board_code: str, sort_type: str = "Turnover", limit: int = 200, timeout: int = 8, force: bool = False) -> list[dict]:
    """获取板块成分股（board_code 传 'aStock' 时为全市场A股，按成交额排序）。"""
    limit = max(1, min(limit, 1000))
    cache_key = f"bstock:{board_code}:{sort_type}:{limit}"
    cached = PRO_BOARD_CACHE.get(cache_key)
    if not force and cached and time.monotonic() - cached[0] < 10:
        return list(cached[1])

    def fetch_page(offset: int) -> list:
        query = urlencode({
            "board_code": board_code, "sort_type": sort_type,
            "direct": "down", "offset": offset, "count": min(200, limit - offset),
        })
        payload = _fetch_json(f"{TX_RANK_BASE}/hs/getBoardRankList?{query}", timeout, referer="https://gu.qq.com/")
        if payload.get("code") != 0:
            raise StockFetchError(f"个股列表接口返回错误：{payload.get('msg')}")
        return (payload.get("data") or {}).get("rank_list") or []

    first = fetch_page(0)
    pages = [first]
    if limit > 200 and len(first) == 200:
        offsets = list(range(200, limit, 200))
        with ThreadPoolExecutor(max_workers=6) as pool:
            pages.extend(list(pool.map(fetch_page, offsets)))
    result = []
    seen = set()
    for rows in pages:
        for item in rows:
            norm = _normalize_board_stock(item)
            if norm["symbol"] and norm["secid"] not in seen:
                seen.add(norm["secid"])
                result.append(norm)
    result = result[:limit]
    snap_cached = PRO_BOARD_CACHE.get("market_snapshot")
    if snap_cached and isinstance(snap_cached[1], dict):
        flow_map = {s["secid"]: s for s in snap_cached[1].get("stocks", [])}
        for item in result:
            ref = flow_map.get(item["secid"])
            if ref is not None and item.get("main_inflow") is None:
                item["main_inflow"] = ref.get("main_inflow")
                if item.get("main_inflow_d5") is None:
                    item["main_inflow_d5"] = ref.get("main_inflow_d5")
    PRO_BOARD_CACHE[cache_key] = (time.monotonic(), result)
    return list(result)


def _is_limit_up(stock: dict) -> bool:
    pct = stock.get("change_pct") or 0.0
    code = stock.get("code") or ""
    lim = 19.8 if code.startswith(("sz30", "sh68")) else 29.8 if code.startswith("bj") else 9.8
    return pct >= lim


def _is_limit_down(stock: dict) -> bool:
    pct = stock.get("change_pct") or 0.0
    code = stock.get("code") or ""
    lim = -19.8 if code.startswith(("sz30", "sh68")) else -29.8 if code.startswith("bj") else -9.8
    return pct <= lim


def fetch_market_snapshot(timeout: int = 10, force: bool = False) -> dict:
    """并发拉取全市场 A 股快照（约 1.3 秒），计算涨跌家数、涨停跌停、成交额与主力净流入。"""
    cache_key = "market_snapshot"
    cached = PRO_BOARD_CACHE.get(cache_key)
    if not force and cached and time.monotonic() - cached[0] < 10:
        return cached[1]

    def fetch_page(offset: int) -> list:
        query = urlencode({
            "board_code": "aStock", "sort_type": "Turnover",
            "direct": "down", "offset": offset, "count": 200,
        })
        last_err: Exception | None = None
        for _ in range(2):
            try:
                payload = _fetch_json(f"{TX_RANK_BASE}/hs/getBoardRankList?{query}", timeout, referer="https://gu.qq.com/")
                if payload.get("code") != 0:
                    raise StockFetchError(str(payload.get("msg") or "接口错误"))
                return (payload.get("data") or {}).get("rank_list") or []
            except Exception as exc:
                last_err = exc
                time.sleep(0.15)
        raise StockFetchError(f"全市场快照分页 {offset} 获取失败：{last_err}")

    # 先取一页拿总数
    first_rows = fetch_page(0)
    if not first_rows:
        raise StockFetchError("全市场快照为空")
    offsets = list(range(200, 5200, 200))
    pages = [first_rows]
    with ThreadPoolExecutor(max_workers=10) as pool:
        futures = [pool.submit(fetch_page, off) for off in offsets]
        for fut in as_completed(futures):
            try:
                pages.append(fut.result())
            except Exception:
                pass

    dedup: dict[str, dict] = {}
    for rows in pages:
        for item in rows:
            norm = _normalize_board_stock(item)
            if norm["symbol"]:
                dedup[norm["secid"]] = norm
    stocks = list(dedup.values())
    up = sum(1 for s in stocks if (s["change_pct"] or 0) > 0)
    down = sum(1 for s in stocks if (s["change_pct"] or 0) < 0)
    flat = max(0, len(stocks) - up - down)
    limit_up = sum(1 for s in stocks if _is_limit_up(s))
    limit_down = sum(1 for s in stocks if _is_limit_down(s))
    amount_yuan = sum(s["amount_yuan"] for s in stocks)
    inflow_yuan = sum(s["main_inflow"] for s in stocks)
    snap = {
        "stocks": stocks, "count": len(stocks), "up": up, "down": down, "flat": flat,
        "limit_up": limit_up, "limit_down": limit_down,
        "amount_yuan": amount_yuan, "main_inflow_yuan": inflow_yuan,
        "updated": datetime.now().strftime("%H:%M:%S"),
    }
    PRO_BOARD_CACHE[cache_key] = (time.monotonic(), snap)
    return snap


def fetch_quote_books(secids: list[str], timeout: int = 6) -> dict[str, dict]:
    """从腾讯批量获取五档盘口、涨停/跌停价、均价。委托量单位为手。"""
    if not secids:
        return {}
    mapping = {_tencent_symbol(secid): secid for secid in dict.fromkeys(secids)}
    url = f"https://qt.gtimg.cn/q={','.join(mapping.keys())}"
    sess = _http_session()
    if sess is not None:
        r = sess.get(url, headers={"Referer": "https://gu.qq.com/"}, timeout=(min(3.0, float(timeout)), float(timeout)))
        r.raise_for_status()
        raw = r.content
    else:
        request = Request(url, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"})
        with urlopen(request, timeout=timeout) as response:
            raw = response.read(1_000_000)
    text = raw.decode("gb18030", "replace")
    result: dict[str, dict] = {}
    for match in re.finditer(r'v_([A-Za-z0-9]+)="([^"]*)"', text):
        sym = match.group(1)
        fields = match.group(2).split("~")
        if len(fields) < 49 or sym not in mapping:
            continue
        bids = []
        asks = []
        for i in range(5):
            bp = _tencent_float(fields, 9 + i * 2) or 0.0
            bv = _tencent_float(fields, 10 + i * 2) or 0.0
            ap = _tencent_float(fields, 19 + i * 2) or 0.0
            av = _tencent_float(fields, 20 + i * 2) or 0.0
            bids.append((bp, bv))
            asks.append((ap, av))
        bid_vol = sum(v for _, v in bids)
        ask_vol = sum(v for _, v in asks)
        total_v = bid_vol + ask_vol
        weibi = (bid_vol - ask_vol) / total_v * 100 if total_v > 0 else None
        result[mapping[sym]] = {
            "bid": bids, "ask": asks,
            "limit_up": _tencent_float(fields, 47),
            "limit_down": _tencent_float(fields, 48),
            "avg_price": _tencent_float(fields, 51),
            "weibi": weibi,
            "weicha": bid_vol - ask_vol if total_v > 0 else None,
            "book_time": fields[30] if len(fields) > 30 else "",
        }
    return result



def quote_from_board_stock(d: dict) -> StockQuote:
    return StockQuote(
        secid=d["secid"], symbol=d["symbol"], name=d["name"], market=d.get("market") or "A股",
        price=d.get("price"), change=d.get("change"), change_percent=d.get("change_pct"),
        open=d.get("open"), high=d.get("high"), low=d.get("low"), previous_close=d.get("previous_close"),
        volume=d.get("volume"), amount=d.get("amount_yuan"), amplitude=d.get("amplitude"),
        turnover_rate=d.get("turnover_rate"), volume_ratio=d.get("volume_ratio"),
        pe=d.get("pe"), pb=d.get("pb"), total_market_cap=d.get("market_cap"),
        sixty_day_change=None, year_change=None, updated=datetime.now(),
    )
# === PRO_FEATURES_END ===
