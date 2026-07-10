from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from hashlib import sha256
from json import dumps
from typing import Any
from zoneinfo import ZoneInfo

from harbor_bot.portfolio.market import build_market_quotes
from harbor_bot.portfolio.models import ClosedDailyPanel, DailyPairClose
from harbor_bot.portfolio.simulator import MarketQuote
from harbor_bot.portfolio.spec import PortfolioModelSpec

_NEW_YORK = ZoneInfo("America/New_York")
_ONE_MINUTE = timedelta(minutes=1)
_NEXT_EVENT_EPSILON = timedelta(microseconds=1)
_OANDA_FX_OPEN = time(17, 5)
_OANDA_FX_CLOSE = time(16, 59)


@dataclass(frozen=True)
class DailyAggregate:
    instrument: str
    trading_day: date
    first_ts: datetime
    first_open: Decimal
    bid_open: Decimal | None
    ask_open: Decimal | None
    close_ts: datetime
    close: Decimal
    bid_close: Decimal | None
    ask_close: Decimal | None
    candle_count: int
    gap_count: int

    @classmethod
    def from_mapping(cls, instrument: str, row: Mapping[str, Any]) -> DailyAggregate:
        return cls(
            instrument=instrument,
            trading_day=_date(row["day"]),
            first_ts=_utc(row["first_ts"]),
            first_open=Decimal(str(row["first_open"])),
            bid_open=_optional_decimal(row.get("bid_open")),
            ask_open=_optional_decimal(row.get("ask_open")),
            close_ts=_utc(row["close_ts"]),
            close=Decimal(str(row["close"])),
            bid_close=_optional_decimal(row.get("bid_close")),
            ask_close=_optional_decimal(row.get("ask_close")),
            candle_count=int(row["candle_count"]),
            gap_count=int(row["gap_count"]),
        )

    def __post_init__(self) -> None:
        if not self.instrument:
            msg = "daily aggregate instrument cannot be empty"
            raise ValueError(msg)
        if self.first_ts >= self.close_ts:
            msg = "daily aggregate close_ts must follow first_ts"
            raise ValueError(msg)
        if self.first_open <= 0 or self.close <= 0:
            msg = "daily aggregate prices must be positive"
            raise ValueError(msg)
        if self.candle_count <= 0 or self.gap_count < 0:
            msg = "daily aggregate counts are invalid"
            raise ValueError(msg)

    @property
    def decision_as_of(self) -> datetime:
        return self.close_ts + _ONE_MINUTE

    def quality_failures(self) -> tuple[str, ...]:
        expected_start, expected_end = trading_day_boundaries(self.trading_day)
        expected_count = int((expected_end - expected_start) / _ONE_MINUTE)
        failures: list[str] = []
        if self.trading_day.weekday() >= 5:
            failures.append("non_trading_weekday")
        if self.first_ts != expected_start:
            failures.append("missing_open_boundary")
        if self.close_ts != expected_end - _ONE_MINUTE:
            failures.append("missing_close_boundary")
        if self.candle_count != expected_count:
            failures.append("incomplete_candle_count")
        if self.gap_count:
            failures.append("internal_m1_gap")
        if None in (self.bid_open, self.ask_open, self.bid_close, self.ask_close):
            failures.append("missing_bid_ask_ohlc")
        if (
            self.bid_open is not None
            and self.ask_open is not None
            and self.bid_open > self.ask_open
        ):
            failures.append("crossed_open_quote")
        elif (
            self.bid_open is not None
            and self.ask_open is not None
            and not self.bid_open <= self.first_open <= self.ask_open
        ):
            failures.append("midpoint_outside_open_quote")
        if (
            self.bid_close is not None
            and self.ask_close is not None
            and self.bid_close > self.ask_close
        ):
            failures.append("crossed_close_quote")
        elif (
            self.bid_close is not None
            and self.ask_close is not None
            and not self.bid_close <= self.close <= self.ask_close
        ):
            failures.append("midpoint_outside_close_quote")
        return tuple(failures)


@dataclass(frozen=True)
class DataExclusion:
    trading_day: date
    reasons: tuple[str, ...]
    instruments: tuple[str, ...]

    def to_jsonable(self) -> dict[str, object]:
        return {
            "trading_day": self.trading_day.isoformat(),
            "reasons": list(self.reasons),
            "instruments": list(self.instruments),
        }


@dataclass(frozen=True)
class SynchronizedMarketDay:
    trading_day: date
    panel: ClosedDailyPanel
    opening_quotes: tuple[MarketQuote, ...]

    def __post_init__(self) -> None:
        if tuple(quote.instrument for quote in self.opening_quotes) != self.panel.instruments:
            msg = "opening quotes and panel must use the same sorted pair universe"
            raise ValueError(msg)


@dataclass(frozen=True)
class MarketDataSet:
    model_fingerprint: str
    days: tuple[SynchronizedMarketDay, ...]
    exclusions: tuple[DataExclusion, ...]
    data_fingerprint: str

    @property
    def confirmation_ready(self) -> bool:
        return bool(self.days) and not self.blocking_exclusions

    @property
    def blocking_exclusions(self) -> tuple[DataExclusion, ...]:
        return tuple(
            item for item in self.exclusions if set(item.reasons) != {"full_universe_missing"}
        )

    def to_manifest(self) -> dict[str, object]:
        return {
            "model_fingerprint": self.model_fingerprint,
            "data_fingerprint": self.data_fingerprint,
            "day_count": len(self.days),
            "from": self.days[0].trading_day.isoformat() if self.days else None,
            "to": self.days[-1].trading_day.isoformat() if self.days else None,
            "exclusions": [item.to_jsonable() for item in self.exclusions],
            "blocking_exclusion_count": len(self.blocking_exclusions),
            "confirmation_ready": self.confirmation_ready,
        }


def build_market_dataset(
    rows_by_instrument: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    spec: PortfolioModelSpec,
) -> MarketDataSet:
    supplied = tuple(sorted(rows_by_instrument))
    if supplied != spec.pair_universe:
        msg = "daily rows must cover exactly the frozen model pair universe"
        raise ValueError(msg)
    rows = {
        instrument: _index_aggregates(instrument, rows_by_instrument[instrument])
        for instrument in supplied
    }
    observed_days = sorted({day for instrument_rows in rows.values() for day in instrument_rows})
    all_days = _candidate_weekdays(observed_days)
    synchronized: list[SynchronizedMarketDay] = []
    exclusions: list[DataExclusion] = []
    fingerprint_rows: list[dict[str, object]] = []
    for trading_day in all_days:
        available = {
            instrument: rows[instrument][trading_day]
            for instrument in supplied
            if trading_day in rows[instrument]
        }
        missing = tuple(sorted(set(supplied) - set(available)))
        failures_by_instrument = {
            instrument: aggregate.quality_failures()
            for instrument, aggregate in available.items()
            if aggregate.quality_failures()
        }
        first_timestamps = {item.first_ts for item in available.values()}
        decision_timestamps = {item.decision_as_of for item in available.values()}
        reasons: list[str] = []
        affected = set(missing) | set(failures_by_instrument)
        if missing:
            reasons.append("full_universe_missing" if not available else "missing_instrument")
        reasons.extend(
            sorted({reason for failures in failures_by_instrument.values() for reason in failures})
        )
        if len(first_timestamps) > 1:
            reasons.append("unsynchronized_open")
            affected.update(available)
        if len(decision_timestamps) > 1:
            reasons.append("unsynchronized_close")
            affected.update(available)
        if reasons:
            exclusions.append(
                DataExclusion(
                    trading_day=trading_day,
                    reasons=tuple(sorted(set(reasons))),
                    instruments=tuple(sorted(affected)),
                )
            )
            continue

        aggregates = tuple(available[instrument] for instrument in supplied)
        decision_as_of = aggregates[0].decision_as_of
        first_ts = aggregates[0].first_ts
        panel = ClosedDailyPanel(
            as_of=decision_as_of,
            closes=tuple(
                DailyPairClose(
                    instrument=aggregate.instrument,
                    as_of=decision_as_of,
                    close=float(aggregate.close),
                )
                for aggregate in aggregates
            ),
        )
        quotes = build_market_quotes(
            # The next M1 open and prior M1 close share a timestamp boundary.
            # Preserve their event ordering explicitly without pretending the
            # decision was available before the closing candle completed.
            as_of=first_ts + _NEXT_EVENT_EPSILON,
            bids={
                aggregate.instrument: float(_required(aggregate.bid_open))
                for aggregate in aggregates
            },
            asks={
                aggregate.instrument: float(_required(aggregate.ask_open))
                for aggregate in aggregates
            },
            home_currency=spec.home_currency,
        )
        synchronized.append(
            SynchronizedMarketDay(
                trading_day=trading_day,
                panel=panel,
                opening_quotes=quotes,
            )
        )
        fingerprint_rows.extend(_fingerprint_row(item) for item in aggregates)
    data_fingerprint = sha256(
        dumps(
            {
                "rows": fingerprint_rows,
                "exclusions": [item.to_jsonable() for item in exclusions],
            },
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
    ).hexdigest()
    return MarketDataSet(
        model_fingerprint=spec.fingerprint(),
        days=tuple(synchronized),
        exclusions=tuple(exclusions),
        data_fingerprint=data_fingerprint,
    )


def trading_day_boundaries(trading_day: date) -> tuple[datetime, datetime]:
    """Return OANDA's executable FX session as a half-open UTC interval.

    OANDA closes FX from 16:59 through 17:05 New York time. A complete M1
    session therefore begins with the 17:05 candle on the prior calendar day
    and ends when the 16:58 candle closes at 16:59. Keeping the interval
    half-open makes the expected count and the closed-decision timestamp exact.
    """
    prior_day = trading_day - timedelta(days=1)
    start = datetime.combine(prior_day, _OANDA_FX_OPEN, tzinfo=_NEW_YORK).astimezone(UTC)
    end = datetime.combine(trading_day, _OANDA_FX_CLOSE, tzinfo=_NEW_YORK).astimezone(UTC)
    return start, end


def _fingerprint_row(row: DailyAggregate) -> dict[str, object]:
    return {
        "instrument": row.instrument,
        "trading_day": row.trading_day.isoformat(),
        "first_ts": row.first_ts.isoformat(),
        "bid_open": str(row.bid_open),
        "ask_open": str(row.ask_open),
        "close_ts": row.close_ts.isoformat(),
        "close": str(row.close),
        "bid_close": str(row.bid_close),
        "ask_close": str(row.ask_close),
        "candle_count": row.candle_count,
        "gap_count": row.gap_count,
    }


def _index_aggregates(
    instrument: str,
    raw_rows: Sequence[Mapping[str, Any]],
) -> dict[date, DailyAggregate]:
    indexed: dict[date, DailyAggregate] = {}
    for raw_row in raw_rows:
        aggregate = DailyAggregate.from_mapping(instrument, raw_row)
        if aggregate.trading_day in indexed:
            msg = (
                f"duplicate daily aggregate for {instrument} on {aggregate.trading_day.isoformat()}"
            )
            raise ValueError(msg)
        indexed[aggregate.trading_day] = aggregate
    return indexed


def _candidate_weekdays(observed_days: Sequence[date]) -> list[date]:
    if not observed_days:
        return []
    candidate: list[date] = []
    current = observed_days[0]
    last = observed_days[-1]
    while current <= last:
        if current.weekday() < 5:
            candidate.append(current)
        current += timedelta(days=1)
    return candidate


def _required(value: Decimal | None) -> Decimal:
    if value is None:  # guarded by quality_failures; retained for type narrowing
        msg = "bid/ask value is required"
        raise ValueError(msg)
    return value


def _optional_decimal(value: Any) -> Decimal | None:
    return None if value is None else Decimal(str(value))


def _date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value))


def _utc(value: Any) -> datetime:
    if not isinstance(value, datetime):
        value = datetime.fromisoformat(str(value))
    if value.tzinfo is None or value.utcoffset() is None:
        msg = "daily aggregate timestamps must be timezone-aware"
        raise ValueError(msg)
    return value.astimezone(UTC)
