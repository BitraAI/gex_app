"""Shared utility functions deduplicated across the GEX app codebase."""

from __future__ import annotations

import json
import logging
import os
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

logger = logging.getLogger(__name__)

# Market-hours helpers run on every fragment tick, so keep the timezone and
# holiday tables module-level instead of rebuilding them on each call.
_NY_TZ = ZoneInfo("America/New_York")
# Fixed-date holidays (the existing approximations; kept as-is).
_MARKET_HOLIDAYS = frozenset({
    (1, 1),    # New Year's Day
    (1, 15),   # MLK Day (3rd Mon in Jan - approximated)
    (2, 19),   # Presidents Day (3rd Mon in Feb - approximated)
    (5, 27),   # Memorial Day (Last Mon in May - approximated)
    (6, 19),   # Juneteenth
    (7, 4),    # Independence Day
    (9, 2),    # Labor Day (1st Mon in Sep - approximated)
    (10, 14),  # Columbus Day (2nd Mon in Oct - approximated)
    (11, 11),  # Veterans Day
    (11, 28),  # Thanksgiving (4th Thu in Nov - approximated)
    (12, 25),  # Christmas
})
# Weekday holidays observed on the following Monday.
_OBSERVED_MONDAY_HOLIDAYS = frozenset({
    (1, 16),   # MLK observed
    (2, 20),   # Presidents observed
    (5, 28),   # Memorial observed
    (9, 3),    # Labor observed
    (10, 15),  # Columbus observed
    (11, 29),  # Thanksgiving observed
    (12, 26),  # Christmas observed
    (12, 31),  # New Year observed
    (1, 2),    # New Year observed
    (7, 5),    # July 4 observed
})


def extract_quote_last(quote: dict | None, *, prefer_mark: bool = False) -> float | None:
    """Pull the usable "last" price out of a Schwab quote payload.

    Shared by every quote consumer (flow grid, candlestick header, index
    spot poller).  Default precedence is ``lastPrice`` → ``mark`` →
    ``closePrice``; ``prefer_mark=True`` flips to ``mark``-first for
    option-mark payloads.  Returns None when no positive price is present."""
    if not quote:
        return None
    if prefer_mark:
        last = quote.get("mark") or quote.get("lastPrice") or quote.get("closePrice")
    else:
        last = quote.get("lastPrice") or quote.get("mark") or quote.get("closePrice")
    if last is None:
        return None
    try:
        return float(last) if float(last) > 0 else None
    except (TypeError, ValueError):
        return None


def _normalize_sel_exp(sel: Any) -> list[str]:
    """Normalize the sidebar's ``selected_expiration`` value to a list.

    The Streamlit widget may hold a single string, a list/tuple of strings,
    or be unset; the chain filters want a list of expiration strings.
    Shared by the six call sites that previously re-implemented the
    ``isinstance(sel, str)`` dance inline."""
    if not sel:
        return []
    if isinstance(sel, str):
        return [sel]
    return list(sel)


def infer_trade_direction(price: float, bid: float | None, ask: float | None,
                          prev_price: float | None = None,
                          last_direction: str = "") -> str:
    """Classify a trade as ``"buy"``, ``"sell"`` or ``""`` (unknown).

    Quote-midpoint comparison first, falling back to the Lee-Ready tick
    test (price vs previous price, then the last known direction).  Shared
    by the equity and option streaming services, which previously kept
    byte-identical copies."""
    if bid is not None and ask is not None:
        spread = ask - bid
        if spread > 0:
            mid = (ask + bid) / 2
            if price > mid:
                return "buy"
            elif price < mid:
                return "sell"
            else:
                # Price = mid: use Lee-Ready tick test
                if prev_price is not None:
                    if price > prev_price:
                        return "buy"
                    elif price < prev_price:
                        return "sell"
                    return last_direction
                return ""

    # No valid spread available — use the tick test when prev_price is known.
    if price is not None and price > 0 and prev_price is not None:
        if price > prev_price:
            return "buy"
        elif price < prev_price:
            return "sell"
        else:
            return last_direction

    return ""


def is_market_open(at: datetime | float | None = None) -> bool:
    """Return True if US regular equity/options trading hours are open
    (09:30-16:00 ET, Mon-Fri, excluding major holidays).

    When *at* is given (a datetime or epoch seconds), evaluate that instant
    instead of the current time.  Naive datetimes are interpreted as ET.
    """
    if at is None:
        now = datetime.now(_NY_TZ)
    elif isinstance(at, datetime):
        now = at.replace(tzinfo=_NY_TZ) if at.tzinfo is None else at.astimezone(_NY_TZ)
    else:
        now = datetime.fromtimestamp(float(at), tz=_NY_TZ)
    if now.weekday() >= 5:  # Sat/Sun
        return False
    month_day = (now.month, now.day)
    if month_day in _MARKET_HOLIDAYS:
        return False
    if now.weekday() == 0 and month_day in _OBSERVED_MONDAY_HOLIDAYS:
        return False
    # Check if time is within trading hours (09:30-16:00 ET)
    hour = now.hour
    minute = now.minute
    return not (hour < 9 or (hour == 9 and minute < 30) or hour >= 16)


def to_json(resp: Any) -> Any:
    """Convert a Schwab response object to a dict if possible."""
    if hasattr(resp, "json"):
        return resp.json()
    return resp


def ensure_dir(path: str) -> None:
    """Ensure the parent directory of *path* exists."""
    os.makedirs(os.path.dirname(path), exist_ok=True)


def load_json(path: str, default: Any = None) -> Any:
    """Load JSON from *path*, returning *default* on error."""
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path: str, data: Any, secure: bool = False) -> None:
    """Save *data* as JSON to *path*.  If *secure* is True, use 0o600 perms."""
    ensure_dir(path)
    if secure:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
    else:
        with open(path, "w") as f:
            json.dump(data, f)


def compute_strike_increment(options_data: list[dict]) -> float | None:
    """Compute the minimum strike spacing from a list of option dicts.

    Returns None if fewer than 2 unique strikes.
    """
    strikes = sorted(set(e["strike"] for e in options_data))
    if len(strikes) >= 2:
        return min(strikes[i + 1] - strikes[i] for i in range(len(strikes) - 1))
    return None


_secs_since_930_cache: tuple[tuple[int, int, int, int, int], float] | None = None  # ((Y,m,d,hh,mm), secs)


def secs_since_market_open() -> float:
    """Seconds elapsed since 09:30 ET today, clamped to the 09:30-16:00
    session (0..23400).  Cached per minute — recomputed for thousands of
    options per chain parse, and minute granularity is sufficient."""
    global _secs_since_930_cache
    now = datetime.now(_NY_TZ)
    key = (now.year, now.month, now.day, now.hour, now.minute)
    if _secs_since_930_cache is not None and _secs_since_930_cache[0] == key:
        return _secs_since_930_cache[1]
    if not is_market_open():
        _secs_since_930_cache = (key, 0.0)
        return 0.0
    secs = max(0, min(now.hour * 3600 + now.minute * 60 + now.second - 34200, 23400))
    _secs_since_930_cache = (key, secs)
    return secs


def is_otm_or_atm(e: dict, spot: float) -> bool:
    """True for OTM-or-ATM options relative to ``spot`` (shared moneyness filter)."""
    return (e["type"] == "CALL" and e["strike"] >= spot) or (e["type"] == "PUT" and e["strike"] <= spot)


def is_itm_or_atm(e: dict, spot: float) -> bool:
    """True for ITM-or-ATM options relative to ``spot`` (shared moneyness filter)."""
    return (e["type"] == "CALL" and e["strike"] <= spot) or (e["type"] == "PUT" and e["strike"] >= spot)


def format_expiration(exp: str | None) -> str:
    """Format expiration date into MM-DD (X days) for display.

    Returns empty string for None/invalid input.
    """
    if not exp:
        return ""
    try:
        exp_date = date.fromisoformat(exp)
        dte = (exp_date - date.today()).days
        mmdd = exp[5:10]  # "MM-DD"
        return f"{mmdd} ({dte}d)" if dte >= 0 else f"{mmdd} (0d)"
    except (ValueError, TypeError):
        return exp or ""


def floor_dataframe_timestamps(
    df: pd.DataFrame,
    col: str = "datetime",
    timeframe: str = "1D",
    tf_minutes: int | None = None,
) -> pd.DataFrame:
    """Floor a DataFrame's timestamp column to the chart's timeframe boundary.

    For daily/weekly/monthly (tf_minutes is None), uses US/Eastern day
    boundary so live bars align with TDA's daily cache (midnight ET).

    For intraday (tf_minutes is set), simply floors to the interval.
    """
    if tf_minutes is None:
        tf_ms = 24 * 60 * 60 * 1000
        try:
            ny_tz = ZoneInfo("America/New_York")
            tick_dt = pd.to_datetime(df[col], unit="ms", utc=True).dt.tz_convert(ny_tz)
            day_start_ny = tick_dt.dt.normalize().dt.tz_convert("UTC")
            # Convert to epoch milliseconds explicitly (the int64 view is in
            # the Series' datetime resolution, which may be ns or us).
            df[col] = (day_start_ny - pd.Timestamp("1970-01-01", tz="UTC")) // pd.Timedelta(milliseconds=1)
        except Exception:
            logger.debug("Timezone fallback for floor_dataframe_timestamps", exc_info=True)
            df[col] = (df[col] // tf_ms) * tf_ms
    else:
        tf_ms = tf_minutes * 60 * 1000
        df[col] = (df[col] // tf_ms) * tf_ms
    return df


def bars_to_dataframe(bars: list[dict], current_bar: dict | None,
                      columns: list[str]) -> pd.DataFrame:
    """Build an indexed DataFrame from a list-based bar accumulator.

    ``bars`` holds completed bars and ``current_bar`` (optional) is the live
    incomplete bar.  The frame is indexed by ``datetime`` (int64 epoch ms)."""
    if not bars and current_bar is None:
        return pd.DataFrame()
    rows = [*bars, current_bar] if current_bar is not None else bars
    out = pd.DataFrame(rows, columns=["datetime", *columns])
    out = out.set_index("datetime")
    out.index.name = "datetime"
    return out


def compute_current_bucket(timeframe: str, tf_minutes: int | None = None) -> int:
    """Compute the current timeframe-aligned bucket timestamp (ms UTC).

    For daily/weekly/monthly (tf_minutes is None), uses US/Eastern day
    boundary.  For intraday, floors to the nearest interval.
    """
    now_utc_ms = int(pd.Timestamp.now(tz="UTC").value // 1_000_000)
    if tf_minutes is None:
        try:
            ny_tz = ZoneInfo("America/New_York")
            return int(
                pd.Timestamp.now(tz=ny_tz)
                .normalize()
                .tz_convert("UTC")
                .value // 1_000_000
            )
        except Exception:
            logger.debug("Timezone fallback for compute_current_bucket", exc_info=True)
            tf_ms = 24 * 60 * 60 * 1000
            return (now_utc_ms // tf_ms) * tf_ms
    else:
        tf_ms = tf_minutes * 60 * 1000
        return (now_utc_ms // tf_ms) * tf_ms
