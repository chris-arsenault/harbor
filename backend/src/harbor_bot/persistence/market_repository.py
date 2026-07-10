from collections.abc import Mapping
from datetime import UTC, date, datetime, time, timedelta
from datetime import date as Date
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import and_, func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from harbor_bot.persistence.schema import candles, sessions

_UTC_OFFSET = timedelta(0)
_M1 = timedelta(minutes=1)
_NEW_YORK = ZoneInfo("America/New_York")
_BID_ASK_COLUMNS = (
    "bid_o",
    "bid_h",
    "bid_l",
    "bid_c",
    "ask_o",
    "ask_h",
    "ask_l",
    "ask_c",
)


class CandleContinuityError(ValueError):
    """Raised when a research daily bar contains an internal M1 hole."""


async def upsert_candle(
    connection: AsyncConnection,
    *,
    instrument: str,
    ts: datetime,
    o: Decimal,
    h: Decimal,
    low: Decimal,
    c: Decimal,
    volume: int,
    complete: bool,
    bid_o: Decimal | None = None,
    bid_h: Decimal | None = None,
    bid_l: Decimal | None = None,
    bid_c: Decimal | None = None,
    ask_o: Decimal | None = None,
    ask_h: Decimal | None = None,
    ask_l: Decimal | None = None,
    ask_c: Decimal | None = None,
    replace_existing: bool = True,
) -> None:
    ts = _require_aware_utc(ts)
    values = {
        "instrument": instrument,
        "ts": ts,
        "o": o,
        "h": h,
        "l": low,
        "c": c,
        "volume": volume,
        "complete": complete,
        "bid_o": bid_o,
        "bid_h": bid_h,
        "bid_l": bid_l,
        "bid_c": bid_c,
        "ask_o": ask_o,
        "ask_h": ask_h,
        "ask_l": ask_l,
        "ask_c": ask_c,
    }
    insert_statement = insert(candles).values(**values)
    if replace_existing:
        update_values = {
            key: (
                func.coalesce(insert_statement.excluded[key], candles.c[key])
                if key in _BID_ASK_COLUMNS
                else value
            )
            for key, value in values.items()
            if key not in ("instrument", "ts")
        }
        statement = insert_statement.on_conflict_do_update(
            index_elements=[candles.c.instrument, candles.c.ts],
            set_=update_values,
        )
    else:
        statement = insert_statement.on_conflict_do_nothing(
            index_elements=[candles.c.instrument, candles.c.ts]
        )
    await connection.execute(statement)


async def list_candles(
    connection: AsyncConnection,
    *,
    instrument: str,
) -> list[dict[str, Any]]:
    result = await connection.execute(
        select(
            candles.c.instrument,
            candles.c.ts,
            candles.c.o,
            candles.c.h,
            candles.c.l,
            candles.c.c,
            candles.c.volume,
            candles.c.complete,
            candles.c.bid_o,
            candles.c.bid_h,
            candles.c.bid_l,
            candles.c.bid_c,
            candles.c.ask_o,
            candles.c.ask_h,
            candles.c.ask_l,
            candles.c.ask_c,
        )
        .where(candles.c.instrument == instrument)
        .order_by(candles.c.ts)
    )
    return [dict(row) for row in result.mappings()]


async def list_candles_range(
    connection: AsyncConnection,
    *,
    instrument: str,
    start: datetime,
    end: datetime,
) -> list[dict[str, Any]]:
    result = await connection.execute(
        select(
            candles.c.instrument,
            candles.c.ts,
            candles.c.o,
            candles.c.h,
            candles.c.l,
            candles.c.c,
            candles.c.volume,
            candles.c.complete,
            candles.c.bid_o,
            candles.c.bid_h,
            candles.c.bid_l,
            candles.c.bid_c,
            candles.c.ask_o,
            candles.c.ask_h,
            candles.c.ask_l,
            candles.c.ask_c,
        )
        .where(
            candles.c.instrument == instrument,
            candles.c.ts >= _require_aware_utc(start),
            candles.c.ts <= _require_aware_utc(end),
            candles.c.complete.is_(True),
        )
        .order_by(candles.c.ts)
    )
    return [dict(row) for row in result.mappings()]


async def list_candles_at_timestamp(
    connection: AsyncConnection,
    *,
    instruments: tuple[str, ...],
    ts: datetime,
) -> list[dict[str, Any]]:
    """Read one synchronized persisted candle boundary for a portfolio adapter."""
    if not instruments:
        return []
    result = await connection.execute(
        select(
            candles.c.instrument,
            candles.c.ts,
            candles.c.o,
            candles.c.c,
            candles.c.complete,
            candles.c.bid_o,
            candles.c.bid_c,
            candles.c.ask_o,
            candles.c.ask_c,
        )
        .where(
            candles.c.instrument.in_(instruments),
            candles.c.ts == _require_aware_utc(ts),
            candles.c.complete.is_(True),
        )
        .order_by(candles.c.instrument)
    )
    return [dict(row) for row in result.mappings()]


_DAILY_AGGREGATE_SQL = text(
    """
    WITH local_candles AS (
        SELECT
            CASE
                WHEN (timezone('America/New_York', ts))::time >= CAST(:rollover AS time)
                THEN ((timezone('America/New_York', ts))::date + 1)
                ELSE (timezone('America/New_York', ts))::date
            END AS trading_day,
            ts, o, h, l, c, bid_o, bid_c, ask_o, ask_c
        FROM candles
        WHERE instrument = :instrument
          AND ts >= :start
          AND ts <= :end
          AND complete IS TRUE
    ), ordered_candles AS (
        SELECT
            trading_day, ts, o, h, l, c, bid_o, bid_c, ask_o, ask_c,
            lag(ts) OVER (PARTITION BY trading_day ORDER BY ts) AS previous_ts
        FROM local_candles
    )
    SELECT
        trading_day AS day,
        max(h) AS high,
        min(l) AS low,
        (array_agg(o ORDER BY ts ASC))[1] AS first_open,
        (array_agg(ts ORDER BY ts ASC))[1] AS first_ts,
        (array_agg(bid_o ORDER BY ts ASC))[1] AS bid_open,
        (array_agg(ask_o ORDER BY ts ASC))[1] AS ask_open,
        (array_agg(c ORDER BY ts DESC))[1] AS close,
        (array_agg(ts ORDER BY ts DESC))[1] AS close_ts,
        (array_agg(bid_c ORDER BY ts DESC))[1] AS bid_close,
        (array_agg(ask_c ORDER BY ts DESC))[1] AS ask_close,
        count(*) AS candle_count,
        count(*) FILTER (WHERE ts - previous_ts > interval '1 minute') AS gap_count,
        coalesce(max(extract(epoch FROM (ts - previous_ts))) / 60, 0) AS max_gap_minutes
    FROM ordered_candles
    GROUP BY trading_day
    ORDER BY trading_day
    """
)


async def list_daily_candle_aggregates(
    connection: AsyncConnection,
    *,
    instrument: str,
    start: datetime,
    end: datetime,
    require_contiguous: bool = True,
) -> list[dict[str, Any]]:
    """Daily bars aggregated in SQL under the New York 17:00 trading-day
    convention (``timezone('America/New_York', ts)`` is DST-correct, not a
    hardcoded offset).

    Research probes that only need daily resolution read ~100-700 rows per
    instrument this way instead of materializing 100k+ M1 candles in Python.
    Internal M1 gaps are exposed on every row and rejected by default. Gaps
    between trading days are intentionally ignored, so normal weekends and
    full market holidays do not create false continuity failures.
    """
    result = await connection.execute(
        _DAILY_AGGREGATE_SQL,
        {
            "instrument": instrument,
            "start": _require_aware_utc(start),
            "end": _require_aware_utc(end),
            "rollover": time(17, 0),
        },
    )
    rows = [_daily_aggregate_row(row) for row in result.mappings()]
    if require_contiguous:
        _require_contiguous_daily_rows(instrument, rows)
    return rows


async def get_candle_coverage(
    connection: AsyncConnection,
    *,
    instrument: str,
) -> dict[str, Any]:
    result = await connection.execute(
        select(
            func.count(candles.c.id).label("candle_count"),
            func.min(candles.c.ts).label("from_ts"),
            func.max(candles.c.ts).label("to_ts"),
        ).where(candles.c.instrument == instrument, candles.c.complete.is_(True))
    )
    row = result.mappings().one()
    return {
        "instrument": instrument,
        "candle_count": int(row["candle_count"]),
        "from": row["from_ts"],
        "to": row["to_ts"],
    }


async def get_candle_coverage_with_quality(
    connection: AsyncConnection,
    *,
    instrument: str,
) -> dict[str, Any]:
    result = await connection.execute(
        select(
            func.count(candles.c.id).label("candle_count"),
            func.min(candles.c.ts).label("from_ts"),
            func.max(candles.c.ts).label("to_ts"),
            func.count(candles.c.id).filter(_bid_ask_extremes()).label("bid_ask_count"),
            func.count(candles.c.id).filter(_complete_bid_ask_ohlc()).label("bid_ask_ohlc_count"),
        ).where(candles.c.instrument == instrument, candles.c.complete.is_(True))
    )
    row = result.mappings().one()
    return {
        "instrument": instrument,
        "candle_count": int(row["candle_count"]),
        "from": row["from_ts"],
        "to": row["to_ts"],
        "bid_ask_count": int(row["bid_ask_count"]),
        "bid_ask_ohlc_count": int(row["bid_ask_ohlc_count"]),
    }


async def get_bulk_candle_coverage(
    connection: AsyncConnection,
    *,
    instruments: tuple[str, ...],
) -> list[dict[str, Any]]:
    result = await connection.execute(
        select(
            candles.c.instrument,
            func.count(candles.c.id).label("candle_count"),
            func.min(candles.c.ts).label("from_ts"),
            func.max(candles.c.ts).label("to_ts"),
            func.count(candles.c.id).filter(_bid_ask_extremes()).label("bid_ask_count"),
            func.count(candles.c.id).filter(_complete_bid_ask_ohlc()).label("bid_ask_ohlc_count"),
        )
        .where(candles.c.instrument.in_(instruments), candles.c.complete.is_(True))
        .group_by(candles.c.instrument)
    )
    by_instrument = {
        row["instrument"]: {
            "instrument": row["instrument"],
            "candle_count": int(row["candle_count"]),
            "from": row["from_ts"],
            "to": row["to_ts"],
            "bid_ask_count": int(row["bid_ask_count"]),
            "bid_ask_ohlc_count": int(row["bid_ask_ohlc_count"]),
        }
        for row in result.mappings()
    }
    empty = {
        "candle_count": 0,
        "from": None,
        "to": None,
        "bid_ask_count": 0,
        "bid_ask_ohlc_count": 0,
    }
    return [by_instrument.get(inst, {"instrument": inst, **empty}) for inst in instruments]


async def get_daily_candle_coverage(
    connection: AsyncConnection,
    *,
    instruments: tuple[str, ...],
    start: Date,
    end: Date,
) -> list[dict[str, Any]]:
    """Return explicit UTC-day completeness and price-quality semantics.

    A row is ``quality=complete`` only when every expected M1 timestamp for
    that UTC market-day segment is present. Saturday is never expected;
    Sunday and Friday expectations use the New York 17:00 open/close converted
    through ``zoneinfo`` so DST never relies on a fixed UTC offset.
    """
    start_ts = datetime.combine(start, datetime.min.time(), tzinfo=UTC)
    end_ts = datetime.combine(end + timedelta(days=1), datetime.min.time(), tzinfo=UTC)
    day_column = func.date(func.timezone("UTC", candles.c.ts))
    ordered = (
        select(
            candles.c.instrument.label("instrument"),
            candles.c.ts.label("ts"),
            day_column.label("day"),
            candles.c.bid_o,
            candles.c.bid_h,
            candles.c.bid_l,
            candles.c.bid_c,
            candles.c.ask_o,
            candles.c.ask_h,
            candles.c.ask_l,
            candles.c.ask_c,
            func.lag(candles.c.ts)
            .over(
                partition_by=(candles.c.instrument, day_column),
                order_by=candles.c.ts,
            )
            .label("previous_ts"),
        )
        .where(
            candles.c.instrument.in_(instruments),
            candles.c.ts >= start_ts,
            candles.c.ts < end_ts,
            candles.c.complete.is_(True),
        )
        .subquery()
    )
    full_bid_ask = and_(
        ordered.c.bid_o.isnot(None),
        ordered.c.bid_h.isnot(None),
        ordered.c.bid_l.isnot(None),
        ordered.c.bid_c.isnot(None),
        ordered.c.ask_o.isnot(None),
        ordered.c.ask_h.isnot(None),
        ordered.c.ask_l.isnot(None),
        ordered.c.ask_c.isnot(None),
    )
    bid_ask_extremes = and_(
        ordered.c.bid_h.isnot(None),
        ordered.c.bid_l.isnot(None),
        ordered.c.ask_h.isnot(None),
        ordered.c.ask_l.isnot(None),
    )
    gap = ordered.c.ts - ordered.c.previous_ts
    result = await connection.execute(
        select(
            ordered.c.instrument,
            ordered.c.day,
            func.count().label("candle_count"),
            func.count().filter(bid_ask_extremes).label("bid_ask_count"),
            func.count().filter(full_bid_ask).label("bid_ask_ohlc_count"),
            func.min(ordered.c.ts).label("first_ts"),
            func.max(ordered.c.ts).label("last_ts"),
            func.count().filter(ordered.c.previous_ts.isnot(None), gap > _M1).label("gap_count"),
            func.coalesce(func.max(func.extract("epoch", gap)) / 60, 0).label("max_gap_minutes"),
        )
        .group_by(ordered.c.instrument, ordered.c.day)
        .order_by(ordered.c.instrument, ordered.c.day)
    )
    return [_utc_day_coverage_row(row) for row in result.mappings()]


async def get_prior_day_range(
    connection: AsyncConnection,
    *,
    instrument: str,
    day: date,
) -> dict[str, Decimal] | None:
    """High/low of the prior UTC calendar day's complete candles, for a
    previous-day-high/low reference line on the chart."""
    prior = day - timedelta(days=1)
    result = await connection.execute(
        select(
            func.max(candles.c.h).label("high"),
            func.min(candles.c.l).label("low"),
        ).where(
            candles.c.instrument == instrument,
            func.date(candles.c.ts) == prior,
            candles.c.complete.is_(True),
        )
    )
    row = result.mappings().one()
    if row["high"] is None or row["low"] is None:
        return None
    return {"high": row["high"], "low": row["low"]}


async def get_bid_ask_candle_count(
    connection: AsyncConnection,
    *,
    instrument: str,
) -> int:
    result = await connection.execute(
        select(func.count(candles.c.id)).where(
            candles.c.instrument == instrument,
            candles.c.complete.is_(True),
            _bid_ask_extremes(),
        )
    )
    return int(result.scalar_one())


async def get_bid_ask_ohlc_candle_count(
    connection: AsyncConnection,
    *,
    instrument: str,
) -> int:
    """Count rows with all eight bid/ask OHLC components available."""
    result = await connection.execute(
        select(func.count(candles.c.id)).where(
            candles.c.instrument == instrument,
            candles.c.complete.is_(True),
            _complete_bid_ask_ohlc(),
        )
    )
    return int(result.scalar_one())


async def latest_complete_candle_window(
    connection: AsyncConnection,
    *,
    instrument: str,
    required_days: int,
) -> dict[str, Any] | None:
    """Select the latest run of quality-complete UTC market days.

    A 50% surplus gives downstream session evaluability checks room without
    letting a one-candle date masquerade as a loaded day. Trailing partial days
    (including the current day) are skipped; an internal partial day breaks the
    candidate run. Closed weekends and holidays have no row and remain safe.
    """
    if required_days <= 0:
        msg = "required_days must be positive"
        raise ValueError(msg)

    coverage = await get_candle_coverage(connection, instrument=instrument)
    if coverage["from"] is None or coverage["to"] is None:
        return None

    rows = await get_daily_candle_coverage(
        connection,
        instruments=(instrument,),
        start=coverage["from"].date(),
        end=coverage["to"].date(),
    )
    fetch_limit = max(required_days, int(required_days * 1.5))
    dates: list[date] = []
    for row in reversed(rows):
        if not row["expected"]:
            continue
        if row["quality"] != "complete":
            if dates:
                break
            continue
        dates.append(row["day"])
        if len(dates) >= fetch_limit:
            break
    if len(dates) < required_days:
        return None

    midnight = datetime.min.time()
    day_after_latest = dates[0] + timedelta(days=1)
    latest_ts = datetime.combine(day_after_latest, midnight, tzinfo=UTC) - timedelta(microseconds=1)
    earliest_ts = datetime.combine(dates[-1], midnight, tzinfo=UTC)
    return {
        "instrument": instrument,
        "from": earliest_ts,
        "to": latest_ts,
        "required_days": required_days,
        "coverage": coverage,
    }


def _to_date(value: Any) -> date:
    if isinstance(value, date):
        return value
    return datetime.fromisoformat(str(value)).date()


def _utc_day_coverage_row(row: Mapping[str, Any]) -> dict[str, Any]:
    day = _to_date(row["day"])
    window = _utc_market_day_window(day)
    expected = window is not None
    expected_count = 0
    boundary_complete = False
    if window is not None:
        expected_start, expected_end = window
        expected_count = int((expected_end - expected_start) / _M1)
        boundary_complete = (
            row["first_ts"] == expected_start and row["last_ts"] == expected_end - _M1
        )

    candle_count = int(row["candle_count"])
    bid_ask_count = int(row["bid_ask_count"])
    bid_ask_ohlc_count = int(row["bid_ask_ohlc_count"])
    gap_count = int(row["gap_count"])
    continuous = gap_count == 0
    if not expected:
        quality = "not_expected"
    elif candle_count == expected_count and boundary_complete and continuous:
        quality = "complete"
    else:
        quality = "partial"

    if bid_ask_ohlc_count == candle_count:
        price_quality = "bid_ask_ohlc"
    elif bid_ask_count == candle_count:
        price_quality = "bid_ask_extremes"
    elif bid_ask_count > 0 or bid_ask_ohlc_count > 0:
        price_quality = "mixed"
    else:
        price_quality = "midpoint_only"
    return {
        "instrument": row["instrument"],
        "day": day,
        "expected": expected,
        "expected_candle_count": expected_count,
        "candle_count": candle_count,
        "bid_ask_count": bid_ask_count,
        "bid_ask_ohlc_count": bid_ask_ohlc_count,
        "price_quality": price_quality,
        "first_ts": row["first_ts"],
        "last_ts": row["last_ts"],
        # Compact aliases keep the coverage payload convenient for status consumers.
        "first": row["first_ts"],
        "last": row["last_ts"],
        "boundary_complete": boundary_complete,
        "continuous": continuous,
        "gap_count": gap_count,
        "max_gap_minutes": float(row["max_gap_minutes"]),
        "quality": quality,
    }


def _utc_market_day_window(day: date) -> tuple[datetime, datetime] | None:
    midnight = datetime.combine(day, time.min, tzinfo=UTC)
    if day.weekday() == 5:  # Saturday: the spot-FX market is closed.
        return None
    if day.weekday() == 6:  # Sunday begins at the New York 17:00 reopen.
        start = datetime.combine(day, time(17, 0), tzinfo=_NEW_YORK).astimezone(UTC)
        return start, midnight + timedelta(days=1)
    if day.weekday() == 4:  # Friday ends at New York 17:00.
        end = datetime.combine(day, time(17, 0), tzinfo=_NEW_YORK).astimezone(UTC)
        return midnight, end
    return midnight, midnight + timedelta(days=1)


def _daily_aggregate_row(row: Mapping[str, Any]) -> dict[str, Any]:
    result = dict(row)
    result["day"] = _to_date(result["day"])
    result["candle_count"] = int(result["candle_count"])
    result["gap_count"] = int(result["gap_count"])
    result["max_gap_minutes"] = float(result["max_gap_minutes"])
    result["continuous"] = result["gap_count"] == 0
    result["continuity_quality"] = "complete" if result["continuous"] else "gapped"
    return result


def _require_contiguous_daily_rows(instrument: str, rows: list[dict[str, Any]]) -> None:
    for row in rows:
        if row["continuous"]:
            continue
        msg = (
            f"{instrument} trading day {row['day'].isoformat()} has "
            f"{row['gap_count']} internal M1 continuity gap(s); "
            f"maximum gap is {row['max_gap_minutes']:g} minutes"
        )
        raise CandleContinuityError(msg)


async def upsert_session_levels(
    connection: AsyncConnection,
    *,
    date: Date,
    instrument: str,
    asia_high: Decimal,
    asia_low: Decimal,
    london_high: Decimal,
    london_low: Decimal,
) -> None:
    statement = (
        insert(sessions)
        .values(
            date=date,
            instrument=instrument,
            asia_high=asia_high,
            asia_low=asia_low,
            london_high=london_high,
            london_low=london_low,
        )
        .on_conflict_do_update(
            index_elements=[sessions.c.date, sessions.c.instrument],
            set_={
                "asia_high": asia_high,
                "asia_low": asia_low,
                "london_high": london_high,
                "london_low": london_low,
            },
        )
    )
    await connection.execute(statement)


async def get_session_levels(
    connection: AsyncConnection,
    *,
    date: Date,
    instrument: str,
) -> dict[str, Any] | None:
    result = await connection.execute(
        select(
            sessions.c.date,
            sessions.c.instrument,
            sessions.c.asia_high,
            sessions.c.asia_low,
            sessions.c.london_high,
            sessions.c.london_low,
        ).where(sessions.c.date == date, sessions.c.instrument == instrument)
    )
    row = result.mappings().first()
    if row is None:
        return None
    return dict(row)


def candle_record_from_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """Shape a persisted candle row into a backtester/optimizer record, carrying
    every available bid/ask OHLC component. Legacy extreme-only rows remain
    valid, while repaired rows support spread-aware opens and closes."""
    record: dict[str, Any] = {
        "instrument": row["instrument"],
        "ts": row["ts"].isoformat(),
        "o": str(row["o"]),
        "h": str(row["h"]),
        "low": str(row["l"]),
        "c": str(row["c"]),
        "volume": row["volume"],
        "complete": row["complete"],
    }
    bid = _ohlc_components(
        row.get("bid_o"),
        row.get("bid_h"),
        row.get("bid_l"),
        row.get("bid_c"),
    )
    ask = _ohlc_components(
        row.get("ask_o"),
        row.get("ask_h"),
        row.get("ask_l"),
        row.get("ask_c"),
    )
    if bid is not None:
        record["bid"] = bid
    if ask is not None:
        record["ask"] = ask
    return record


def _ohlc_components(
    open_price: Any,
    high: Any,
    low: Any,
    close: Any,
) -> dict[str, str] | None:
    values = {
        key: str(value)
        for key, value in (("o", open_price), ("h", high), ("l", low), ("c", close))
        if value is not None
    }
    return values or None


def _complete_bid_ask_ohlc():
    return and_(
        candles.c.bid_o.isnot(None),
        candles.c.bid_h.isnot(None),
        candles.c.bid_l.isnot(None),
        candles.c.bid_c.isnot(None),
        candles.c.ask_o.isnot(None),
        candles.c.ask_h.isnot(None),
        candles.c.ask_l.isnot(None),
        candles.c.ask_c.isnot(None),
    )


def _bid_ask_extremes():
    return and_(
        candles.c.bid_h.isnot(None),
        candles.c.bid_l.isnot(None),
        candles.c.ask_h.isnot(None),
        candles.c.ask_l.isnot(None),
    )


def _require_aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() != _UTC_OFFSET:
        msg = "candle timestamps must be timezone-aware UTC datetimes"
        raise ValueError(msg)
    return value.astimezone(UTC)
