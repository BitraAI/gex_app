import numpy as np
import pandas as pd
import plotly.graph_objects as go
from typing import Any, Optional
import pandas_ta_classic as ta


TEMPLATE = {
    "plot_bgcolor": "#ffffff",
    "paper_bgcolor": "#ffffff",
    "font_color": "#1e293b",
    "grid_color": "#e9eef3",
}

# Shared red/green scale for the GEX heatmap and the heatmaps that mirror its
# coloring (Open Interest and Volume).
GEX_COLORSCALE = "RdYlGn_r"


def _add_spot_line(fig: go.Figure, spot: float) -> None:
    """Add the dashed orange spot marker shared by every strike chart."""
    fig.add_vline(
        x=spot,
        line_dash="dash",
        line_color="#ffa15a",
        annotation_text=f"Spot: ${spot:.2f}",
        annotation_position="top",
        annotation_font_color="#ffa15a",
    )


def create_gex_histogram(
    strikes: list[dict[str, Any]],
    spot: float,
    call_wall: Optional[float] = None,
    put_wall: Optional[float] = None,
    gamma_flip: Optional[float] = None,
) -> go.Figure:
    tmpl = TEMPLATE
    fig = go.Figure()

    strikes_sorted = sorted(strikes, key=lambda s: s["strike"])

    strikes_x = [s["strike"] for s in strikes_sorted]
    net_gex = [s["net_gex"] for s in strikes_sorted]

    net_colors = ["#00cc96" if v >= 0 else "#ef553b" for v in net_gex]

    hover_template = (
        "<b>Strike: %{x}</b><br>"
        "Call GEX: %{customdata[0]:$,.0f}<br>"
        "Put GEX: %{customdata[1]:$,.0f}<br>"
        "Net GEX: %{customdata[2]:$,.0f}<br>"
        "<extra></extra>"
    )

    customdata = [[s["call_gex"], s["put_gex"], s["net_gex"]] for s in strikes_sorted]
    customdata_arr = np.array(customdata)

    fig.add_trace(go.Bar(
        x=strikes_x,
        y=net_gex,
        name="Net GEX",
        marker_color=net_colors,
        hovertemplate=hover_template,
        customdata=customdata_arr,
        showlegend=True,
    ))

    _add_spot_line(fig, spot)

    if call_wall:
        fig.add_vline(
            x=call_wall,
            line_dash="dot",
            line_color="#ef553b",
            annotation_text=f"Call Wall: ${call_wall:.2f}",
            annotation_position="top",
            annotation_font_color="#ef553b",
        )

    if put_wall:
        fig.add_vline(
            x=put_wall,
            line_dash="dot",
            line_color="#00cc96",
            annotation_text=f"Put Wall: ${put_wall:.2f}",
            annotation_position="bottom",
            annotation_font_color="#00cc96",
        )

    if gamma_flip:
        fig.add_vline(
            x=gamma_flip,
            line_dash="longdash",
            line_color="#ab63fa",
            annotation_text=f"Gamma Flip: ${gamma_flip:.2f}",
            annotation_position="bottom",
            annotation_font_color="#ab63fa",
        )

    fig.update_layout(
        title="Gamma Exposure by Strike",
        xaxis_title="Strike",
        yaxis_title="Net Gamma Exposure ($)",
        barmode="relative",
        hovermode="x unified",
        plot_bgcolor=tmpl["plot_bgcolor"],
        paper_bgcolor=tmpl["paper_bgcolor"],
        font_color=tmpl["font_color"],
        xaxis=dict(
            gridcolor=tmpl["grid_color"],
            showgrid=True,
            zeroline=False,
            tickmode="array",
            tickvals=strikes_x,
            ticktext=[f"{s:g}" for s in strikes_x],
        ),
        yaxis=dict(
            gridcolor=tmpl["grid_color"],
            showgrid=True,
            zeroline=True,
            zerolinecolor=tmpl["grid_color"],
        ),
        legend=dict(
            orientation="h",
            yanchor="bottom",
            y=1.02,
            xanchor="right",
            x=1,
        ),
        margin=dict(l=40, r=40, t=60, b=40),
    )

    return fig


def _premium_lwc_series(df: Any) -> list[dict[str, Any]]:
    """Convert a 5m option-candle frame into Call/Put premium points.

    Premium per bar is ``close * volume * 100`` (100-share option
    multiplier), expressed in $ thousands.  Only regular-session bars
    (09:30-16:00 ET) from the most recent session in *df* are kept, and the
    ET wall-clock timestamp is encoded as UTC epoch seconds so Lightweight
    Charts displays Eastern time (same convention as the Candlestick chart).
    """
    if df is None or getattr(df, "empty", True):
        return []
    if not {"datetime", "close", "volume"}.issubset(df.columns):
        return []

    ts_col = df["datetime"]
    if pd.api.types.is_numeric_dtype(ts_col):
        ts_ms = pd.to_numeric(ts_col, errors="coerce").astype("float64").to_numpy()
    else:
        # Rare non-numeric path (datetime/Timestamp objects): mirror the
        # original conversion semantics without paying it on cached frames.
        ts_vals = []
        for v in ts_col.tolist():
            try:
                if hasattr(v, "timestamp"):
                    ts_vals.append(float(v.timestamp()) * 1000.0)
                else:
                    ts_vals.append(float(v))
            except (TypeError, ValueError, OSError):
                ts_vals.append(np.nan)
        ts_ms = np.asarray(ts_vals, dtype="float64")

    close = pd.to_numeric(df["close"], errors="coerce").astype("float64").to_numpy()
    volume = pd.to_numeric(df["volume"], errors="coerce").astype("float64").to_numpy()

    valid = np.isfinite(ts_ms) & np.isfinite(close) & np.isfinite(volume)
    if not valid.any():
        return []
    ts_ms, close, volume = ts_ms[valid], close[valid], volume[valid]

    # Regular-session filter, matching scripts._utils.is_market_open():
    # 09:30-16:00 ET, Mon-Fri, excluding the holiday tables.
    from scripts._utils import _MARKET_HOLIDAYS, _OBSERVED_MONDAY_HOLIDAYS

    ts_et = (
        pd.to_datetime(ts_ms, unit="ms", utc=True)
        .tz_convert("America/New_York")
        .tz_localize(None)
    )
    weekday = np.asarray(ts_et.weekday)
    month = np.asarray(ts_et.month)
    day = np.asarray(ts_et.day)
    hour = np.asarray(ts_et.hour)
    minute = np.asarray(ts_et.minute)
    is_holiday = np.fromiter(
        ((int(m), int(d)) in _MARKET_HOLIDAYS for m, d in zip(month, day)),
        dtype=bool,
        count=len(month),
    )
    is_observed = (weekday == 0) & np.fromiter(
        ((int(m), int(d)) in _OBSERVED_MONDAY_HOLIDAYS
         for m, d in zip(month, day)),
        dtype=bool,
        count=len(month),
    )
    time_ok = ((hour > 9) | ((hour == 9) & (minute >= 30))) & (hour < 16)
    open_mask = (weekday < 5) & ~is_holiday & ~is_observed & time_ok
    if not open_mask.any():
        return []

    et_open = ts_et[open_mask]
    dates = et_open.to_numpy().astype("datetime64[D]")
    session = dates == dates.max()
    # ET wall-clock time encoded as UTC epoch seconds for Lightweight Charts.
    session_times = (
        et_open.to_numpy()[session]
        .astype("datetime64[s]")
        .astype(np.int64)
        .tolist()
    )
    premium_k = close[open_mask][session] * volume[open_mask][session] * 100.0 / 1e3
    by_time = dict(zip(session_times, premium_k.tolist()))
    return [{"time": ts, "value": by_time[ts]} for ts in sorted(by_time)]


def build_call_put_premium_lwc_config(
    call_df: Any,
    put_df: Any,
    height: int = 420,
) -> list[dict[str, Any]]:
    """Build the Lightweight Charts v5 config for Call vs Put Premium.

    Both series use the ATM option's 5m bars with premium per bar equal to
    ``close * volume * 100`` ($ thousands): Call Premium (green) and Put
    Premium (red).  Only regular-session points from the latest session are
    plotted.
    """
    call_data = _premium_lwc_series(call_df)
    put_data = _premium_lwc_series(put_df)

    chart = {
        "layout": {
            "background": {"type": "solid", "color": TEMPLATE["plot_bgcolor"]},
            "textColor": TEMPLATE["font_color"],
            "fontSize": 12,
        },
        "grid": {
            "vertLines": {"color": TEMPLATE["grid_color"]},
            "horzLines": {"color": TEMPLATE["grid_color"]},
        },
        "crosshair": {"mode": 0},
        "timeScale": {
            "timeVisible": True,
            "secondsVisible": False,
            "borderColor": "#cbd5e1",
            "rightOffset": 4,
        },
        "rightPriceScale": {
            "borderColor": "#cbd5e1",
            "scaleMargins": {"top": 0.1, "bottom": 0.1},
        },
    }
    price_format = {"type": "price", "precision": 2, "minMove": 0.01}
    series = [
        {
            "type": "Line",
            "data": call_data,
            "options": {
                "color": "#00cc96",
                "lineWidth": 2,
                "title": "Call Premium ($K)",
                "priceFormat": price_format,
                "priceLineVisible": True,
                "lastValueVisible": True,
                "crosshairMarkerVisible": True,
            },
        },
        {
            "type": "Line",
            "data": put_data,
            "options": {
                "color": "#ef553b",
                "lineWidth": 2,
                "title": "Put Premium ($K)",
                "priceFormat": price_format,
                "priceLineVisible": True,
                "lastValueVisible": True,
                "crosshairMarkerVisible": True,
            },
        },
    ]
    return [{
        "chart": chart,
        "series": series,
        "height": height,
    }]


def create_gex_by_expiration(
    by_exp: list[dict[str, Any]],
    max_exps: Optional[int] = None,
) -> go.Figure:
    from datetime import datetime

    tmpl = TEMPLATE
    fig = go.Figure()

    weekdays = [e for e in by_exp if datetime.strptime(e["expiration"], "%Y-%m-%d").weekday() < 5]
    if max_exps is not None:
        weekdays = weekdays[:max_exps]

    exps = [datetime.strptime(e["expiration"], "%Y-%m-%d").strftime("%m/%d") for e in weekdays]
    call_gex = [e["call_gex"] for e in weekdays]
    put_gex = [-e["put_gex"] for e in weekdays]
    net_gex = [e["net_gex"] for e in weekdays]

    fig.add_trace(go.Bar(
        x=exps,
        y=call_gex,
        name="Call GEX",
        marker_color="#00cc96",
    ))

    fig.add_trace(go.Bar(
        x=exps,
        y=put_gex,
        name="Put GEX",
        marker_color="#ef553b",
    ))

    fig.add_trace(go.Scatter(
        x=exps,
        y=net_gex,
        name="Net GEX",
        mode="lines+markers",
        line=dict(color="#ffa15a", width=2),
        marker=dict(size=6),
    ))

    fig.update_layout(
        title="Gamma Exposure by Expiration",
        xaxis_title="Expiration",
        yaxis_title="Gamma Exposure ($)",
        barmode="relative",
        hovermode="x unified",
        plot_bgcolor=tmpl["plot_bgcolor"],
        paper_bgcolor=tmpl["paper_bgcolor"],
        font_color=tmpl["font_color"],
        xaxis=dict(gridcolor=tmpl["grid_color"], type="category"),
        yaxis=dict(gridcolor=tmpl["grid_color"], zeroline=True, zerolinecolor=tmpl["grid_color"]),
        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1),
        margin=dict(l=40, r=40, t=60, b=40),
        clickmode="event+select",
    )

    return fig


def create_oi_by_strike(
    strikes: list[dict[str, Any]],
    spot: float,
    mode: str = "oi",
) -> go.Figure:
    tmpl = TEMPLATE
    fig = go.Figure()

    strikes_sorted = sorted(strikes, key=lambda s: s["strike"])
    x = [s["strike"] for s in strikes_sorted]

    if mode == "oi_vol":
        oi_vals = [s["call_oi"] + s["put_oi"] for s in strikes_sorted]
        vol_vals = [s["call_volume"] + s["put_volume"] for s in strikes_sorted]
        
        fig.add_trace(go.Bar(
            x=x, y=oi_vals, name="OI", marker_color="#00cc96",
            hovertemplate="Strike: %{x}<br>OI: %{y:,.0f}<extra></extra>",
        ))
        fig.add_trace(go.Bar(
            x=x, y=vol_vals, name="Volume", marker_color="#ab63fa",
            hovertemplate="Strike: %{x}<br>Volume: %{y:,.0f}<extra></extra>",
        ))
        title = "Total OI and Volume by Strike"
        ytitle = "Count"
    
    elif mode == "oi":
        call_vals = [s["call_oi"] for s in strikes_sorted]
        put_vals = [s["put_oi"] for s in strikes_sorted]
        
        fig.add_trace(go.Bar(
            x=x, y=call_vals, name="Call OI", marker_color="#00cc96",
            hovertemplate="Strike: %{x}<br>Call OI: %{y:,.0f}<extra></extra>",
        ))
        fig.add_trace(go.Bar(
            x=x, y=put_vals, name="Put OI", marker_color="#ef553b",
            hovertemplate="Strike: %{x}<br>Put OI: %{y:,.0f}<extra></extra>",
        ))
        title = "Call vs Put Open Interest by Strike"
        ytitle = "Open Interest"
        
        atm_strike = min(strikes_sorted, key=lambda s: abs(s["strike"] - spot))["strike"] if strikes_sorted else None
        if atm_strike:
            above_atm = [s for s in strikes_sorted if s["strike"] >= atm_strike and s["strike"] <= atm_strike + 20]
            top_call_oi_otm = max((s for s in above_atm if s["strike"] > spot), key=lambda s: s["call_oi"], default=None)
            if top_call_oi_otm:
                fig.add_vline(
                    x=top_call_oi_otm["strike"],
                    line_dash="dash",
                    line_color="#ef553b",
                    annotation_text=f"Resistance: ${top_call_oi_otm['strike']:.2f}",
                    annotation_position="bottom",
                    annotation_font_color="#ef553b",
                )
        
        atm_strike = min(strikes_sorted, key=lambda s: abs(s["strike"] - spot))["strike"] if strikes_sorted else None
        if atm_strike:
            below_atm = [s for s in strikes_sorted if s["strike"] <= atm_strike and s["strike"] >= atm_strike - 20]
            top_put_oi_otm = max((s for s in below_atm if s["strike"] < spot), key=lambda s: s["put_oi"], default=None)
            if top_put_oi_otm:
                fig.add_vline(
                    x=top_put_oi_otm["strike"],
                    line_dash="dash",
                    line_color="#00cc96",
                    annotation_text=f"Support: ${top_put_oi_otm['strike']:.2f}",
                    annotation_position="top",
                    annotation_font_color="#00cc96",
                )
    
    elif mode == "volume":
        call_vals = [s["call_volume"] for s in strikes_sorted]
        put_vals = [s["put_volume"] for s in strikes_sorted]
        
        fig.add_trace(go.Bar(
            x=x, y=call_vals, name="Call Vol", marker_color="#00cc96",
            hovertemplate="Strike: %{x}<br>Call Vol: %{y:,.0f}<extra></extra>",
        ))
        fig.add_trace(go.Bar(
            x=x, y=put_vals, name="Put Vol", marker_color="#ef553b",
            hovertemplate="Strike: %{x}<br>Put Vol: %{y:,.0f}<extra></extra>",
        ))
        title = "Call vs Put Volume by Strike"
        ytitle = "Volume"
        
        atm_strike = min(strikes_sorted, key=lambda s: abs(s["strike"] - spot))["strike"] if strikes_sorted else None
        if atm_strike:
            above_atm = [s for s in strikes_sorted if s["strike"] >= atm_strike and s["strike"] <= atm_strike + 20]
            top_call_vol_otm = max((s for s in above_atm if s["strike"] > spot), key=lambda s: s["call_volume"], default=None)
            if top_call_vol_otm:
                fig.add_vline(
                    x=top_call_vol_otm["strike"],
                    line_dash="dash",
                    line_color="#ef553b",
                    annotation_text=f"Resistance: ${top_call_vol_otm['strike']:.2f}",
                    annotation_position="bottom",
                    annotation_font_color="#ef553b",
                )
        
        if atm_strike:
            below_atm = [s for s in strikes_sorted if s["strike"] <= atm_strike and s["strike"] >= atm_strike - 20]
            top_put_vol_otm = max((s for s in below_atm if s["strike"] < spot), key=lambda s: s["put_volume"], default=None)
            if top_put_vol_otm:
                fig.add_vline(
                    x=top_put_vol_otm["strike"],
                    line_dash="dash",
                    line_color="#00cc96",
                    annotation_text=f"Support: ${top_put_vol_otm['strike']:.2f}",
                    annotation_position="top",
                    annotation_font_color="#00cc96",
                )

    _add_spot_line(fig, spot)

    fig.update_layout(
        title=title,
        xaxis_title="Strike",
        yaxis_title=ytitle,
        barmode="group",
        hovermode="x unified",
        plot_bgcolor=tmpl["plot_bgcolor"],
        paper_bgcolor=tmpl["paper_bgcolor"],
        font_color=tmpl["font_color"],
        xaxis=dict(gridcolor=tmpl["grid_color"],
            tickmode="array",
            tickvals=x,
            ticktext=[f"{s:g}" for s in x],
        ),
        yaxis=dict(gridcolor=tmpl["grid_color"]),
        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1),
        margin=dict(l=40, r=40, t=60, b=40),
    )

    return fig


def create_heatmap(
    data: list[dict[str, Any]],
    value_field: str,
    title: str,
    spot: float | None = None,
    call_wall: float | None = None,
    put_wall: float | None = None,
    sum_duplicates: bool = False,
) -> go.Figure:
    tmpl = TEMPLATE

    from datetime import datetime
    active_exps = set(e["expiration"] for e in data if e.get("open_interest", 0) > 0)
    data = [e for e in data if e["expiration"] in active_exps]

    expirations = sorted(set(e["expiration"] for e in data))
    exp_labels = [datetime.strptime(e, "%Y-%m-%d").strftime("%m/%d") for e in expirations]
    strikes = sorted(set(e["strike"] for e in data))
    strike_labels = [f"{s:g}" for s in strikes]

    strike_to_idx = {s: i for i, s in enumerate(strikes)}
    exp_to_idx = {e: i for i, e in enumerate(expirations)}

    z = np.full((len(strikes), len(expirations)), np.nan)

    for entry in data:
        s_idx = strike_to_idx.get(entry["strike"])
        e_idx = exp_to_idx.get(entry["expiration"])
        if s_idx is not None and e_idx is not None:
            val = entry.get(value_field, 0) or 0
            if np.isfinite(val):
                if sum_duplicates and np.isfinite(z[s_idx, e_idx]):
                    z[s_idx, e_idx] += val
                else:
                    z[s_idx, e_idx] = val

    is_gex = value_field in ("gex", "net_gex")
    # Open Interest and Volume share the GEX red/green scale (reversed) so the
    # heatmaps read consistently across the tab.
    use_gex_scale = is_gex or value_field in ("open_interest", "volume")
    if is_gex:
        # GEX can reach millions of dollars per cell; show an abbreviated value
        # so the grid text stays readable.
        if z.size:
            text = np.where(np.isnan(z), "", np.vectorize(lambda v: f"{v / 1e6:+.2f}M")(z))
        else:
            text = np.empty(z.shape, dtype=str)
    else:
        z_int = np.where(np.isnan(z), 0, z).astype(int)
        text = np.where(np.isnan(z), "", z_int.astype(str))

    fig = go.Figure(data=go.Heatmap(
        z=z,
        x=exp_labels,
        y=strikes,
        text=text,
        texttemplate="%{text}",
        colorscale=GEX_COLORSCALE if use_gex_scale else "Viridis",
        colorbar=dict(title="GEX ($)" if is_gex else value_field.replace("_", " ").title()),
        hovertemplate=(
            f"Expiration: %{{x}}<br>"
            f"Strike: %{{y}}<br>"
            f"{'GEX' if is_gex else value_field.replace('_', ' ').title()}: %{{z:,.0f}}<br>"
            "<extra></extra>"
        ),
    ))

    fig.update_layout(
        title=title,
        xaxis_title="Expiration",
        yaxis_title="Strike",
        plot_bgcolor=tmpl["plot_bgcolor"],
        paper_bgcolor=tmpl["paper_bgcolor"],
        font_color=tmpl["font_color"],
        xaxis=dict(gridcolor=tmpl["grid_color"], tickangle=45, type="category", fixedrange=True),
        yaxis=dict(gridcolor=tmpl["grid_color"], tickmode="array", tickvals=strikes, ticktext=strike_labels),
        margin=dict(l=40, r=40, t=60, b=80),
    )

    if spot is not None:
        fig.add_hline(
            y=spot,
            line_dash="dash",
            line_color="#ffa15a",
        )
        fig.add_annotation(
            x=1, y=spot, xref="paper", yref="y",
            text=f"Spot<br>${spot:.2f}",
            showarrow=False,
            xanchor="left",
            font_size=11,
            font_color="#ffa15a",
        )

    if call_wall is not None:
        fig.add_hline(
            y=call_wall,
            line_dash="dot",
            line_color="#ef553b",
        )
        fig.add_annotation(
            x=1, y=call_wall, xref="paper", yref="y",
            text=f"Call Wall<br>${call_wall:.2f}",
            showarrow=False,
            xanchor="left",
            font_size=11,
            font_color="#ef553b",
        )

    if put_wall is not None:
        fig.add_hline(
            y=put_wall,
            line_dash="dot",
            line_color="#00cc96",
        )
        fig.add_annotation(
            x=1, y=put_wall, xref="paper", yref="y",
            text=f"Put Wall<br>${put_wall:.2f}",
            showarrow=False,
            xanchor="left",
            font_size=11,
            font_color="#00cc96",
        )

    return fig


def create_gamma_surface(
    data: list[dict[str, Any]],
) -> go.Figure:
    tmpl = TEMPLATE

    from datetime import datetime
    expirations = sorted(set(e["expiration"] for e in data))
    exp_labels = [datetime.strptime(e, "%Y-%m-%d").strftime("%m/%d") for e in expirations]
    strikes = sorted(set(e["strike"] for e in data))

    strike_to_idx = {s: i for i, s in enumerate(strikes)}
    exp_to_idx = {e: i for i, e in enumerate(expirations)}

    z = np.full((len(strikes), len(expirations)), np.nan)
    for entry in data:
        s_idx = strike_to_idx.get(entry["strike"])
        e_idx = exp_to_idx.get(entry["expiration"])
        if s_idx is not None and e_idx is not None:
            val = entry.get("gex", 0) or 0
            if not np.isnan(z[s_idx, e_idx]):
                z[s_idx, e_idx] += val
            else:
                z[s_idx, e_idx] = val

    fig = go.Figure(data=[go.Surface(
        x=exp_labels,
        y=strikes,
        z=z,
        colorscale="RdYlGn",
        colorbar=dict(title="GEX ($)"),
        hovertemplate=(
            "Expiration: %{x}<br>"
            "Strike: %{y}<br>"
            "GEX: %{z:$,.0f}<br>"
            "<extra></extra>"
        ),
    )])

    fig.update_layout(
        title="Gamma Exposure Surface",
        scene=dict(
            xaxis_title="Expiration",
            yaxis_title="Strike",
            zaxis_title="GEX ($)",
        xaxis=dict(gridcolor=tmpl["grid_color"], tickangle=45, type="category"),
            yaxis=dict(gridcolor=tmpl["grid_color"]),
            zaxis=dict(gridcolor=tmpl["grid_color"]),
        ),
        plot_bgcolor=tmpl["plot_bgcolor"],
        paper_bgcolor=tmpl["paper_bgcolor"],
        font_color=tmpl["font_color"],
        margin=dict(l=40, r=40, t=60, b=40),
    )

    return fig


def create_vol_surface_2d(
    data: list[dict[str, Any]],
    rv: float,
    strike_min: float,
    strike_max: float,
    spot: float,
    mode: str = "vrp",
    ssvi_surface: Any = None,
    ssvi_tte: float | None = None,
) -> go.Figure:
    tmpl = TEMPLATE

    from datetime import datetime
    filtered = [e for e in data if strike_min <= e["strike"] <= strike_max]
    if not filtered:
        fig = go.Figure()
        fig.update_layout(title="No data in strike range")
        return fig

    active_exps = set(e["expiration"] for e in filtered if e.get("open_interest", 0) > 0)
    filtered = [e for e in filtered if e["expiration"] in active_exps]
    if not filtered:
        fig = go.Figure()
        fig.update_layout(title="No data in strike range")
        return fig

    expirations = sorted(set(e["expiration"] for e in filtered))
    exp_labels = [datetime.strptime(e, "%Y-%m-%d").strftime("%m/%d") for e in expirations]
    strikes = sorted(set(e["strike"] for e in filtered))
    strike_labels = [f"{s:g}" for s in strikes]

    strike_to_idx = {s: i for i, s in enumerate(strikes)}
    exp_to_idx = {e: i for i, e in enumerate(expirations)}

    if mode == "iv_richness":
        z = np.full((len(strikes), len(expirations)), np.nan)
        for entry in filtered:
            s_idx = strike_to_idx.get(entry["strike"])
            e_idx = exp_to_idx.get(entry["expiration"])
            if s_idx is not None and e_idx is not None:
                iv = entry.get("iv", 0) or 0
                if iv > 3:
                    iv = iv / 100
                if ssvi_surface is not None and ssvi_tte is not None and ssvi_tte > 0:
                    ssvi_iv = ssvi_surface.iv(float(entry["strike"]), float(ssvi_tte))
                    z[s_idx, e_idx] = iv - ssvi_iv
        title = "Volatility Surface (IV Richness)"
        colorbar_title = "IV Richness (pp)"
        text = np.where(np.isnan(z), "", np.round(z * 100, 1).astype(str))
        texttemplate = "%{text}%"
        tickformat = ".0%"
        hovertemplate = (
            "Expiration: %{x}<br>"
            "Strike: %{y}<br>"
            "IV Richness: %{z:.2%}<br>"
            "<extra></extra>"
        )
    else:
        z = np.full((len(strikes), len(expirations)), np.nan)
        for entry in filtered:
            s_idx = strike_to_idx.get(entry["strike"])
            e_idx = exp_to_idx.get(entry["expiration"])
            if s_idx is not None and e_idx is not None:
                iv = entry.get("iv", 0) or 0
                if iv > 3:
                    iv = iv / 100
                z[s_idx, e_idx] = iv - rv
        title = "Volatility Surface (VRP)"
        colorbar_title = "VRP"
        text = np.where(np.isnan(z), "", np.round(z * 100, 1).astype(str))
        texttemplate = "%{text}%"
        tickformat = ".0%"
        hovertemplate = (
            "Expiration: %{x}<br>"
            "Strike: %{y}<br>"
            "VRP: %{z:.2%}<br>"
            "<extra></extra>"
        )

    if mode == "iv_richness":
        cs = [
            [0.0, "#27AE60"], [0.3, "#27AE60"],
            [0.3, "#2ECC71"], [0.5, "#BDC3C7"],
            [0.7, "#F39C12"], [1.0, "#E74C3C"],
        ]
        zmin, zmax = -0.05, 0.05
    elif mode == "vrp":
        cs = [
            [0.0, "#27AE60"], [0.25, "#27AE60"],
            [0.25, "#2ECC71"], [0.6, "#BDC3C7"],
            [0.75, "#F4D03F"], [0.875, "#F39C12"],
            [1.0, "#E74C3C"],
        ]
        zmin, zmax = -0.10, 0.10
    else:
        cs = "RdYlGn"
        zmin = zmax = None

    fig = go.Figure(data=go.Heatmap(
        x=exp_labels,
        y=strikes,
        z=z,
        text=text,
        texttemplate=texttemplate,
        colorscale=cs,
        zmin=zmin,
        zmax=zmax,
        colorbar=dict(title=colorbar_title, tickformat=tickformat, x=1.02),
        hovertemplate=hovertemplate,
    ))

    fig.update_layout(
        title=title,
        xaxis=dict(title="Expiration", gridcolor=tmpl["grid_color"], tickangle=45, type="category", fixedrange=True),
        yaxis=dict(title="Strike", gridcolor=tmpl["grid_color"], tickmode="array", tickvals=strikes, ticktext=strike_labels),
        plot_bgcolor=tmpl["plot_bgcolor"],
        paper_bgcolor=tmpl["paper_bgcolor"],
        font_color=tmpl["font_color"],
        margin=dict(l=40, r=80, t=60, b=40),
    )

    fig.add_hline(
        y=spot,
        line_dash="dash",
        line_color="#ffa15a",
    )
    fig.add_annotation(
        x=1, y=spot, xref="paper", yref="y",
        text=f"Spot<br>${spot:.2f}",
        showarrow=False,
        xanchor="left",
        font_size=11,
        font_color="#ffa15a",
    )

    return fig


def create_dealer_gamma_curve(
    strikes: list[dict[str, Any]],
    spot: float,
    mode: str = "gex",
    gamma_flip: Optional[float] = None,
    call_wall: Optional[float] = None,
    put_wall: Optional[float] = None,
    vex_magnet: Optional[float] = None,
    vex_repellent: Optional[float] = None,
) -> go.Figure:
    tmpl = TEMPLATE
    fig = go.Figure()

    strikes_sorted = sorted(strikes, key=lambda s: s["strike"])
    n = len(strikes_sorted)

    spot_prices = np.linspace(
        min(s["strike"] for s in strikes_sorted) * 0.95,
        max(s["strike"] for s in strikes_sorted) * 1.05,
        200,
    )

    strike_arr = np.array([s["strike"] for s in strikes_sorted])
    gex_arr = np.array([s["net_gex"] for s in strikes_sorted])
    vex_arr = np.array([s["net_vex"] for s in strikes_sorted])
    cex_arr = np.array([s["net_cex"] for s in strikes_sorted])

    suffix_gex = np.empty(n)
    suffix_vex = np.empty(n)
    suffix_cex = np.empty(n)
    suffix_gex[-1] = gex_arr[-1]
    suffix_vex[-1] = vex_arr[-1]
    suffix_cex[-1] = cex_arr[-1]
    for i in range(n - 2, -1, -1):
        suffix_gex[i] = suffix_gex[i + 1] + gex_arr[i]
        suffix_vex[i] = suffix_vex[i + 1] + vex_arr[i]
        suffix_cex[i] = suffix_cex[i + 1] + cex_arr[i]

    indices = np.searchsorted(strike_arr, spot_prices, side="left")
    cumulative_gex = np.where(indices < n, suffix_gex[np.clip(indices, 0, n - 1)], 0.0)
    cumulative_vex = np.where(indices < n, suffix_vex[np.clip(indices, 0, n - 1)], 0.0)
    cumulative_cex = np.where(indices < n, suffix_cex[np.clip(indices, 0, n - 1)], 0.0)

    if mode == "gex":
        y_vals = cumulative_gex.tolist()
        line_color = "#636efa"
        trace_name = "Gamma Exposure"  # Delta changes with spot price
        yaxis_title = "Net GEX ($)"
        zero_label = "Zero<br>Gamma"
    elif mode == "vex":
        y_vals = cumulative_vex.tolist()
        line_color = "#00cc96"
        trace_name = "Vanna Exposure"  # Delta changes with implied volatility
        yaxis_title = "Net VEX ($)"
        zero_label = "Zero<br>Vanna"
    else:
        y_vals = cumulative_cex.tolist()
        line_color = "#ff7f0e"
        trace_name = "Charm Exposure" # Delta changes with time decay
        yaxis_title = "Net CEX ($)"
        zero_label = "Zero<br>Charm"

    fill_colors = {"gex": "rgba(99, 110, 250, 0.1)", "vex": "rgba(0, 204, 150, 0.1)", "cex": "rgba(255, 127, 14, 0.1)"}
    fill_rgba = fill_colors[mode]

    fig.add_trace(go.Scatter(
        x=spot_prices,
        y=y_vals,
        mode="lines",
        name=trace_name,
        line=dict(color=line_color, width=2),
        fill="tozeroy",
        fillcolor=fill_rgba,
    ))

    fig.add_hline(
        y=0,
        line_dash="dash",
        line_color="#ab63fa",
    )
    fig.add_annotation(
        x=1, y=0, xref="paper", yref="y",
        text=zero_label,
        showarrow=False,
        font_color="#ab63fa",
        xanchor="left",
    )

    _add_spot_line(fig, spot)

    if mode == "gex" and gamma_flip:
        fig.add_vline(
            x=gamma_flip,
            line_dash="longdash",
            line_color="#ab63fa",
        )
        fig.add_annotation(
            x=gamma_flip, yref="paper", y=0.08,
            text=f"Gamma Flip: ${gamma_flip:.2f}",
            showarrow=False,
            font_color="#ab63fa",
            font_size=11,
        )

    if mode == "gex":
        if call_wall:
            fig.add_vline(
                x=call_wall,
                line_dash="dot",
                line_color="#ef553b",
                annotation_text=f"Call Wall: ${call_wall:.2f}",
                annotation_position="top",
                annotation_font_color="#ef553b",
            )
        if put_wall:
            fig.add_vline(
                x=put_wall,
                line_dash="dot",
                line_color="#00cc96",
            )
            fig.add_annotation(
                x=put_wall, yref="paper", y=0.08,
                text=f"Put Wall: ${put_wall:.2f}",
                showarrow=False,
                font_color="#00cc96",
                font_size=11,
            )

    if mode == "vex":
        if vex_magnet:
            fig.add_vline(
                x=vex_magnet,
                line_dash="dot",
                line_color="#ef553b",
            )
            fig.add_annotation(
                x=vex_magnet, yref="paper", y=0.12,
                text=f"Magnet: ${vex_magnet:.2f}",
                showarrow=False,
                font_color="#ef553b",
                font_size=11,
            )
        if vex_repellent:
            fig.add_vline(
                x=vex_repellent,
                line_dash="dot",
                line_color="#00cc96",
            )
            fig.add_annotation(
                x=vex_repellent, yref="paper", y=0.12,
                text=f"Repellent: ${vex_repellent:.2f}",
                showarrow=False,
                font_color="#00cc96",
                font_size=11,
            )

    fig.update_layout(
        title=f"Dealer Curve ({trace_name})",
        xaxis_title="Strike",
        yaxis_title=yaxis_title,
        hovermode="x unified",
        plot_bgcolor=tmpl["plot_bgcolor"],
        paper_bgcolor=tmpl["paper_bgcolor"],
        font_color=tmpl["font_color"],
        xaxis=dict(
            gridcolor=tmpl["grid_color"],
            tickmode="auto",
            nticks=20,
            automargin=True,
        ),
        yaxis=dict(gridcolor=tmpl["grid_color"], zeroline=True, zerolinecolor=tmpl["grid_color"]),
        margin=dict(l=40, r=60, t=60, b=80),
    )

    return fig



def create_atm_iv_histogram(
    by_exp: list[dict[str, Any]],
    rv: float = 0.0,
) -> go.Figure:
    """Create a bar chart of ATM IV by expiration date.

    Bars are colored by IV magnitude using a color scale.
    A horizontal line at RV is included.
    """
    tmpl = TEMPLATE
    fig = go.Figure()

    # Filter to entries that have expiration dates (weekdays), sort, label
    weekdays, labels = _weekday_exp_chart_data(by_exp)

    if not weekdays:
        fig.add_annotation(
            text="No expiration data available",
            xref="paper", yref="paper",
            x=0.5, y=0.5, showarrow=False,
        )
        fig.update_layout(
            title="IV by Expiration",
            plot_bgcolor=tmpl["plot_bgcolor"],
            paper_bgcolor=tmpl["paper_bgcolor"],
            font_color=tmpl["font_color"],
        )
        return fig

    atm_ivs = [e.get("atm_iv", 0.0) or 0.0 for e in weekdays]
    dtes = [e.get("dte", 0) or 0 for e in weekdays]

    # Build a color scale based on IV magnitude (greens for low, yellows for mid, reds for high)
    colors = _iv_color_scale(atm_ivs)

    hover_template = (
        "<b>Expiration: %{x}</b><br>"
        "ATM IV: %{y:.2%}<br>"
        "DTE: %{customdata[0]}<br>"
        "<extra></extra>"
    )
    customdata_arr = [[d] for d in dtes]

    fig.add_trace(go.Bar(
        x=labels,
        y=atm_ivs,
        name="ATM IV",
        marker_color=colors,
        hovertemplate=hover_template,
        customdata=customdata_arr,
        showlegend=False,
    ))

    # Add horizontal line at RV
    if rv > 0:
        fig.add_hline(
            y=rv,
            line_dash="dash",
            line_color="#636efa",
            annotation_text=f"RV: {rv*100:.2f}%",
            annotation_position="bottom right",
            annotation_font_color="#636efa",
        )

    fig.update_layout(
        title="IV by Expiration",
        xaxis_title="Expiration",
        yaxis_title="ATM Implied Volatility",
        barmode="group",
        hovermode="x unified",
        plot_bgcolor=tmpl["plot_bgcolor"],
        paper_bgcolor=tmpl["paper_bgcolor"],
        font_color=tmpl["font_color"],
        xaxis=dict(
            gridcolor=tmpl["grid_color"],
            type="category",
        ),
        yaxis=dict(
            gridcolor=tmpl["grid_color"],
            zeroline=True,
            zerolinecolor=tmpl["grid_color"],
            tickformat=".0%",
        ),
        legend=dict(
            orientation="h",
            yanchor="bottom",
            y=1.02,
            xanchor="right",
            x=1,
        ),
        margin=dict(l=40, r=40, t=60, b=40),
    )

    return fig


def create_vrp_chart(
    by_exp: list[dict[str, Any]],
    rv: float,
) -> go.Figure:

    tmpl = TEMPLATE
    fig = go.Figure()

    weekdays, labels = _weekday_exp_chart_data(by_exp)

    if not weekdays or rv <= 0:
        fig.add_annotation(
            text="No VRP data available",
            xref="paper", yref="paper",
            x=0.5, y=0.5, showarrow=False,
        )
        fig.update_layout(
            title="VRP by Expiration",
            plot_bgcolor=tmpl["plot_bgcolor"],
            paper_bgcolor=tmpl["paper_bgcolor"],
            font_color=tmpl["font_color"],
        )
        return fig

    atm_ivs = [e.get("atm_iv", 0.0) or 0.0 for e in weekdays]
    vals = [iv - rv for iv in atm_ivs]
    title = "VRP by Expiration"
    yaxis_title = "VRP (ATM IV - RV)"
    hover_label = "VRP"
    hover_fmt = "%{y:.2%}"
    tick_fmt = ".0%"
    ref_val = 0

    def _vrp_color(v: float) -> str:
        if v <= -0.10:
            return "#27AE60"
        elif v < -0.05:
            return "#2ECC71"
        elif v < 0:
            return "#BDC3C7"
        elif v < 0.05:
            return "#F4D03F"
        elif v <= 0.10:
            return "#F39C12"
        else:
            return "#E74C3C"
    colors = [_vrp_color(v) for v in vals]

    fig.add_trace(go.Bar(
        x=labels,
        y=vals,
        name=hover_label,
        marker_color=colors,
        hovertemplate=f"<b>Expiration: %{{x}}</b><br>{hover_label}: {hover_fmt}<br><extra></extra>",
        showlegend=False,
    ))

    fig.add_hline(y=ref_val, line_dash="dash", line_color="#ab63fa")

    fig.update_layout(
        title=title,
        xaxis_title="Expiration",
        yaxis_title=yaxis_title,
        hovermode="x unified",
        plot_bgcolor=tmpl["plot_bgcolor"],
        paper_bgcolor=tmpl["paper_bgcolor"],
        font_color=tmpl["font_color"],
        xaxis=dict(gridcolor=tmpl["grid_color"], type="category"),
        yaxis=dict(gridcolor=tmpl["grid_color"], zeroline=True, zerolinecolor=tmpl["grid_color"], tickformat=tick_fmt),
        margin=dict(l=40, r=40, t=60, b=40),
    )

    return fig


def create_iv_by_strike(
    strikes: list[dict[str, Any]],
    spot: float,
    ssvi_surface: Any = None,
    ssvi_tte: float | None = None,
) -> go.Figure:
    tmpl = TEMPLATE
    fig = go.Figure()

    strikes_sorted = sorted(strikes, key=lambda s: s["strike"])
    x = [s["strike"] for s in strikes_sorted]
    call_iv = [s.get("call_iv", 0) for s in strikes_sorted]
    put_iv = [s.get("put_iv", 0) for s in strikes_sorted]

    # ATM strike = strike closest to spot; OTM calls = strikes > spot, OTM puts = strikes < spot.
    # Per README: use put IV for strikes below spot (OTM puts) and call IV for strikes >= spot
    # (OTM calls + ATM), VRP is now expiration-based from signals.py: exp_vrp
    spot_f = float(spot)
    atm_strike = min(x, key=lambda k: abs(k - spot_f)) if x else None
    iv = [
        put_iv[i] if (atm_strike is not None and s["strike"] < spot_f) else call_iv[i]
        for i, s in enumerate(strikes_sorted)
    ]

    colors = _iv_color_scale(iv)

    # Moneyness tags for hover ("ATM", "OTM Call", "OTM Put") and bar edge styling
    otm_call_edge = "#1f77b4"   # blue edge for OTM calls (strikes above spot)
    otm_put_edge  = "#ff7f0e"   # orange edge for OTM puts (strikes below spot)
    atm_edge      = "#ffffff"   # white edge highlights the ATM bar
    edge_colors = []
    moneyness = []
    for s in strikes_sorted:
        sk = s["strike"]
        if atm_strike is not None and sk == atm_strike:
            moneyness.append("ATM")
            edge_colors.append(atm_edge)
        elif sk > spot_f:
            moneyness.append("OTM Call")
            edge_colors.append(otm_call_edge)
        else:
            moneyness.append("OTM Put")
            edge_colors.append(otm_put_edge)

    hovertext = [
        f"Strike: {sk:g}<br>IV: {_iv:.2%}<br>{mn}"
        for sk, _iv, mn in zip(x, iv, moneyness)
    ]

    fig.add_trace(go.Bar(
        x=x, y=iv, name="IV",
        marker_color=colors,
        marker_line_color=edge_colors,
        marker_line_width=[2.5 if m == "ATM" else 1 for m in moneyness],
        hovertext=hovertext,
        hoverinfo="text",
    ))

    # SSVI fitted smile overlay — arbitrage-free parametric IV surface
    # evaluated at the visible strikes and the tenor's TTE (in years).
    # Drawn across the visible strike range only (matches the bar x-axis),
    # per README: "SSVI model overlay on IV-by-Strike chart".
    if ssvi_surface is not None and ssvi_tte is not None and ssvi_tte > 0 and x:
        ssvi_curve = [ssvi_surface.iv(float(k), float(ssvi_tte)) for k in x]
        if any(v and v > 0 for v in ssvi_curve):
            fig.add_trace(go.Scatter(
                x=x,
                y=ssvi_curve,
                name="SSVI",
                mode="lines+markers",
                line=dict(color="#FFD700", width=2.5, dash="solid"),
                marker=dict(size=5, color="#FFD700",
                            line=dict(color="#fff", width=1)),
                hovertemplate="<b>Strike: %{x:g}</b><br>SSVI IV: %{y:.2%}<extra></extra>",
            ))
            lidx = min(i for i, v in enumerate(ssvi_curve) if v and v > 0)
            fig.add_annotation(
                x=x[lidx], y=ssvi_curve[lidx],
                text="SSVI",
                font=dict(size=11, color="#FFD700"),
                showarrow=False,
                xanchor="right",
                yanchor="middle",
                xshift=-8,
            )

    # Spot / ATM vertical reference line
    if atm_strike is not None:
        fig.add_vline(
            x=atm_strike,
            line_dash="dash",
            line_color="#ffa15a",
            annotation_text=f"Spot/ATM: ${spot_f:.2f} ({atm_strike:g})",
            annotation_position="top",
            annotation_font_color="#ffa15a",
        )

    fig.update_layout(
        title="Implied Volatility by Strike",
        xaxis_title="Strike",
        yaxis_title="Implied Volatility",
        hovermode="x unified",
        plot_bgcolor=tmpl["plot_bgcolor"],
        paper_bgcolor=tmpl["paper_bgcolor"],
        font_color=tmpl["font_color"],
        xaxis=dict(gridcolor=tmpl["grid_color"]),
        yaxis=dict(gridcolor=tmpl["grid_color"], tickformat=".2%"),
        showlegend=False,
        margin=dict(l=40, r=40, t=60, b=40),
    )
    return fig


def create_iv_richness_by_strike(
    strikes: list[dict[str, Any]],
    spot: float,
    ssvi_surface: Any,
    ssvi_tte: float,
) -> go.Figure:
    tmpl = TEMPLATE
    fig = go.Figure()

    strikes_sorted = sorted(strikes, key=lambda s: s["strike"])
    x = [s["strike"] for s in strikes_sorted]
    market_iv = [
        s.get("put_iv", 0) if s["strike"] < spot else s.get("call_iv", 0)
        for s in strikes_sorted
    ]
    ssvi_iv = [ssvi_surface.iv(float(k), float(ssvi_tte)) for k in x]
    richness = [m - s if m > 0 and s > 0 else 0.0 for m, s in zip(market_iv, ssvi_iv)]

    def _richness_pp_color(v: float) -> str:
        if v < -0.03:
            return "#27AE60"
        elif v < -0.01:
            return "#2ECC71"
        elif v <= 0.01:
            return "#BDC3C7"
        elif v <= 0.03:
            return "#F39C12"
        else:
            return "#E74C3C"
    colors = [_richness_pp_color(v) for v in richness]

    ATM_EDGE = "#ffffff"
    OTM_CALL_EDGE = "#1f77b4"
    OTM_PUT_EDGE = "#ff7f0e"
    edge_colors = []
    moneyness = []
    spot_f = float(spot)
    atm_strike = min(x, key=lambda k: abs(k - spot_f)) if x else None
    for s in strikes_sorted:
        sk = s["strike"]
        if atm_strike is not None and sk == atm_strike:
            moneyness.append("ATM")
            edge_colors.append(ATM_EDGE)
        elif sk > spot_f:
            moneyness.append("OTM Call")
            edge_colors.append(OTM_CALL_EDGE)
        else:
            moneyness.append("OTM Put")
            edge_colors.append(OTM_PUT_EDGE)

    hovertext = [
        f"Strike: {sk:g}<br>IV: {m:.2%}<br>SSVI: {s:.2%}<br>Richness: {r:+.2%}<br>{mn}"
        for sk, m, s, r, mn in zip(x, market_iv, ssvi_iv, richness, moneyness)
    ]

    fig.add_trace(go.Bar(
        x=x, y=richness, name="IV Richness",
        marker_color=colors,
        marker_line_color=edge_colors,
        marker_line_width=[2.5 if m == "ATM" else 1 for m in moneyness],
        hovertext=hovertext,
        hoverinfo="text",
    ))

    fig.add_hline(y=0, line_dash="dash", line_color="#ab63fa")

    if atm_strike is not None:
        fig.add_vline(
            x=atm_strike,
            line_dash="dash",
            line_color="#ffa15a",
            annotation_text=f"Spot/ATM: ${spot_f:.2f}",
            annotation_position="top",
            annotation_font_color="#ffa15a",
        )

    fig.update_layout(
        title="IV Richness by Strike",
        xaxis_title="Strike",
        yaxis_title="IV Richness (IV - SSVI IV)",
        hovermode="x unified",
        plot_bgcolor=tmpl["plot_bgcolor"],
        paper_bgcolor=tmpl["paper_bgcolor"],
        font_color=tmpl["font_color"],
        xaxis=dict(gridcolor=tmpl["grid_color"]),
        yaxis=dict(gridcolor=tmpl["grid_color"], tickformat=".0%"),
        showlegend=False,
        margin=dict(l=40, r=40, t=60, b=40),
    )
    return fig


def _get_est_offset() -> int:
    """ET wall-clock UTC offset in seconds, cached for 5 minutes.

    Called several times per 2-second chart fragment tick; a fresh ZoneInfo
    lookup + datetime.now() each time is pure waste. The offset only changes
    on DST transitions (twice a year), so a short TTL is plenty accurate.
    """
    from zoneinfo import ZoneInfo
    from datetime import datetime
    import time
    global _EST_OFFSET_CACHE
    now = time.time()
    cached = _EST_OFFSET_CACHE
    if cached is not None and now - cached[0] < 300:
        return cached[1]
    offset = ZoneInfo("America/New_York").utcoffset(datetime.now()).total_seconds()
    offset = int(offset)
    _EST_OFFSET_CACHE = (now, offset)
    return offset


_EST_OFFSET_CACHE: tuple[float, int] | None = None


INDICATORS = {
    "SMA 20": {"period": 20, "color": "#B388FF", "lineWidth": 2},
    "SMA 50": {"period": 50, "color": "#FF8C42", "lineWidth": 2},
    "EMA 20": {"period": 20, "color": "#00D5FF", "lineWidth": 2},
    "EMA 200": {"period": 200, "color": "#FF4D6D", "lineWidth": 2},
    "Trend Reversal": {"amplitude": 3},
    "Pivot Signals": {"pivotLength": 2, "length": 50},
    "Volume": {},
    "Andean Squeeze": {"length": 50, "sigLength": 9},
    "EMA 50": {"period": 50, "color": "#FFD700", "lineWidth": 2},
    "Volume Profile": {},
    "VWAP": {"color": "#9400D3", "lineWidth": 2},
    "RSI": {"period": 14, "color": "#00C853", "lineWidth": 2},
    "Supertrend": {"length": 10, "multiplier": 3.0, "color": "#FFA500", "lineWidth": 2},
    "ADX": {"length": 14, "color": "#FFD54F", "lineWidth": 2},
}


def _sma(values: list[float], period: int) -> list[float]:
    import pandas as pd
    s = pd.Series(values)
    sma_series = ta.sma(s, length=period)
    return sma_series.dropna().tolist()


def _ema(values: list[float], period: int) -> list[float]:
    import pandas as pd
    s = pd.Series(values)
    ema_series = ta.ema(s, length=period)
    return ema_series.dropna().tolist()


def _weekday_exp_chart_data(by_exp: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    """Weekday-listed expirations sorted by date, with short MM/DD labels.

    Entries with unparseable expirations are kept rather than dropped
    (shared by the ATM-IV and VRP charts)."""
    from datetime import datetime

    weekdays = []
    for e in by_exp:
        try:
            dt = datetime.strptime(e["expiration"], "%Y-%m-%d")
            if dt.weekday() < 5:
                weekdays.append(e)
        except (ValueError, TypeError):
            weekdays.append(e)

    weekdays.sort(key=lambda e: e["expiration"])

    labels = []
    for e in weekdays:
        try:
            dt = datetime.strptime(e["expiration"], "%Y-%m-%d")
            labels.append(dt.strftime("%m/%d"))
        except (ValueError, TypeError):
            labels.append(e["expiration"])
    return weekdays, labels


def _iv_color_scale(values: list[float]) -> list[str]:
    """Map IVs onto a green → yellow-orange → red ramp, normalized to the
    min/max of the given values (shared by the ATM-IV and IV-by-strike bars)."""
    min_iv = min(values) if values else 0
    max_iv = max(values) if values else 1
    iv_range = max_iv - min_iv if max_iv > min_iv else 1
    colors = []
    for v in values:
        n = (v - min_iv) / iv_range
        if n < 0.33:
            # Green range
            t = n / 0.33
            r, g, b = int(t * 50), int(200 - t * 30), int(100 + t * 50)
        elif n < 0.66:
            # Yellow-orange range
            t = (n - 0.33) / 0.33
            r, g, b = int(50 + t * 205), int(170 - t * 70), int(150 - t * 100)
        else:
            # Red range
            t = (n - 0.66) / 0.34
            r, g, b = 255, int(100 - t * 70), int(50 - t * 30)
        colors.append(f"rgb({max(0, min(255, r))},{max(0, min(255, g))},{max(0, min(255, b))})")
    return colors


def calculate_updn(
    df: pd.DataFrame,
    amplitude: int = 3
) -> pd.DataFrame:
    """
    Python conversion of ThinkScript UpDn Trend Indicator.

    Required columns:
        high, low, close

    Returns:
        highPrice, lowPrice, highma, lowma,
        trend, nextTrend, maxLowPrice, minHighPrice,
        up, dn, UpDn, upSig, dnSig
    """

    df = df.copy()

    high = df["high"].astype(float)
    low = df["low"].astype(float)
    close = df["close"].astype(float)

    n = len(df)

    # Rolling calculations
    highPrice = high.rolling(amplitude, min_periods=amplitude).max()
    lowPrice = low.rolling(amplitude, min_periods=amplitude).min()

    highma = high.rolling(amplitude, min_periods=amplitude).mean()
    lowma = low.rolling(amplitude, min_periods=amplitude).mean()

    # Initialize persistent state arrays
    trend = np.zeros(n, dtype=int)
    nextTrend = np.zeros(n, dtype=int)

    maxLowPrice = np.full(n, np.nan)
    minHighPrice = np.full(n, np.nan)

    up = np.full(n, np.nan)
    dn = np.full(n, np.nan)

    UpDn = np.full(n, np.nan)
    upSig = np.full(n, np.nan)
    dnSig = np.full(n, np.nan)

    high_vals = high.to_numpy(dtype="float64")
    low_vals = low.to_numpy(dtype="float64")
    close_vals = close.to_numpy(dtype="float64")
    high_price_vals = highPrice.to_numpy(dtype="float64")
    low_price_vals = lowPrice.to_numpy(dtype="float64")
    highma_vals = highma.to_numpy(dtype="float64")
    lowma_vals = lowma.to_numpy(dtype="float64")

    # Main calculation loop
    for i in range(n):

        # Previous candle values
        prevLow = low_vals[i - 1] if i > 0 else low_vals[i]
        prevHigh = high_vals[i - 1] if i > 0 else high_vals[i]

        # First bar initialization
        if i == 0:

            trend[i] = 0
            nextTrend[i] = 0

            maxLowPrice[i] = low_vals[i]
            minHighPrice[i] = high_vals[i]

        elif nextTrend[i - 1] == 1:

            previousMaxLow = maxLowPrice[i - 1]

            if (
                not np.isnan(highma_vals[i])
                and highma_vals[i] < max(
                    low_price_vals[i], previousMaxLow
                )
                and close_vals[i] < prevLow
            ):

                trend[i] = 1
                nextTrend[i] = 0

                maxLowPrice[i] = max(
                    low_price_vals[i], previousMaxLow
                )

                minHighPrice[i] = high_price_vals[i]

            else:

                trend[i] = trend[i - 1]
                nextTrend[i] = 1

                maxLowPrice[i] = max(
                    low_price_vals[i], previousMaxLow
                )

                minHighPrice[i] = minHighPrice[i - 1]

        else:

            previousMinHigh = minHighPrice[i - 1]

            if (
                not np.isnan(lowma_vals[i])
                and lowma_vals[i] > min(
                    high_price_vals[i], previousMinHigh
                )
                and close_vals[i] > prevHigh
            ):

                trend[i] = 0
                nextTrend[i] = 1

                maxLowPrice[i] = low_price_vals[i]

                minHighPrice[i] = min(
                    high_price_vals[i], previousMinHigh
                )

            else:

                trend[i] = trend[i - 1]
                nextTrend[i] = 0

                maxLowPrice[i] = maxLowPrice[i - 1]

                minHighPrice[i] = min(
                    high_price_vals[i], previousMinHigh
                )

        # Up / Down calculations
        if i == 0:

            up[i] = maxLowPrice[i]
            dn[i] = 0.0

        elif trend[i] == 0:

            up[i] = (
                dn[i - 1]
                if trend[i - 1] != 0
                else max(maxLowPrice[i], up[i - 1])
            )

            dn[i] = dn[i - 1]

        else:

            up[i] = up[i - 1]

            dn[i] = (
                up[i - 1]
                if trend[i - 1] != 1
                else min(minHighPrice[i], dn[i - 1])
            )

        # Main indicator line
        UpDn[i] = up[i] if trend[i] == 0 else dn[i]

        # Reversal signals
        if i > 0:

            if trend[i] == 0 and trend[i - 1] != 0:
                upSig[i] = UpDn[i]

            if trend[i - 1] == 0 and trend[i] != 0:
                dnSig[i] = UpDn[i]

    # Add results to DataFrame
    df["highPrice"] = highPrice
    df["lowPrice"] = lowPrice
    df["highma"] = highma
    df["lowma"] = lowma

    df["trend"] = trend
    df["nextTrend"] = nextTrend

    df["maxLowPrice"] = maxLowPrice
    df["minHighPrice"] = minHighPrice

    df["up"] = up
    df["dn"] = dn

    df["UpDn"] = UpDn

    df["upSig"] = upSig
    df["dnSig"] = dnSig

    return df


def calculate_pivot_trend(
    df: pd.DataFrame,
    pivotLength: int = 2,
    length: int = 50
) -> pd.DataFrame:

    df = df.copy()

    high = df["high"].astype(float)
    low = df["low"].astype(float)
    close = df["close"].astype(float)
    open_price = df["open"].astype(float)

    n = len(df)

    # ----------------------------------
    # 1. Pivot High and Pivot Low
    # ----------------------------------

    pivotHigh = high == high.rolling(
        pivotLength, min_periods=pivotLength
    ).max()

    pivotLow = low == low.rolling(
        pivotLength, min_periods=pivotLength
    ).min()

    # ----------------------------------
    # 2. Latest Pivot Levels (internal)
    # ----------------------------------

    latest_resistance = np.nan
    latest_support = np.nan

    # ----------------------------------
    # 3. Trend State
    # ----------------------------------

    bullish = np.zeros(n, dtype=bool)
    bearish = np.zeros(n, dtype=bool)

    trend = np.zeros(n, dtype=int)

    buySignal = np.zeros(n, dtype=bool)
    sellSignal = np.zeros(n, dtype=bool)

    # ----------------------------------
    # 4. Weighted Exponential Envelopes
    # ----------------------------------

    alpha = 1.0 / (length + 1)

    bullRaw = np.full(n, np.nan)
    bearRaw = np.full(n, np.nan)

    high_vals = high.to_numpy(dtype="float64")
    low_vals = low.to_numpy(dtype="float64")
    close_vals = close.to_numpy(dtype="float64")
    open_vals = open_price.to_numpy(dtype="float64")
    pivot_high_vals = pivotHigh.to_numpy(dtype=bool)
    pivot_low_vals = pivotLow.to_numpy(dtype=bool)

    for i in range(n):

        # Previous pivot levels (internal only — used for trend signals)
        prev_resistance = latest_resistance
        prev_support = latest_support

        # Update latest resistance / support from the current pivot
        if pivot_high_vals[i]:
            latest_resistance = high_vals[i]

        if pivot_low_vals[i]:
            latest_support = low_vals[i]

        # Trend conditions use previous pivot levels
        bullish[i] = (
            not np.isnan(prev_resistance)
            and close_vals[i] > prev_resistance
        )

        bearish[i] = (
            not np.isnan(prev_support)
            and close_vals[i] < prev_support
        )

        # Persistent trend state
        if bullish[i]:
            trend[i] = 1

        elif bearish[i]:
            trend[i] = -1

        elif i > 0:
            trend[i] = trend[i - 1]

        else:
            trend[i] = 0

        # BUY / SELL signals
        previous_trend = trend[i - 1] if i > 0 else 0

        buySignal[i] = (
            trend[i] == 1 and previous_trend != 1
        )

        sellSignal[i] = (
            trend[i] == -1 and previous_trend != -1
        )

        # ----------------------------------
        # 5. Bull Raw / Bear Raw
        # ----------------------------------

        if i == 0:
            bullRaw[i] = max(
                close_vals[i], open_vals[i]
            )

            bearRaw[i] = min(
                close_vals[i], open_vals[i]
            )

        else:
            bullRaw[i] = max(
                max(close_vals[i], open_vals[i]),
                bullRaw[i - 1] - alpha * (
                    bullRaw[i - 1] - close_vals[i]
                )
            )

            bearRaw[i] = min(
                min(close_vals[i], open_vals[i]),
                bearRaw[i - 1] + alpha * (
                    close_vals[i] - bearRaw[i - 1]
                )
            )

    # ----------------------------------
    # 6. Weighted Moving Average
    # ----------------------------------

    bullWMA = pd.Series(bullRaw, index=df.index).rolling(
        length, min_periods=length
    ).apply(
        lambda x: np.dot(
            x, np.arange(1, length + 1)
        ) / (length * (length + 1) / 2),
        raw=True
    )

    bearWMA = pd.Series(bearRaw, index=df.index).rolling(
        length, min_periods=length
    ).apply(
        lambda x: np.dot(
            x, np.arange(1, length + 1)
        ) / (length * (length + 1) / 2),
        raw=True
    )

    # ----------------------------------
    # 7. Add Results to DataFrame
    # ----------------------------------

    df["bullish"] = bullish
    df["bearish"] = bearish

    df["trend"] = trend

    df["buySignal"] = buySignal
    df["sellSignal"] = sellSignal

    df["Buy"] = np.where(
        buySignal, low, np.nan
    )

    df["Sell"] = np.where(
        sellSignal, high, np.nan
    )

    df["bullRaw"] = bullRaw
    df["bearRaw"] = bearRaw

    df["bullWMA"] = bullWMA
    df["bearWMA"] = bearWMA

    # Envelope direction
    df["bullWMA_color"] = np.where(
        bullWMA > bullWMA.shift(1),
        "GREEN",
        "RED"
    )

    df["bearWMA_color"] = np.where(
        bearWMA > bearWMA.shift(1),
        "GREEN",
        "RED"
    )

    return df


# RTH session open in seconds-of-day (ET wall-clock), 9:30 ET = 34200s.
_RTH_OPEN_SOD = 9 * 3600 + 30 * 60


def _anchored_vwap(
    times: list[int],
    highs: list[float],
    lows: list[float],
    closes: list[float],
    volumes: list[float],
) -> list[float | None]:
    """Anchored VWAP (session / RTH-open anchor).

    Each new RTH session — the first bar whose ET wall-clock seconds-of-day
    is >= 9:30 ET (i.e. >= 34200s) on a new ET date — starts a fresh
    cumulative sum:  vwap[i] = sum(typical * vol) / sum(vol) within the
    current session. Bars before the first 9:30 ET in the loaded history
    (e.g. overnight data with no RTH open yet) accumulate into the
    "pending first session" so the VWAP line is continuous and useful.

    `times` MUST be the same ET-adjusted unix seconds produced by
    `_convert_time(t, et_offset)` (negative `et_offset`), so that
    `T % 86400` reads out as ET seconds-of-day and `T // 86400` is the
    ET date index.

    Returns a list the same length as the inputs; entries where
    cumulative volume is 0 (no volume and no prior anchor) are returned
    as None so the caller can filter them out for chart plotting.
    """
    n = len(times)
    if n == 0:
        return []
    out: list[float | None] = [None] * n
    cum_pv = 0.0
    cum_v = 0.0
    cur_day = None
    have_session = False
    for i in range(n):
        t = int(times[i])
        et_day = t // 86400
        et_sod = t % 86400
        # Start a fresh session on the first bar at/after 9:30 ET of a new
        # ET date. The very first bar always seeds the initial session so
        # the VWAP isn't blank when history begins pre-9:30 ET.
        new_session = False
        if not have_session:
            new_session = True
        elif et_sod >= _RTH_OPEN_SOD and et_day != cur_day:
            new_session = True
        if new_session:
            cur_day = et_day
            have_session = True
            cum_pv = 0.0
            cum_v = 0.0
        v = float(volumes[i]) if volumes and volumes[i] else 0.0
        h = float(highs[i]); l = float(lows[i]); c = float(closes[i])
        if v > 0:
            typical = (h + l + c) / 3.0
            cum_pv += typical * v
            cum_v += v
        if cum_v > 0:
            out[i] = cum_pv / cum_v
    return out


def _andean_core(
    opens: list[float],
    closes: list[float],
    length: int = 50,
) -> tuple[list[float], list[float], list[float], list[float]]:
    """Shared recursive-envelope core of the Andean Oscillator
    (up1/up2/dn1/dn2 recursion seeded from the first close).

    Returns (up1, up2, dn1, dn2), each the same length as ``closes``.
    """
    n = len(closes)
    if n == 0:
        return [], [], [], []
    alpha = 2.0 / (length + 1)
    up1 = [closes[0]]
    up2 = [closes[0] * closes[0]]
    dn1 = [closes[0]]
    dn2 = [closes[0] * closes[0]]
    for i in range(1, n):
        c = closes[i]
        o = opens[i]
        c2 = c * c
        o2 = o * o
        up1.append(max(max(c, o), up1[-1] - (up1[-1] - c) * alpha))
        up2.append(max(max(c2, o2), up2[-1] - (up2[-1] - c2) * alpha))
        dn1.append(min(min(c, o), dn1[-1] + (c - dn1[-1]) * alpha))
        dn2.append(min(min(c2, o2), dn2[-1] + (c2 - dn2[-1]) * alpha))
    return up1, up2, dn1, dn2


def _andean_powers(
    up1: list[float],
    up2: list[float],
    dn1: list[float],
    dn2: list[float],
) -> tuple[list[float], list[float]]:
    """Bull (lower-envelope) / bear (upper-envelope) statistical powers
    sqrt(E[x^2] - E[x]^2) used by the Andean Oscillator."""
    bull = []
    bear = []
    for u1, u2, d1, d2 in zip(up1, up2, dn1, dn2):
        br = d2 - d1 * d1
        ber = u2 - u1 * u1
        bull.append(br ** 0.5 if br > 0 else 0.0)
        bear.append(ber ** 0.5 if ber > 0 else 0.0)
    return bull, bear


def _andean_oscillator(
    opens: list[float],
    closes: list[float],
    length: int = 50,
    sigLength: int = 9,
) -> tuple[list[float], list[float]]:
    """Andean Oscillator: returns (oscillator, signal-EMA)."""
    up1, up2, dn1, dn2 = _andean_core(opens, closes, length)
    if not up1:
        return [], []
    bull, bear = _andean_powers(up1, up2, dn1, dn2)
    osc = [b - be for b, be in zip(bull, bear)]
    sigAlpha = 2.0 / (sigLength + 1)
    signal = []
    for i, o in enumerate(osc):
        sig = o if i == 0 else signal[-1] + sigAlpha * (o - signal[-1])
        signal.append(sig)
    return osc, signal


def _squeeze_detector(closes, highs, lows, sqzLength=20, highDev=2.0, midDev=1.5, lowDev=1.0):
    if len(closes) < sqzLength:
        return [], [], []
    bbMiddle = _sma(closes, sqzLength)
    # Rolling variance via the running window sums (sum and sum-of-squares
    # slide in O(1) per bar) — avoids the previous O(n·sqzLength) re-slicing,
    # and reuses bbMiddle instead of recomputing the window mean.
    n = len(closes)
    rolling_sum = 0.0
    rolling_sq = 0.0
    bbUpper = [0.0] * (n - sqzLength + 1)
    for i in range(n):
        c = closes[i]
        rolling_sum += c
        rolling_sq += c * c
        if i >= sqzLength:
            old = closes[i - sqzLength]
            rolling_sum -= old
            rolling_sq -= old * old
        if i >= sqzLength - 1:
            idx = i - sqzLength + 1
            mean = rolling_sum / sqzLength
            var = rolling_sq / sqzLength - mean * mean
            std = var ** 0.5 if var > 0 else 0.0
            bbUpper[idx] = bbMiddle[idx] + highDev * std
    tr = []
    for i in range(len(closes)):
        if i == 0:
            tr.append(highs[i] - lows[i])
        else:
            tr.append(max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1])))
    kc_atr = _sma(tr, sqzLength)
    kcUpper = []
    kcMiddle = []
    kcLower = []
    for i in range(sqzLength - 1, len(closes)):
        kcUpper.append(bbMiddle[i - sqzLength + 1] + highDev * kc_atr[i - sqzLength + 1])
        kcMiddle.append(bbMiddle[i - sqzLength + 1] + midDev * kc_atr[i - sqzLength + 1])
        kcLower.append(bbMiddle[i - sqzLength + 1] + lowDev * kc_atr[i - sqzLength + 1])
    sqzRed = [None] * len(closes)
    sqzBlack = [None] * len(closes)
    sqzOrange = [None] * len(closes)
    for i in range(sqzLength - 1, len(closes)):
        idx = i - sqzLength + 1
        kc_idx = i - sqzLength + 1
        bb_val_upper = bbUpper[idx]
        kc_val_upper = kcUpper[kc_idx] if kc_idx < len(kcUpper) else float('inf')
        kc_val_lower = kcLower[kc_idx] if kc_idx < len(kcLower) else float('inf')
        kc_val_mid = kcMiddle[kc_idx] if kc_idx < len(kcMiddle) else 0.0
        # Classify by Upper BB position relative to Keltner Channel levels:
        #   sqzRed    — KC_Low < BB_Upper < KC_Mid   (tight squeeze, lower half)
        #   sqzBlack  — KC_Mid < BB_Upper < KC_High (upper half / expansion)
        #   sqzOrange — BB_Upper <= KC_Low          (very tight squeeze)
        if bb_val_upper <= kc_val_lower:
            sqzOrange[i] = {"state": "orange"}
        elif kc_val_lower < bb_val_upper < kc_val_mid:
            sqzRed[i] = {"state": "red"}
        elif kc_val_mid < bb_val_upper < kc_val_upper:
            sqzBlack[i] = {"state": "black"}

    return sqzRed, sqzBlack, sqzOrange


STYLE = """
<style>
    .stApp > header { display: none; }
    .main .block-container {
        padding-top: 1rem !important;
        padding-bottom: 1rem !important;
        max-width: 100% !important;
    }
    div[data-testid="stMetricValue"] {
        font-size: 1.5rem !important;
    }
    .stSelectbox label, .stMultiSelect label {
        font-size: 0.85rem !important;
    }
    .stAlert, .stSuccess, .stWarning, .stInfo {
        background: none !important;
        background-color: transparent !important;
    }
    /* Disable browser scroll-anchoring so the page scroll position stays
       stable when fragment (auto-rerun) content above/below the viewport
       re-renders (e.g., the candlestick chart rebuilding every 2s). */
    html, body, .stApp, .main, [data-testid="stAppViewContainer"],
    [data-testid="stMain"], [data-testid="stFragment"],
    .stVerticalBlock, .element-container, .stBlock {
        overflow-anchor: none !important;
    }
    /* Keep the candlestick chart container a fixed-size box so clearing
       its children during a 2s fragment re-render doesn't momentarily
       collapse the page layout (which would let scroll anchoring jump). */
    div[id="lwc_candlestick"] {
        overflow-anchor: none !important;
        contain: size layout style !important;
        min-height: 420px !important;
    }
</style>
"""

CSS = """
<style>
    .gex-metric {
        background: #f8fafc;
        border-radius: 8px;
        padding: 12px 16px;
        border: 1px solid #e2e8f0;
        text-align: center;
    }
    .gex-metric .label {
        font-size: 0.75rem;
        color: #64748b;
        text-transform: uppercase;
        letter-spacing: 0.05em;
        margin-bottom: 4px;
    }
    .gex-metric .value {
        font-size: 1.25rem;
        font-weight: 700;
        font-variant-numeric: tabular-nums;
    }
    .gex-metric .value.positive { color: #00cc96; }
    .gex-metric .value.negative { color: #ef553b; }
    .gex-metric .value.neutral { color: #1e293b; }
    .gex-metric .value.warning { color: #eab308; }
</style>
"""


def _get_style() -> str:
    return STYLE


def _get_css() -> str:
    return CSS
