import logging
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Optional
from datetime import datetime, timezone

import pandas as pd
from schwab import auth
from schwab.client import AsyncClient

from scripts._utils import load_json, save_json, to_json

from scripts.config import (
    CLIENT_ID,
    CLIENT_SECRET,
    TOKEN_PATH,
)

CANDLE_CACHE_DIR = Path(__file__).parent.parent / "candles"

logger = logging.getLogger(__name__)

# Token validation threshold - refresh tokens older than this will trigger re-auth
MAX_TOKEN_AGE_SECONDS = 7 * 24 * 3600  # 7 days


def _token_loader() -> dict[str, Any]:
    token = load_json(TOKEN_PATH)
    if token is None:
        return {}
    return token


def _token_writer(token: dict[str, Any], *args: Any, **kwargs: Any) -> None:
    save_json(TOKEN_PATH, token, secure=True)


def _token_is_valid() -> bool:
    """Check if the Schwab token is still valid.
    
    Returns True if token exists and is not expired.
    Returns False if token is missing, expired, or invalid.
    Warns if token will expire within 24 hours.
    """
    try:
        token = load_json(TOKEN_PATH)
        if token is None:
            return False
        
        raw = token.get("token", token)
        if not isinstance(raw, dict):
            return False
            
        # Check for required keys
        if "access_token" not in raw or "refresh_token" not in raw:
            return False
        
        # Check token age
        ct = token.get("creation_timestamp")
        if ct is None:
            return False
            
        now = datetime.now(timezone.utc).timestamp()
        
        # Warn if token will expire within 24 hours
        time_until_expiry = ct + MAX_TOKEN_AGE_SECONDS - now
        if time_until_expiry < 24 * 3600 and time_until_expiry > 0:
            logger.warning(f"Token expiring in {time_until_expiry/3600:.1f} hours - please re-authenticate soon")
        
        if now > ct + MAX_TOKEN_AGE_SECONDS:
            logger.warning(f"Token expired (created {ct}, now {now})")
            return False
            
        return True
    except Exception as e:
        logger.warning(f"Token validation error: {e}")
        return False


def create_client() -> AsyncClient:
    """Create or recreate a Schwab client.
    
    If the existing token is expired or invalid, a new client will be created
    which will trigger re-authentication when the first API call is made.
    """
    client_id = CLIENT_ID
    client_secret = CLIENT_SECRET

    client: AsyncClient = auth.client_from_access_functions(
        client_id,
        client_secret,
        _token_loader,
        _token_writer,
        asyncio=True,
        enforce_enums=False,
    )
    
    # Validate token on client creation
    if not _token_is_valid():
        logger.warning("Token invalid - will trigger re-auth on next API call")
    
    return client


async def fetch_option_chain(
    client: AsyncClient,
    symbol: str,
    strike_count: int = 50,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    contract_type: Optional[str] = None,
    include_quotes: bool = True,
) -> dict[str, Any]:
    from datetime import date, timedelta
    today = date.today()
    if from_date is None:
        from_date = today.isoformat()
    if to_date is None:
        to_date = (today + timedelta(days=90)).isoformat()

    try:
        ct = None
        if contract_type:
            ct = client.Options.ContractType[contract_type.upper()]

        resp = await client.get_option_chain(
            symbol,
            contract_type=ct,
            strike_count=strike_count,
            include_underlying_quote=include_quotes,
            from_date=date.fromisoformat(from_date),
            to_date=date.fromisoformat(to_date),
        )
        return to_json(resp)
    except Exception as e:
        logger.warning("fetch_option_chain failed for %s: %s", symbol, e)
        raise


async def fetch_quotes(
    client: AsyncClient, symbols: list[str]
) -> dict[str, Any]:
    try:
        result = await client.get_quotes(symbols)
        if isinstance(result, dict):
            pass
        else:
            result = to_json(result) or {}
        if not isinstance(result, dict):
            return {}
        return result
    except Exception as e:
        logger.warning("fetch_quotes failed for %s: %s", symbols, e)
        raise


async def _extract_from_quote(
    client: AsyncClient, symbol: str, field: str
) -> float:
    try:
        resp = await client.get_quotes([symbol])
        resp = to_json(resp)
        if not isinstance(resp, dict):
            return 0.0
        qd = resp.get(symbol, {}) or {}
        fund = qd.get("fundamental", {}) or {}
        val = fund.get(field, 0)
        if val is None:
            return 0.0
        return float(val)
    except Exception:
        return 0.0


# ---------------------------------------------------------------------- #
# Risk-free rate / dividend-yield cache.  These macros are effectively
# static intraday, yet every chain fetch used to re-fetch them via REST
# (up to 3 quote calls for the rate + 1 for the yield).  Cache for an
# hour so wall refreshes and signal scans stop burning REST quota.
# ---------------------------------------------------------------------- #
_RATE_YIELD_TTL = 3600.0  # seconds
_rate_cache: dict[str, tuple[float, float]] = {}  # key -> (expires_at, value)
_rate_yield_cache: dict[str, tuple[float, float]] = {}


async def get_yield(client: AsyncClient, symbol: str) -> float:
    """Get dividend yield for a symbol from Schwab API (cached ~1 h)."""
    now = time.time()
    cached = _rate_yield_cache.get(symbol)
    if cached is not None and cached[0] > now:
        return cached[1]
    val = await _extract_from_quote(client, symbol, "dividendYield")
    _rate_yield_cache[symbol] = (now + _RATE_YIELD_TTL, val)
    return val


async def get_interest_rate(client: AsyncClient) -> float:
    """Get risk-free interest rate proxy from Schwab (cached ~1 h).

    Tries SGOV, then BIL, then SHV; the first fund with a usable yield
    wins.  Falls back to 5%."""
    now = time.time()
    cached = _rate_cache.get("r")
    if cached is not None and cached[0] > now:
        return cached[1]
    val = 0.05
    for sym in ("SGOV", "BIL", "SHV"):
        try:
            resp = await client.get_quotes([sym])
            resp = to_json(resp)
            if not isinstance(resp, dict):
                continue
            qd = resp.get(sym, {}) or {}
            fund = qd.get("fundamental", {}) or {}
            y = fund.get("yield") or fund.get("netYield") or fund.get("dividendYield") or 0
            if y:
                val = float(y)
                break
        except Exception:
            continue
    _rate_cache["r"] = (now + _RATE_YIELD_TTL, val)
    return val


async def get_next_earnings_date(client: AsyncClient, symbol: str) -> Optional[str]:
    from datetime import datetime, timezone
    # 1. Try Schwab quote fundamental data
    try:
        resp = await client.get_quotes([symbol])
        resp = to_json(resp)
        if isinstance(resp, dict):
            qd = resp.get(symbol, {}) or {}
            fund = qd.get("fundamental", {}) or {}
            ts = fund.get("nextEarningsDate")
            if ts and int(ts) > 0:
                return datetime.fromtimestamp(int(ts) / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
    except Exception:
        pass

    # 2. Fallback: Yahoo Finance via yfinance
    # Skip ETFs / indexes that never have earnings.
    _NO_EARNINGS = {"SPY", "SPX", "SPXW", "QQQ", "IWM", "RUT", "RUTW", "NDX", "NDXP", "DIA", "TLT", "HYG"}
    if symbol.upper().lstrip("$") not in _NO_EARNINGS:
        try:
            import yfinance as yf
            import io, contextlib
            ticker = yf.Ticker(symbol)

            # 2a. Try ticker.calendar for earnings dates
            try:
                with contextlib.redirect_stderr(io.StringIO()):
                    cal = ticker.calendar
                if isinstance(cal, dict):
                    ed_list = cal.get("Earnings Date")
                    if ed_list is not None and len(ed_list) > 0:
                        dt = ed_list[0]
                        if isinstance(dt, datetime):
                            return dt.strftime("%Y-%m-%d")
                        return str(dt)
            except Exception:
                pass

            # 2b. Fallback: ticker.info has earningsTimestampStart
            try:
                with contextlib.redirect_stderr(io.StringIO()):
                    info = ticker.info
                if isinstance(info, dict):
                    ts = info.get("earningsTimestampStart") or info.get("earningsTimestamp")
                    if ts and int(ts) > 0:
                        return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%d")
            except Exception:
                pass
        except Exception:
            pass

    return None


def historical_volatility(prices: list[float], length: int = 20) -> float:
    """Compute annualized historical volatility from a list of close prices.
       HV = stdev(log(close_i / close_{i-1}), length) * sqrt(252)
       using rolling sample standard deviation (ddof=1).
    """
    import math
    # Only the final `length` log-return window is ever returned, so build just
    # that one instead of every rolling window over the full history.
    if len(prices) < length + 1:
        return 0.0
    tail = prices[-(length + 1):]
    log_returns = [math.log(tail[i] / tail[i - 1]) for i in range(1, len(tail))]
    if len(log_returns) < length:
        return 0.0
    mean = sum(log_returns) / length
    var = sum((x - mean) ** 2 for x in log_returns) / length  # population stdev
    return math.sqrt(var) * math.sqrt(252 * length / (length - 1))


# Consolidated TIMEFRAMES - shared between client.py and app_candlesticks.py
TIMEFRAMES = {
    "1m":  {"label": "1m",  "minutes": 1,    "freq": "EVERY_MINUTE",       "ftype": "MINUTE", "ptype": "DAY",  "period": 3},
    "2m":  {"label": "2m",  "minutes": 2,    "freq": "EVERY_MINUTE",       "ftype": "MINUTE", "ptype": "DAY",  "period": 3},
    "5m":  {"label": "5m",  "minutes": 5,    "freq": "EVERY_FIVE_MINUTES",  "ftype": "MINUTE", "ptype": "DAY",  "period": 10},
    "15m": {"label": "15m", "minutes": 15,   "freq": "EVERY_FIFTEEN_MINUTES","ftype": "MINUTE", "ptype": "DAY",  "period": 10},
    "30m": {"label": "30m", "minutes": 30,   "freq": "EVERY_THIRTY_MINUTES","ftype": "MINUTE", "ptype": "DAY",  "period": 10},
    "1h":  {"label": "1h",  "minutes": 60,   "freq": "EVERY_FIFTEEN_MINUTES","ftype": "MINUTE", "ptype": "DAY",  "period": 10},
    "4h":  {"label": "4h",  "minutes": 240,  "freq": "EVERY_THIRTY_MINUTES","ftype": "MINUTE", "ptype": "DAY",  "period": 10},
    "1d":  {"label": "1d",  "minutes": None, "freq": None,                  "ftype": "DAILY",  "ptype": "YEAR", "period": 1},
    "1w":  {"label": "1w",  "minutes": None, "freq": None,                  "ftype": "WEEKLY", "ptype": "YEAR", "period": 5},
    "1M": {"label": "1M", "minutes": None, "freq": None,                "ftype": "MONTHLY","ptype": "YEAR", "period": 10},
}


def _api_freq(client: AsyncClient, tf: str):
    """Return (period_type, period, frequency_type, frequency) for a given timeframe key."""
    cfg = TIMEFRAMES[tf]
    pt_map = {"DAY": client.PriceHistory.PeriodType.DAY,
              "YEAR": client.PriceHistory.PeriodType.YEAR,
              "MONTH": client.PriceHistory.PeriodType.MONTH}
    per_map_day = {1: client.PriceHistory.Period.ONE_DAY,
                   2: client.PriceHistory.Period.TWO_DAYS,
                   3: client.PriceHistory.Period.THREE_DAYS,
                   4: client.PriceHistory.Period.FOUR_DAYS,
                   5: client.PriceHistory.Period.FIVE_DAYS,
                   10: client.PriceHistory.Period.TEN_DAYS}
    per_map_year = {1: client.PriceHistory.Period.ONE_YEAR,
                    5: client.PriceHistory.Period.FIVE_YEARS,
                    10: client.PriceHistory.Period.TEN_YEARS,
                    15: client.PriceHistory.Period.FIFTEEN_YEARS,
                    20: client.PriceHistory.Period.TWENTY_YEARS}
    ft_map = {"MINUTE": client.PriceHistory.FrequencyType.MINUTE,
              "DAILY": client.PriceHistory.FrequencyType.DAILY,
              "WEEKLY": client.PriceHistory.FrequencyType.WEEKLY,
              "MONTHLY": client.PriceHistory.FrequencyType.MONTHLY}
    f_map = {"EVERY_MINUTE": client.PriceHistory.Frequency.EVERY_MINUTE,
             "EVERY_FIVE_MINUTES": client.PriceHistory.Frequency.EVERY_FIVE_MINUTES,
             "EVERY_TEN_MINUTES": client.PriceHistory.Frequency.EVERY_TEN_MINUTES,
             "EVERY_FIFTEEN_MINUTES": client.PriceHistory.Frequency.EVERY_FIFTEEN_MINUTES,
             "EVERY_THIRTY_MINUTES": client.PriceHistory.Frequency.EVERY_THIRTY_MINUTES,
             None: None}
    pt = pt_map.get(cfg["ptype"])
    per = (per_map_day if cfg["ptype"] == "DAY" else per_map_year).get(cfg["period"])
    return pt, per, ft_map.get(cfg["ftype"]), f_map.get(cfg["freq"])


def _candles_to_rows(candles: list[dict], symbol: str) -> list[dict]:
    """Normalize Schwab candle payloads into the app's OHLCV row dicts."""
    return [
        {
            "open": float(c.get("open", 0)),
            "high": float(c.get("high", 0)),
            "low": float(c.get("low", 0)),
            "close": float(c.get("close", 0)),
            "volume": int(c.get("volume", 0)),
            "datetime": int(c.get("datetime", 0)),
            "symbol": symbol,
        }
        for c in candles
    ]


async def fetch_price_history_intraday(
    client: AsyncClient, symbol: str, timeframe: str = "1m",
) -> list[dict]:
    """Fetch OHLCV candles via REST API for the given timeframe.
    For intraday (MINUTE) frequencies uses explicit datetimes so that
    today's partial trading day is always included."""
    from datetime import datetime, timedelta, timezone
    try:
        pt, per, ft, f = _api_freq(client, timeframe)
        now = datetime.now(timezone.utc)

        if ft == client.PriceHistory.FrequencyType.MINUTE:
            days_back = (TIMEFRAMES.get(timeframe) or {}).get("period", 3)
            resp = await client.get_price_history(
                symbol,
                frequency_type=ft,
                frequency=f,
                start_datetime=now - timedelta(days=days_back),
                end_datetime=now,
                need_extended_hours_data=True,
            )
        else:
            resp = await client.get_price_history(
                symbol,
                period_type=pt, period=per,
                frequency_type=ft, frequency=f,
                need_extended_hours_data=True,
            )

        resp = to_json(resp)
        candles = resp.get("candles", []) if isinstance(resp, dict) else []
        return _candles_to_rows(candles, symbol)
    except Exception:
        return []


def _cache_path(symbol: str, timeframe: str) -> Path:
    return CANDLE_CACHE_DIR / f"{symbol.upper()}_{timeframe}.parquet"


def load_candle_cache(symbol: str, timeframe: str) -> pd.DataFrame:
    """Load cached candles from Parquet, return empty DataFrame if missing."""
    p = _cache_path(symbol, timeframe)
    if p.exists():
        try:
            return pd.read_parquet(p)
        except Exception:
            pass
    return pd.DataFrame()


def load_last_cached_timestamp(symbol: str, timeframe: str) -> pd.DataFrame:
    """Timestamp-only freshness probe: reads just the ``datetime`` column of
    the Parquet cache (columnar read) instead of the full frame.  The candle
    fragment calls this every tick to decide whether the cache is stale.

    Probes are memoized on the cache file's ``mtime``: between writes the
    probe costs one ``stat()`` instead of a Parquet decode + disk read."""
    p = _cache_path(symbol, timeframe)
    if not p.exists():
        return pd.DataFrame()
    try:
        mtime = p.stat().st_mtime_ns
    except OSError:
        return pd.DataFrame()
    key = (str(p), symbol, timeframe)
    cached = _last_ts_probe_cache.get(key)
    if cached is not None and cached[0] == mtime:
        return cached[1]
    try:
        df = pd.read_parquet(p, columns=["datetime"])
    except Exception:
        df = pd.DataFrame()
    _last_ts_probe_cache[key] = (mtime, df)
    return df


# (path, symbol, timeframe) -> (mtime_ns, probe frame) for the freshness probe
_last_ts_probe_cache: dict[tuple, tuple[int, pd.DataFrame]] = {}


def save_candle_cache(df: pd.DataFrame, symbol: str, timeframe: str):
    """Save candles DataFrame to Parquet (append merge on datetime)."""
    CANDLE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    p = _cache_path(symbol, timeframe)
    existing = load_candle_cache(symbol, timeframe)
    if not existing.empty:
        df = pd.concat([existing, df], ignore_index=True)
        df = df.drop_duplicates(subset=["datetime"], keep="last")
        df = df.sort_values("datetime").reset_index(drop=True)
    # Write to a unique temp file then atomically swap it in: candles are now
    # rewritten every minute (background refresher), and readers (chart,
    # Kronos) must never observe a half-written parquet.
    fd, tmp_name = tempfile.mkstemp(dir=CANDLE_CACHE_DIR, suffix=".parquet.tmp")
    os.close(fd)
    # mkstemp creates 0600 files; keep the cache's previous permissions (the
    # app may run with a group-writable candles/ directory).
    try:
        os.chmod(tmp_name, p.stat().st_mode & 0o777)
    except OSError:
        os.chmod(tmp_name, 0o644)
    try:
        df.to_parquet(tmp_name, index=False)
        os.replace(tmp_name, p)
    except Exception:
        try:
            os.remove(tmp_name)
        except OSError:
            pass
        raise


async def compute_iv_rank(client: AsyncClient, symbol: str) -> float | None:
    """Compute the trailing-252-day IV rank from daily close data.

    Uses the cached daily candles, falling back to a REST fetch of the last
    year of daily history when the cache is empty or too short.  Returns
    ``None`` when not enough data is available."""
    df = load_candle_cache(symbol, "1d")
    if df.empty or len(df) < 2:
        try:
            raw_ph = await fetch_price_history_daily(client, symbol, years=1)
            if raw_ph:
                df = pd.DataFrame(raw_ph)
                save_candle_cache(df, symbol, "1d")
        except Exception:
            return None
    if df.empty or len(df) < 2:
        return None
    # Only the trailing ~252 returns are used — sort the tail, not the
    # whole multi-year history.
    df = df.sort_values("datetime").tail(254)
    closes = df["close"].tolist()
    returns = [(closes[i] / closes[i - 1] - 1) for i in range(1, len(closes))]
    if len(returns) < 2:
        return None
    recent_252 = returns[-252:]
    current = returns[-1]
    lo = min(recent_252)
    hi = max(recent_252)
    if hi == lo:
        return 50.0
    return round((current - lo) / (hi - lo) * 100, 2)


async def fetch_price_history_daily(
    client: AsyncClient, symbol: str, years: int = 1,
) -> list[dict]:
    """Fetch daily OHLCV candles via REST API.

    TDA's daily frequency API only returns BARS THAT HAVE CLOSED — during a
    live trading session, today's daily bar is NOT yet in the response (the
    API returns bars through the previous day's close). To make today's
    partial session visible on the daily chart, this function also pulls
    today's intraday 1-minute bars and aggregates them into a synthetic
    "today" daily bar (open=first 1m open, high=max high, low=min low,
    close=last 1m close, volume=sum), then merges it into the daily series
    so the chart's rightmost bar reflects current session data.
    """
    try:
        pt_map = {
            1: client.PriceHistory.Period.ONE_YEAR,
            5: client.PriceHistory.Period.FIVE_YEARS,
            10: client.PriceHistory.Period.TEN_YEARS,
            15: client.PriceHistory.Period.FIFTEEN_YEARS,
            20: client.PriceHistory.Period.TWENTY_YEARS,
        }
        period = pt_map.get(years, client.PriceHistory.Period.ONE_YEAR)
        resp = await client.get_price_history(
            symbol,
            period_type=client.PriceHistory.PeriodType.YEAR,
            period=period,
            frequency_type=client.PriceHistory.FrequencyType.DAILY,
            frequency=1,
            need_extended_hours_data=True,
        )
        resp = to_json(resp)
        candles = resp.get("candles", []) if isinstance(resp, dict) else []
        result = _candles_to_rows(candles, symbol)

        # Synthesize today's daily bar from intraday 1-minute data so the
        # chart's daily timeframe shows the current in-progress session
        # rather than stopping at yesterday's closed bar. The 1m API uses
        # `start_datetime=now - N days` so it inherently includes today.
        try:
            intraday = await fetch_price_history_intraday(client, symbol, "1m")
            if intraday:
                from datetime import datetime, timezone
                from zoneinfo import ZoneInfo
                _ny = ZoneInfo("America/New_York")
                today_ny = datetime.now(_ny).date()
                # Filter 1m bars to today's NY-local date. Extended hours bars
                # (pre-market and after-hours) are included in the API response.
                todays_1m = []
                for bar in intraday:
                    bdt = datetime.fromtimestamp(bar["datetime"] / 1000, tz=timezone.utc).astimezone(_ny)
                    if bdt.date() == today_ny:
                        todays_1m.append(bar)
                if todays_1m:
                    # Aggregate 1m bars → daily bar anchored at NY midnight (UTC ms).
                    day_open = todays_1m[0]["open"]
                    day_high = max(b["high"] for b in todays_1m)
                    day_low = min(b["low"] for b in todays_1m)
                    day_close = todays_1m[-1]["close"]
                    day_volume = sum(int(b.get("volume", 0) or 0) for b in todays_1m)
                    # NY midnight as UTC ms — matches the convention the daily
                    # API uses for storing daily bars (midnight US/Eastern).
                    from datetime import datetime as _dt
                    ny_now = _dt.now(tz=_ny)
                    ny_midnight = ny_now.replace(hour=0, minute=0, second=0, microsecond=0)
                    day_bucket_ms = int(ny_midnight.astimezone(timezone.utc).timestamp() * 1000)
                    # Drop any existing API-result bar at the same timestamp
                    # (TDA shouldn't include today, but just in case) and add
                    # our synthesized partial-day bar.
                    result = [b for b in result if b["datetime"] != day_bucket_ms]
                    result.append({
                        "open": float(day_open),
                        "high": float(day_high),
                        "low": float(day_low),
                        "close": float(day_close),
                        "volume": int(day_volume),
                        "datetime": int(day_bucket_ms),
                        "symbol": symbol,
                    })
                    result.sort(key=lambda b: b["datetime"])
        except Exception:
            # Intraday enrichment is best-effort — if it fails we still
            # return the closed daily bars from the API above.
            pass

        return result
    except Exception:
        return []


def _is_intraday(timeframe: str) -> bool:
    """True if the timeframe key represents an intraday period (< 1 day)."""
    return (TIMEFRAMES.get(timeframe) or {}).get("minutes") is not None


def _merge_and_save(cached: pd.DataFrame, rows: list[dict], symbol: str,
                    timeframe: str) -> pd.DataFrame:
    """Merge fresh API rows into the cached frame, persist, and return it."""
    api_df = pd.DataFrame(rows)
    result = pd.concat([cached, api_df], ignore_index=True) if not cached.empty else api_df
    result = result.drop_duplicates(subset=["datetime"], keep="last")
    result = result.sort_values("datetime").reset_index(drop=True)

    # The background refresher polls on a timer, so outside market hours the
    # API often returns nothing new.  Skip the Parquet rewrite when the merged
    # frame is identical to what is already on disk, avoiding constant churn.
    if not cached.empty and result.equals(cached):
        return result

    save_candle_cache(result, symbol, timeframe)
    return result


async def fetch_candles_smart(
    client: AsyncClient, symbol: str, timeframe: str = "1m",
) -> pd.DataFrame:
    """Load from Parquet cache, fetch from API, merge, save back.
    Falls back to daily data when intraday API returns nothing."""
    cached = load_candle_cache(symbol, timeframe)
    raw = await fetch_price_history_intraday(client, symbol, timeframe)

    if raw:
        return _merge_and_save(cached, raw, symbol, timeframe)

    # API returned nothing for intraday timeframe — try daily fallback
    if _is_intraday(timeframe):
        logger.info("fetch_candles_smart: intraday API empty for %s %s, trying daily fallback", symbol, timeframe)
        daily_raw = await fetch_price_history_daily(client, symbol, years=1)
        if daily_raw:
            return _merge_and_save(cached, daily_raw, symbol, timeframe)

    # Nothing worked — warn and return cache (stale or empty)
    logger.warning("fetch_candles_smart: API returned no data for %s %s, using cached", symbol, timeframe)
    return cached


async def get_20d_rv(client: AsyncClient, symbol: str, length: int = 20) -> float:
    """Realized volatility using historical_volatility on daily close prices."""
    try:
        resp = await client.get_price_history(
            symbol,
            period_type=client.PriceHistory.PeriodType.YEAR,
            period=client.PriceHistory.Period.ONE_YEAR,
            frequency_type=client.PriceHistory.FrequencyType.DAILY,
            frequency=client.PriceHistory.Frequency.DAILY,
            need_extended_hours_data=True,
        )
        resp = to_json(resp)
        candles = resp.get("candles", []) if isinstance(resp, dict) else []
        if len(candles) < length + 1:
            return 0.0
        closes = [c["close"] for c in candles]
        return historical_volatility(closes, length)
    except Exception:
        return 0.0
