from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime, time
import json
from pathlib import Path

from paths import DATA_DIR
from screening_client import ScreenedStock, STRATEGIES, screen_stocks
from sector_client import select_sector_etfs
from stock_client import StockQuote, fetch_stocks


TRACKING_PATH = DATA_DIR / "screening_records.json"
LOCK_START = time(14, 45)
LOCK_END = time(14, 55)


class TrackingError(Exception):
    pass


@dataclass(frozen=True)
class TrackingPick:
    selected: ScreenedStock
    selection_date: str
    baseline_price: float
    open_price: float | None
    current_price: float | None
    open_return: float | None
    return_percent: float | None
    current_quote: StockQuote
    locked: bool


@dataclass(frozen=True)
class DailyStat:
    day: str
    average_return: float | None
    wins: int
    losses: int
    neutral: int
    total: int


@dataclass(frozen=True)
class TrackingReport:
    method: str
    view: str
    target_date: str
    picks: list[TrackingPick]
    period_start: str
    recorded_days: int
    settled_days: int
    total_picks: int
    wins: int
    losses: int
    neutral: int
    daily_stats: list[DailyStat]

    @property
    def success_rate(self) -> float:
        return self.wins / self.total_picks * 100 if self.total_picks else 0.0

    @property
    def complete(self) -> bool:
        return self.recorded_days >= 20


def _quote_to_json(quote: StockQuote) -> dict:
    data = asdict(quote)
    data["updated"] = quote.updated.isoformat() if quote.updated else None
    return data


def _quote_from_json(data: dict) -> StockQuote:
    values = dict(data)
    updated = values.get("updated")
    values["updated"] = datetime.fromisoformat(updated) if updated else None
    return StockQuote(**values)


def _selected_to_json(item: ScreenedStock) -> dict:
    return {"quote": _quote_to_json(item.quote), "score": item.score, "reasons": list(item.reasons)}


def _selected_from_json(data: dict) -> ScreenedStock:
    return ScreenedStock(_quote_from_json(data["quote"]), float(data["score"]), tuple(data["reasons"]))


def _in_lock_window(now: datetime) -> bool:
    return LOCK_START <= now.time() <= LOCK_END


class SelectionTracker:
    def __init__(self, path: Path = TRACKING_PATH) -> None:
        self.path = path

    def _load(self) -> dict:
        if not self.path.exists():
            return {"version": 2, "methods": {}}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data.get("methods"), dict):
                raise ValueError("记录结构不正确")
            return data
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            raise TrackingError(f"读取选股记录失败：{exc}") from exc

    def _save(self, data: dict) -> None:
        try:
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            temporary.replace(self.path)
        except OSError as exc:
            raise TrackingError(f"保存选股记录失败：{exc}") from exc

    def _ensure_today(self, records: dict, method: str, timeout: int, now: datetime) -> bool:
        today = now.date().isoformat()
        existing = records.get(today)
        locked = bool(existing and existing.get("locked", True))
        if locked:
            return False
        should_lock = _in_lock_window(now)
        if existing and not should_lock:
            return False
        selected = select_sector_etfs(timeout) if method == "板块轮动" else screen_stocks(method, timeout)
        if len(selected) != 5:
            raise TrackingError("选股未返回 5 只股票")
        records[today] = {
            "created_at": now.isoformat(timespec="seconds"),
            "locked_at": now.isoformat(timespec="seconds") if should_lock else None,
            "locked": should_lock,
            "picks": [_selected_to_json(item) for item in selected],
        }
        return True

    def get_report(
        self,
        method: str,
        timeout: int,
        view: str = "昨日跟踪",
        allow_selection: bool = True,
        now: datetime | None = None,
    ) -> TrackingReport:
        if (method not in STRATEGIES and method != "板块轮动") or view not in {"今日候选", "昨日跟踪", "历史统计"}:
            raise TrackingError("未知的选股方法或视图")
        now = now or datetime.now().astimezone()
        today = now.date().isoformat()
        data = self._load()
        records = data["methods"].setdefault(method, {})
        changed = False
        if view == "今日候选" and allow_selection:
            changed = self._ensure_today(records, method, timeout, now) or changed

        previous_map: dict[str, StockQuote] = {}
        secids: set[str] = set()
        for day, record in records.items():
            locked = bool(record.get("locked", True))
            for raw_pick in record.get("picks", []):
                quote = _quote_from_json(raw_pick["quote"])
                previous_map[quote.secid] = quote
                if locked and day < today and "next_open" not in raw_pick:
                    secids.add(quote.secid)

        target_date = ""
        target_record = None
        if view == "今日候选" and today in records:
            target_date = today
            target_record = records[today]
        elif view == "昨日跟踪":
            previous_days = [day for day, record in records.items() if day < today and record.get("locked", True)]
            if previous_days:
                target_date = sorted(previous_days)[-1]
                target_record = records[target_date]
            elif records:
                target_date = sorted(records)[-1]
                target_record = records[target_date]
        if target_record:
            for raw_pick in target_record.get("picks", []):
                secids.add(raw_pick["quote"]["secid"])

        quotes: dict[str, StockQuote] = {}
        if secids:
            quotes, _ = fetch_stocks(
                sorted(secids), timeout, include_technicals=False, previous=previous_map
            )

        for day, record in records.items():
            if day >= today or not record.get("locked", True):
                continue
            for raw_pick in record.get("picks", []):
                if "next_open" in raw_pick:
                    continue
                quote = quotes.get(raw_pick["quote"]["secid"])
                if now.time() < time(9, 25):
                    continue
                if not quote or quote.open is None or not quote.updated:
                    continue
                if quote.updated.astimezone().date().isoformat() != today:
                    continue
                baseline = float(raw_pick["quote"]["price"])
                raw_pick["next_open"] = quote.open
                raw_pick["next_open_date"] = today
                raw_pick["next_open_return"] = (quote.open / baseline - 1) * 100 if baseline else None
                changed = True
        if changed:
            self._save(data)

        locked_days = sorted(day for day, record in records.items() if record.get("locked", True))
        recent_days = locked_days[-20:]
        daily_stats: list[DailyStat] = []
        wins = losses = neutral = 0
        settled_days = 0
        for day in recent_days:
            returns = [
                float(raw["next_open_return"])
                for raw in records[day].get("picks", [])
                if raw.get("next_open_return") is not None
            ]
            day_wins = sum(value > 0 for value in returns)
            day_losses = sum(value < 0 for value in returns)
            day_neutral = sum(value == 0 for value in returns)
            wins += day_wins
            losses += day_losses
            neutral += day_neutral
            if returns:
                settled_days += 1
            daily_stats.append(DailyStat(
                day=day,
                average_return=sum(returns) / len(returns) if returns else None,
                wins=day_wins,
                losses=day_losses,
                neutral=day_neutral,
                total=len(returns),
            ))

        picks: list[TrackingPick] = []
        if target_record:
            locked = bool(target_record.get("locked", True))
            for raw_pick in target_record.get("picks", []):
                selected = _selected_from_json(raw_pick)
                current = quotes.get(selected.quote.secid, selected.quote)
                has_current = selected.quote.secid in quotes
                current_price = current.price if has_current else None
                baseline = selected.quote.price or 0
                current_return = (current_price / baseline - 1) * 100 if current_price is not None and baseline else None
                open_price = raw_pick.get("next_open")
                open_return = raw_pick.get("next_open_return")
                if target_date < today and open_price is None and has_current and current.updated and now.time() >= time(9, 25):
                    if current.updated.astimezone().date().isoformat() == today:
                        open_price = current.open
                        open_return = (open_price / baseline - 1) * 100 if open_price is not None and baseline else None
                picks.append(TrackingPick(
                    selected=selected,
                    selection_date=target_date,
                    baseline_price=baseline,
                    open_price=open_price,
                    current_price=current_price,
                    open_return=open_return,
                    return_percent=current_return,
                    current_quote=current,
                    locked=locked,
                ))

        return TrackingReport(
            method=method,
            view=view,
            target_date=target_date,
            picks=picks,
            period_start=recent_days[0] if recent_days else today,
            recorded_days=len(recent_days),
            settled_days=settled_days,
            total_picks=wins + losses + neutral,
            wins=wins,
            losses=losses,
            neutral=neutral,
            daily_stats=daily_stats,
        )
