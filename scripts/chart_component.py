"""Lightweight-charts rendered directly in the main Streamlit document.

The chart lives in a *constant* ``st.html`` host element (with
``unsafe_allow_javascript=True``): Streamlit's frontend only re-runs the
embedded scripts when the sanitized body changes, so a constant host body
means the chart DOM (and any pan/zoom state) survives every fragment tick.

Each tick also renders a tiny *payload* element whose body changes (it holds
the current chart data).  Its script re-executes every tick and calls the
host-registered dispatcher ``window.__cw_tick_<root_id>(init)``, which either
rebuilds the chart (structure changed) or incrementally updates only the last
bar of each series (structure unchanged) via ``series.update()``.
"""

import json
import logging
import os
import shutil
import pandas as pd

import streamlit as st

logger = logging.getLogger(__name__)

_BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # repo root (this module lives in scripts/; static/ must sit next to app.py for Streamlit static serving)
_ROOT_ID = "lwc_candlestick"
_STATIC_LIB_DIR = os.path.join(_BASE_DIR, "static")
_STATIC_LIB_PATH = os.path.join(_STATIC_LIB_DIR, "_lwc_lib.js")
_STATIC_LIB_URL = "/app/static/_lwc_lib.js"
_STATIC_LIB_CHECKED = False


def convert_series_to_dict(series):
    """Convert a pandas Series to a JSON-serializable dictionary."""
    result = {}
    for k, v in series.items():
        # Convert timestamp to milliseconds for JSON serialization
        if isinstance(k, pd.Timestamp):
            time_key = int(k.timestamp() * 1000)
        else:
            time_key = str(k)
        result[time_key] = float(v) if not isinstance(v, (int, float)) else v
    return result


def _ensure_static_lib() -> bool:
    """Copy the vendored LWC bundle into static/ so Streamlit serves it over HTTP.

    Requires ``server.enableStaticServing = true`` in .streamlit/config.toml
    (see the config file shipped with the app).
    """
    global _STATIC_LIB_CHECKED
    if _STATIC_LIB_CHECKED:
        return True
    try:
        src = os.path.join(_BASE_DIR, "_lwc_lib.js")
        if not os.path.exists(src):
            return False
        os.makedirs(_STATIC_LIB_DIR, exist_ok=True)
        need_copy = True
        if os.path.exists(_STATIC_LIB_PATH):
            try:
                if (os.path.getmtime(src) == os.path.getmtime(_STATIC_LIB_PATH)
                        and os.path.getsize(src) == os.path.getsize(_STATIC_LIB_PATH)):
                    need_copy = False
            except OSError:
                need_copy = True
        if need_copy:
            shutil.copy2(src, _STATIC_LIB_PATH)
        _STATIC_LIB_CHECKED = True
        return True
    except Exception:
        return False


# ------------------------------------------------------------------
# Chart init logic (kept free of < at top-level of the HTML source --
# scripts are injected via st.html(unsafe_allow_javascript=True)).

def build_host_js(root_id: str = _ROOT_ID) -> str:
    """Build the chart host JavaScript as a single self-contained JS snippet.

    All per-render values (data, colors, pane heights) arrive at runtime via
    ``window.__cw_tick_<root_id>(init)`` dispatch calls, so the host script is
    a constant string: its st.html element never re-runs its innerHTML/scripts,
    keeping the chart DOM (and any pan/zoom state) alive across ticks.
    """
    return """
(function() {
    const ROOT_ID = '%(root_id)s';
    var DATA = null;
    let container = document.getElementById(ROOT_ID);
    if (!container) {
        container = document.createElement('div');
        container.id = ROOT_ID;
        container.style.cssText = 'width:100%%;position:relative;';
        document.body.appendChild(container);
    }

    const RENDER_KEY = '__lwc_render_' + ROOT_ID;
    let RENDER_VERSION = (window[RENDER_KEY] || 0) + 1;
    window[RENDER_KEY] = RENDER_VERSION;
    const CHART_KEY = '__lwc_chart_' + ROOT_ID;
    // Invalidate any stale chart state from a previous host-script instance so
    // the next dispatch rebuilds fresh chart DOM (e.g. after an element remount).
    window[CHART_KEY + '__state'] = null;

    function __cwSetStatus(stObj) {
        const colors = {
            info:    {bg: 'rgba(33,150,243,0.92)', fg: '#ffffff'},
            success: {bg: 'rgba(0,204,150,0.92)', fg: '#0e1117'},
            warning: {bg: 'rgba(255,193,7,0.95)',  fg: '#31333f'},
        };
        let badge = document.getElementById('cw_status_badge');
        if (stObj && stObj.text) {
            const c = colors[stObj.level || 'info'] || colors.info;
            if (!badge) {
                badge = document.createElement('div');
                badge.id = 'cw_status_badge';
                badge.style.cssText = 'position:absolute;top:4px;left:4px;padding:4px 10px;border-radius:6px;background:' + c.bg + ';color:' + c.fg + ';font-size:12px;font-weight:600;pointer-events:none;z-index:10;box-shadow:0 1px 3px rgba(0,0,0,0.35);white-space:nowrap;';
                if (container) container.appendChild(badge);
            }
            badge.textContent = stObj.text;
            badge.style.background = c.bg;
            badge.style.color = c.fg;
            badge.style.display = '';
        } else if (badge) {
            badge.style.display = 'none';
        }
    }

    function initChart() {
        if (typeof LightweightCharts === 'undefined') {
            requestAnimationFrame(initChart);
            return;
        }
        doInit();
    }
    function doInit() {
        if (window[RENDER_KEY] !== RENDER_VERSION) return;
        if (!DATA || !DATA.init) return;
        // Refresh the container reference: React may have recreated the div
        // (innerHTML reset) since the host script ran; never build into a
        // detached node.
        container = document.getElementById(ROOT_ID) || container;

        const PAYLOAD_HASH_KEY = '__lwc_payload_hash_' + ROOT_ID;
        const PAYLOAD_VERSION_KEY = '__lwc_payload_version_' + ROOT_ID;
        let _payloadHash = '';
        try { _payloadHash = JSON.stringify(DATA.init); } catch (e) { _payloadHash = ''; }
        if (window[PAYLOAD_HASH_KEY] === _payloadHash && container && container.firstChild && (window[PAYLOAD_VERSION_KEY] || 0) > 0) {
            window[RENDER_KEY] = window[PAYLOAD_VERSION_KEY];
            return;
        }
        window[PAYLOAD_HASH_KEY] = _payloadHash;
        window[PAYLOAD_VERSION_KEY] = RENDER_VERSION;

        const SAVED_KEY = '__lwc_saved_' + ROOT_ID;
        const prevSaved = window[SAVED_KEY];
        window[SAVED_KEY] = null;

        const d = DATA.init;
        const bg = (d.theme && d.theme.bg) || '#ffffff';
        const tc = (d.theme && d.theme.text) || '#1e293b';
        const gc = (d.theme && d.theme.grid) || '#e9eef3';

        const MAIN_H = (d.heights && d.heights.main) || 420;
        const VOL_H = (d.heights && d.heights.vol) || 0;
        const OSC_H = (d.heights && d.heights.osc) || 0;

        const panes = [{id: 'right', h: MAIN_H}];
        if (d.volume_series) panes.push({id: 'volume', h: VOL_H});
        if (d.andean_series) panes.push({id: 'osc', h: OSC_H});

        const paneIds = new Set(panes.map(function(p) { return p.id; }));
        const PANE_H_DEFAULT = 100;
        function ensurePane(pid) {
            if (pid === 'right' || pid === '' || pid == null) return;
            if (paneIds.has(pid)) return;
            paneIds.add(pid);
            panes.push({id: pid, h: PANE_H_DEFAULT});
        }
        function collectPaneIds(seriesArr) {
            if (!seriesArr) return;
            for (const s of seriesArr) {
                const pid = (s.options || {}).priceScaleId;
                if (pid && pid !== 'right') ensurePane(pid);
            }
        }
        collectPaneIds(d.series);
        collectPaneIds(d.volume_series);
        collectPaneIds(d.andean_series);

        const TOTAL_H = panes.reduce(function(s, p) { return s + p.h; }, 0);
        const GAP = 4;

        container.style.height = TOTAL_H + 'px';

        while (container.firstChild) container.removeChild(container.firstChild);

        const chart = LightweightCharts.createChart(container, {
            height: TOTAL_H,
            // autoSize: Streamlit tabs mount hidden panels (width 0). Without
            // this the chart would be built once at width 0 and never repaint
            // when the tab is opened; with it, the library re-measures and
            // redraws whenever the container becomes visible/resizes.
            autoSize: true,
            layout: {background:{type:'solid',color:bg}, textColor:tc},
            grid: {vertLines:{color:gc}, horzLines:{color:gc}},
            crosshair: {mode:0},
            handleScroll: true,
            handleScale: {
                mouseWheel: true,
                pressedMouseMove: true,
                axisPressedMouseMove: true,
                axisTouch: true,
            },
            timeScale: {
                borderColor: gc,
                timeVisible: true,
                secondsVisible: false,
                fixLeftEdge: false,
                fixRightEdge: false,
                lockFirstTime: false,
                allowScroll: true,
                allowZoom: true,
                rightOffset: 10,   // 10 bars of blank space on the right edge
            },
        });

        let candleSeries = null;
        const paneSeries = {};
        const paneSeriesAll = {};
        function _registerSeries(paneId, series) {
            if (!paneId || !series) return;
            if (!paneSeriesAll[paneId]) paneSeriesAll[paneId] = [];
            paneSeriesAll[paneId].push(series);
            if (!paneSeries[paneId]) paneSeries[paneId] = series;
        }
        const _allSeriesByKey = {};
        function addSeries(s) {
            let series = null;
            if (s.type === 'Candlestick') {
                series = chart.addCandlestickSeries(s.options || {});
                candleSeries = series;
                _registerSeries('right', series);
            } else if (s.type === 'Line') {
                series = chart.addLineSeries(s.options || {});
            } else if (s.type === 'Histogram') {
                series = chart.addHistogramSeries(s.options || {});
            }
            if (series && s.data) {
                series.setData(s.data);
                series.__cwN = s.data.length;
            }
            if (series && s.markers && series.setMarkers) {
                // Round dots / arrows attached to the series (e.g. squeeze
                // dots on the Andean zero line, trend reversal arrows).
                try {
                    series.setMarkers(s.markers);
                    series.__cwM = s.markers.length;
                    series.__cwMSig = JSON.stringify(s.markers);
                } catch (_) {}
            }
            if (series && s.key) {
                _allSeriesByKey[s.key] = series;
            }
            if (series) {
                const declaredPid = (s.options || {}).priceScaleId;
                if (declaredPid && declaredPid !== 'right') {
                    if (!paneIds.has(declaredPid)) {
                        try { chart.removeSeries(series); } catch (_) {}
                        return;
                    }
                }
                const pid = declaredPid || 'right';
                _registerSeries(pid, series);
            }
        }

        for (const s of d.series || []) { addSeries(s); }
        for (const s of d.volume_series || []) { addSeries(s); }
        for (const s of d.andean_series || []) { addSeries(s); }

        const paneEdges = {};
        let y = 0;
        for (const p of panes) {
            const topPx = y + GAP;
            const bottomPx = y + p.h - GAP;
            paneEdges[p.id] = {top: topPx, bottom: bottomPx};
            const isMain = (p.id === 'right');
            chart.priceScale(p.id).applyOptions({
                scaleMargins: {top: topPx / TOTAL_H, bottom: (TOTAL_H - bottomPx) / TOTAL_H},
                visible: true,
                autoScale: true,
                borderVisible: true,
                ...(isMain ? {} : {
                    visible: false,
                    borderVisible: false,
                    mode: 0,
                }),
            });
            y += p.h;
        }

        function applyPanePriceFormat(seriesArr) {
            if (!seriesArr) return;
            for (const s of seriesArr) {
                const pid = (s.options || {}).priceScaleId;
                if (!pid || pid === 'right') continue;
                const opts = s.options || (s.options = {});
                if (!opts.priceFormat) {
                    opts.priceFormat = {type: 'price', precision: 2, minMove: 0.01};
                }
            }
        }
        applyPanePriceFormat(d.andean_series);

        const AXIS_W = 60;
        const indicatorPanes = panes.filter(function(p) { return p.id !== 'right'; });
        const axisOverlays = [];
        for (const p of indicatorPanes) {
            const ov = document.createElement('canvas');
            ov.style.cssText = 'position:absolute;right:0;pointer-events:none;z-index:6;';
            container.appendChild(ov);
            axisOverlays.push({paneId: p.id, canvas: ov, ctx: ov.getContext('2d'), lastSig: null});
        }

        function formatTick(v, isVolume) {
            if (v == null || isNaN(v)) return '';
            if (isVolume) {
                const a = Math.abs(v);
                if (a >= 1e9) return (v / 1e9).toFixed(1) + 'B';
                if (a >= 1e6) return (v / 1e6).toFixed(1) + 'M';
                if (a >= 1e3) return (v / 1e3).toFixed(1) + 'K';
                return String(Math.round(v));
            }
            return v.toFixed(2);
        }

        function drawPaneAxis(ov) {
            const series = paneSeries[ov.paneId];
            const edges = paneEdges[ov.paneId];
            if (!series || !edges) return;
            const isVolume = (ov.paneId === 'volume');
            let topP, botP;
            try {
                topP = series.coordinateToPrice(edges.top);
                botP = series.coordinateToPrice(edges.bottom);
            } catch (_) { return; }
            if (topP == null || botP == null) return;
            const lo = Math.min(topP, botP);
            const hi = Math.max(topP, botP);
            if (!(lo < hi)) return;
            const span = hi - lo;
            const NUM_TICKS = 5;
            const w = container.clientWidth;
            const dpw = typeof window.devicePixelRatio === 'number' ? window.devicePixelRatio : 1;
            const stripW = AXIS_W;
            const stripH = edges.bottom - edges.top;
            if (stripH <= 0) return;
            if (ov.canvas.width !== Math.floor(stripW * dpw) || ov.canvas.height !== Math.floor(stripH * dpw)) {
                ov.canvas.width = Math.floor(stripW * dpw);
                ov.canvas.height = Math.floor(stripH * dpw);
                ov.canvas.style.width = stripW + 'px';
                ov.canvas.style.height = stripH + 'px';
                ov.canvas.style.top = edges.top + 'px';
            }
            const ctx = ov.ctx;
            ctx.setTransform(dpw, 0, 0, dpw, 0, 0);
            ctx.clearRect(0, 0, stripW, stripH);
            ctx.fillStyle = bg;
            ctx.fillRect(0, 0, stripW, stripH);
            ctx.strokeStyle = gc;
            ctx.lineWidth = 1;
            ctx.beginPath();
            ctx.moveTo(0.5, 0);
            ctx.lineTo(0.5, stripH);
            ctx.stroke();
            ctx.fillStyle = tc;
            ctx.font = '11px system-ui, -apple-system, sans-serif';
            ctx.textAlign = 'right';
            ctx.textBaseline = 'middle';
            for (let i = 0; i < NUM_TICKS; i++) {
                const frac = (NUM_TICKS === 1) ? 0.5 : i / (NUM_TICKS - 1);
                const val = lo + frac * span;
                let cy;
                try { cy = series.priceToCoordinate(val); } catch (_) { continue; }
                if (cy == null) continue;
                const localY = cy - edges.top;
                if (localY < 0 || localY > stripH) continue;
                ctx.strokeStyle = gc;
                ctx.beginPath();
                ctx.moveTo(0, localY);
                ctx.lineTo(4, localY);
                ctx.stroke();
                ctx.fillStyle = tc;
                ctx.fillText(formatTick(val, isVolume), stripW - 4, localY);
            }
        }

        function redrawIndicatorAxes() {
            for (const ov of axisOverlays) {
                try { drawPaneAxis(ov); } catch (_) {}
            }
        }

        let axesDirty = true;
        function markAxesDirty() { axesDirty = true; }
        try {
            chart.timeScale().subscribeVisibleTimeRangeChange(markAxesDirty);
            chart.timeScale().subscribeVisibleLogicalRangeChange(markAxesDirty);
        } catch (_) {}
        const axisRO = new ResizeObserver(markAxesDirty);
        axisRO.observe(container);
        let lastAxisSigs = {};
        function axisLoop() {
            if (window[RENDER_KEY] !== RENDER_VERSION) { axisRO.disconnect(); return; }
            let moved = axesDirty;
            for (const p of indicatorPanes) {
                const s = paneSeries[p.id];
                const e = paneEdges[p.id];
                if (!s || !e) continue;
                let sig = '';
                try {
                    const a = s.coordinateToPrice(e.top);
                    const b = s.coordinateToPrice(e.bottom);
                    if (a != null && b != null) sig = a + ':' + b;
                } catch (_) {}
                if (sig !== lastAxisSigs[p.id]) { lastAxisSigs[p.id] = sig; moved = true; }
            }
            if (moved) {
                axesDirty = false;
                redrawIndicatorAxes();
            }
            requestAnimationFrame(axisLoop);
        }
        requestAnimationFrame(axisLoop);

        __cwSetStatus(d.status);

        const ts = chart.timeScale();

        function readVisibleRange(id) {
            const series = paneSeries[id];
            const edges = paneEdges[id];
            if (!series || !edges) return null;
            try {
                const topP = series.coordinateToPrice(edges.top);
                const botP = series.coordinateToPrice(edges.bottom);
                if (topP === null || botP === null) return null;
                const lo = Math.min(topP, botP);
                const hi = Math.max(topP, botP);
                if (!(lo < hi)) return null;
                return { from: lo, to: hi };
            } catch (_) { return null; }
        }

        const pinnedPanes = {};
        function applyVisibleRange(id, from, to) {
            const all = paneSeriesAll[id];
            if (!all || !all.length) return false;
            try {
                const lo = Math.min(from, to);
                const hi = Math.max(from, to);
                const ps = chart.priceScale(id);
                ps.applyOptions({ autoScale: true });
                for (let k = 0; k < all.length; k++) {
                    all[k].applyOptions({
                        autoscaleInfoProvider: function() {
                            return { priceRange: { minValue: lo, maxValue: hi }, margins: { above: 0, below: 0 } };
                        },
                    });
                }
                pinnedPanes[id] = {from: lo, to: hi};
                return true;
            } catch (_) { return false; }
        }

        function savePosition(forcePrice) {
            const tr = ts.getVisibleRange();
            if (!tr) return;
            const logicalRange = ts.getVisibleLogicalRange();
            function snapPrice(id) {
                const ps = chart.priceScale(id);
                let auto = true;
                try { auto = !!ps.options().autoScale; } catch (_) {}
                const pin = pinnedPanes[id];
                if (forcePrice) {
                    return readVisibleRange(id);
                }
                if (pin) {
                    return { from: pin.from, to: pin.to };
                }
                if (!auto) return readVisibleRange(id);
                return null;
            }
            const priceRange = snapPrice('right');
            const subPriceRanges = {};
            for (const pid of Object.keys(paneSeries)) {
                if (pid === 'right') continue;
                const pr = snapPrice(pid);
                if (pr) subPriceRanges[pid] = pr;
            }
            const hadAny = priceRange || Object.keys(subPriceRanges).length;
            window[SAVED_KEY] = {
                mainRange: { from: tr.from, to: tr.to },
                barSpacing: ts.options().barSpacing,
                logicalRange: logicalRange ? { from: logicalRange.from, to: logicalRange.to } : null,
                priceRange: priceRange,
                subPriceRanges: subPriceRanges,
                hasManual: !!hadAny,
            };
        }

        function restoreRange(tsApi, saved) {
            if (!saved) return;
            if (saved.logicalRange) {
                try {
                    tsApi.setVisibleLogicalRange({
                        from: saved.logicalRange.from,
                        to: saved.logicalRange.to,
                    });
                    return true;
                } catch (_) {}
            }
            if (saved.mainRange) {
                try {
                    tsApi.applyOptions({ barSpacing: saved.barSpacing });
                    tsApi.setVisibleRange({ from: saved.mainRange.from, to: saved.mainRange.to });
                    return true;
                } catch (_) {}
            }
            return false;
        }

        let restoredPanes = null;
        if (prevSaved && (prevSaved.logicalRange || prevSaved.mainRange)) {
            restoreRange(ts, prevSaved);
            restoredPanes = {};
            if (prevSaved.priceRange) {
                applyVisibleRange('right', prevSaved.priceRange.from, prevSaved.priceRange.to);
                restoredPanes['right'] = {from: prevSaved.priceRange.from, to: prevSaved.priceRange.to};
            }
            if (prevSaved.subPriceRanges) {
                for (const pid of Object.keys(prevSaved.subPriceRanges)) {
                    const pr = prevSaved.subPriceRanges[pid];
                    if (!pr) continue;
                    applyVisibleRange(pid, pr.from, pr.to);
                    restoredPanes[pid] = {from: pr.from, to: pr.to};
                }
            }
        }

        savePosition();
        if (restoredPanes && Object.keys(restoredPanes).length) {
            const cur = window[SAVED_KEY] || {};
            for (const pid of Object.keys(restoredPanes)) {
                if (pid === 'right') {
                    cur.priceRange = restoredPanes[pid];
                } else {
                    cur.subPriceRanges = cur.subPriceRanges || {};
                    cur.subPriceRanges[pid] = restoredPanes[pid];
                }
            }
            window[SAVED_KEY] = cur;
        }

        ts.subscribeVisibleTimeRangeChange(function(timeRange) {
            if (window[RENDER_KEY] !== RENDER_VERSION) return;
            savePosition(false);
        });

        // Enforce the right blank margin even when a restored pan/zoom (or a
        // stale saved range) left the last candle flush against the edge.
        // Runs after subscriptions so the guarded geometry is captured by
        // savePosition() for subsequent rebuilds.
        let _csCount0 = 0;
        const _serList0 = d.series || [];
        for (let i = 0; i < _serList0.length; i++) {
            if (_serList0[i].type === 'Candlestick') { _csCount0 = (_serList0[i].data || []).length; break; }
        }
        __cwRightMarginGuard(chart, _csCount0 ? _csCount0 - 1 : 0, 5);

        let ySavePending = false;
        function scheduleYSave() {
            if (ySavePending) return;
            ySavePending = true;
            requestAnimationFrame(function() {
                ySavePending = false;
                if (window[RENDER_KEY] !== RENDER_VERSION) return;
                savePosition(true);
            });
        }
        container.addEventListener('pointerup', scheduleYSave);
        container.addEventListener('wheel', scheduleYSave, {passive: true});

        let yDrag = null;
        function paneAt(cy) {
            let acc = 0;
            for (const p of panes) {
                if (cy >= acc && cy < acc + p.h) return p;
                acc += p.h;
            }
            return null;
        }
        function overPriceAxisLabel(px, py) {
            const p = paneAt(py);
            if (!p) return false;
            let axisW = 0;
            try { axisW = chart.priceScale(p.id).width(); } catch (_) { axisW = 0; }
            if (axisW <= 0) return false;
            const chartW = container.clientWidth;
            return px >= chartW - axisW;
        }
        container.addEventListener('pointerdown', function(ev) {
            if (ev.button !== 0) return;
            if (window[RENDER_KEY] !== RENDER_VERSION) return;
            const r = container.getBoundingClientRect();
            const px = ev.clientX - r.left;
            const py = ev.clientY - r.top;
            if (overPriceAxisLabel(px, py)) return;
            const tScaleH = 28;
            if (py > TOTAL_H - tScaleH) return;
            const p = paneAt(py);
            if (!p) return;
            const vr = readVisibleRange(p.id);
            if (!vr) return;
            const edges = paneEdges[p.id];
            yDrag = {
                paneId: p.id,
                startY: py,
                startFrom: Math.min(vr.from, vr.to),
                startTo: Math.max(vr.from, vr.to),
                topPx: edges.top,
                botPx: edges.bottom,
                moving: false,
            };
        }, {passive: true});
        container.addEventListener('pointermove', function(ev) {
            if (!yDrag || window[RENDER_KEY] !== RENDER_VERSION) return;
            if (!(ev.buttons & 1)) { yDrag = null; return; }
            const r = container.getBoundingClientRect();
            const py = ev.clientY - r.top;
            const dy = py - yDrag.startY;
            if (!yDrag.moving && Math.abs(dy) < 3) return;
            yDrag.moving = true;
            const span = yDrag.startTo - yDrag.startFrom;
            if (!(span > 0)) return;
            const paneH = yDrag.botPx - yDrag.topPx;
            if (paneH <= 0) return;
            const shift = (dy / paneH) * span;
            const newFrom = yDrag.startFrom + shift;
            const newTo = yDrag.startTo + shift;
            applyVisibleRange(yDrag.paneId, newFrom, newTo);
        }, {passive: true});
        const endYDrag = function() { yDrag = null; };
        container.addEventListener('pointerup', endYDrag);
        container.addEventListener('pointerleave', endYDrag);
        container.addEventListener('pointercancel', endYDrag);

        function saveLoop() {
            try {
                if (window[RENDER_KEY] !== RENDER_VERSION) return;
                savePosition(false);
            } catch (_) {}
            requestAnimationFrame(saveLoop);
        }
        requestAnimationFrame(saveLoop);

        let vpBars = d.vp_vols ? d.vp_vols.slice() : null;
        let vpDirty = true;
        if (vpBars && candleSeries) {
            const overlay = document.createElement('canvas');
            overlay.style.cssText = 'position:absolute;left:0;top:0;pointer-events:none;z-index:5;';
            container.appendChild(overlay);
            const ctx = overlay.getContext('2d');

            const MAX_W_FRAC = 0.18;
            const NUM_BINS = 60;

            function drawVPVR() {
                const w = container.clientWidth;
                const mainBottom = MAIN_H;
                const logical = chart.timeScale().getVisibleLogicalRange();
                if (!logical) return;
                const fromLog = Math.max(0, Math.floor(logical.from));
                const toLog = Math.min(vpBars.length - 1, Math.ceil(logical.to));
                if (toLog < fromLog) return;

                const hiPrice = candleSeries.coordinateToPrice(0);
                const loPrice = candleSeries.coordinateToPrice(mainBottom - 1);
                if (hiPrice === null || loPrice === null) return;
                const lo = Math.min(hiPrice, loPrice);
                const hi = Math.max(hiPrice, loPrice);
                if (!(lo < hi)) return;
                const binSize = (hi - lo) / NUM_BINS;
                if (binSize <= 0) return;

                const dpw = typeof window.devicePixelRatio === 'number' ? window.devicePixelRatio : 1;
                if (overlay.width !== Math.floor(w * dpw) || overlay.height !== Math.floor(mainBottom * dpw)) {
                    overlay.width = Math.floor(w * dpw);
                    overlay.height = Math.floor(mainBottom * dpw);
                    overlay.style.width = w + 'px';
                    overlay.style.height = mainBottom + 'px';
                }
                ctx.setTransform(dpw, 0, 0, dpw, 0, 0);
                ctx.clearRect(0, 0, w, mainBottom);

                const buyBins = new Array(NUM_BINS).fill(0);
                const sellBins = new Array(NUM_BINS).fill(0);
                let maxSide = 0;
                let maxTotal = 0;
                for (let i = fromLog; i <= toLog; i++) {
                    const v = vpBars[i];
                    if (!v) continue;
                    const bv = v.buy || 0;
                    const sv = v.sell || 0;
                    if (bv <= 0 && sv <= 0) continue;
                    let bLo = v.low, bHi = v.high;
                    if (bHi < lo || bLo > hi) continue;
                    if (bLo < lo) bLo = lo;
                    if (bHi > hi) bHi = hi;
                    const spanLoIdx = Math.floor((bLo - lo) / binSize);
                    const spanHiIdx = Math.min(NUM_BINS - 1, Math.floor((bHi - lo) / binSize));
                    if (spanHiIdx < spanLoIdx) {
                        const idx = Math.max(0, Math.min(NUM_BINS - 1, Math.floor(((bLo + bHi) / 2 - lo) / binSize)));
                        buyBins[idx] += bv; sellBins[idx] += sv;
                        const tot = buyBins[idx] + sellBins[idx];
                        if (buyBins[idx] > maxSide) maxSide = buyBins[idx];
                        if (sellBins[idx] > maxSide) maxSide = sellBins[idx];
                        if (tot > maxTotal) maxTotal = tot;
                        continue;
                    }
                    const span = bHi - bLo;
                    const buyPerUnit = bv / span;
                    const sellPerUnit = sv / span;
                    for (let b = spanLoIdx; b <= spanHiIdx; b++) {
                        const cLo = Math.max(lo + b * binSize, bLo);
                        const cHi = Math.min(lo + (b + 1) * binSize, bHi);
                        const seg = cHi - cLo;
                        if (seg <= 0) continue;
                        const ba = buyPerUnit * seg;
                        const sa = sellPerUnit * seg;
                        buyBins[b] += ba; sellBins[b] += sa;
                        if (buyBins[b] > maxSide) maxSide = buyBins[b];
                        if (sellBins[b] > maxSide) maxSide = sellBins[b];
                        const tot = buyBins[b] + sellBins[b];
                        if (tot > maxTotal) maxTotal = tot;
                    }
                }
                if (maxTotal <= 0) return;

                const halfW = Math.floor(w * MAX_W_FRAC);
                let pocIdx = 0;
                for (let b = 0; b < NUM_BINS; b++) {
                    if ((buyBins[b] + sellBins[b]) > (buyBins[pocIdx] + sellBins[pocIdx])) pocIdx = b;
                }
                for (let b = 0; b < NUM_BINS; b++) {
                    const bv = buyBins[b];
                    const sv = sellBins[b];
                    if (bv <= 0 && sv <= 0) continue;
                    const priceLo = lo + b * binSize;
                    const priceHi = priceLo + binSize;
                    const yHi = candleSeries.priceToCoordinate(priceHi);
                    const yLo = candleSeries.priceToCoordinate(priceLo);
                    if (yHi === null || yLo === null) continue;
                    let y0 = yHi, y1 = yLo;
                    if (y1 < y0) { const t = y0; y0 = y1; y1 = t; }
                    if (y0 > mainBottom || y1 < 0) continue;
                    const isPoc = (b === pocIdx);
                    const barH = Math.max(1, y1 - y0);
                    const buyLen = Math.floor((bv / maxSide) * halfW);
                    const sellLen = Math.floor((sv / maxSide) * halfW);
                    if (sellLen > 0) {
                        ctx.fillStyle = isPoc ? 'rgba(239,85,92,0.95)' : 'rgba(239,85,92,0.55)';
                        ctx.fillRect(w - sellLen - 2, y0, sellLen, barH);
                    }
                    if (buyLen > 0) {
                        ctx.fillStyle = isPoc ? 'rgba(38,166,154,0.95)' : 'rgba(38,166,154,0.55)';
                        ctx.fillRect(w - sellLen - buyLen - 2, y0, buyLen, barH);
                    }
                }
                const pocPrice = lo + (pocIdx + 0.5) * binSize;
                const pocY = candleSeries.priceToCoordinate(pocPrice);
                if (pocY !== null) {
                    ctx.fillStyle = '#ffeb3b';
                    ctx.font = '10px system-ui, -apple-system, sans-serif';
                    ctx.textAlign = 'right';
                    ctx.fillText('POC ' + pocPrice.toFixed(2), w - 4, pocY + 3 || 0);
                    ctx.textAlign = 'left';
                }
            }

            const ro = new ResizeObserver(function() { vpDirty = true; });
            ro.observe(container);
            chart.timeScale().subscribeVisibleTimeRangeChange(function() {
                if (window[RENDER_KEY] !== RENDER_VERSION) return;
                vpDirty = true;
            });
            chart.timeScale().subscribeVisibleLogicalRangeChange(function() {
                if (window[RENDER_KEY] !== RENDER_VERSION) return;
                vpDirty = true;
            });
            let lastPriceSig = null;
            function vpLoop() {
                if (window[RENDER_KEY] !== RENDER_VERSION) { ro.disconnect(); return; }
                let sig = '';
                try {
                    const topP = candleSeries.coordinateToPrice(0);
                    const botP = candleSeries.coordinateToPrice(MAIN_H - 1);
                    if (topP !== null && botP !== null) sig = topP + ':' + botP;
                } catch (_) {}
                if (sig !== lastPriceSig) {
                    lastPriceSig = sig;
                    vpDirty = true;
                }
                if (vpDirty) {
                    vpDirty = false;
                    try { drawVPVR(); } catch (_) {}
                }
                requestAnimationFrame(vpLoop);
            }
            window[CHART_KEY + '__setVp'] = function(v) {
                vpBars = v ? v.slice() : null;
                vpDirty = true;
            };
            requestAnimationFrame(vpLoop);
        }

        window[CHART_KEY] = {
            chart: chart,
            candleSeries: candleSeries,
            paneSeries: paneSeries,
            paneEdges: paneEdges,
        };
        for (const sk of Object.keys(_allSeriesByKey)) {
            window[CHART_KEY + '_' + sk] = _allSeriesByKey[sk];
        }
        window[CHART_KEY + '__state'] = {
            sig: __cwSigOf(d),
            symbol: d.symbol || '',
            chart: chart,
            candleSeries: candleSeries,
            byKey: _allSeriesByKey,
            container: container,
            setStatusFn: __cwSetStatus,
        };
    }

    // ---------------- Per-tick dispatcher (defined once, in-page) ----------------
    function __cwSigOf(d) {
        const keys = [];
        function collect(list) {
            if (!list) return;
            for (let i = 0; i < list.length; i++) keys.push(list[i].type + '|' + (list[i].key || ''));
        }
        collect(d.series); collect(d.volume_series); collect(d.andean_series);
        if (d.vp_vols && d.vp_vols.length) keys.push('vp|1');
        keys.sort();
        // NOTE: wall levels (call/put wall) are intentionally NOT part of the
        // signature. They are data, not structure — a moving wall is applied
        // per-tick as a single-series setData via __applyList, so a wall
        // refresh never triggers a full chart rebuild (the old rebuild-per-
        // wall-change path was the worst source of chart flicker).
        return JSON.stringify([d.symbol || '', keys, d.heights || null]);
    }

    // Keeps at least `minGap` bars of blank space between the last candle and
    // the right edge (the base rightOffset option only governs the initial
    // fit and LWC's auto-shift; a restored pan/zoom or a flush user view
    // would otherwise sit the last candle on the right border forever).
    // Skipped when the user has scrolled left past the last bar — that view
    // is deliberate and must not be hijacked.
    function __cwRightMarginGuard(chart, lastIndex, minGap) {
        try {
            const ts = chart.timeScale();
            const r = ts.getVisibleLogicalRange();
            if (!r || r.to == null || r.from == null) return;
            if (r.to < lastIndex) return;
            if (r.to - lastIndex >= minGap) return;
            const newTo = lastIndex + minGap;
            let newFrom = r.from + (newTo - r.to);
            if (newFrom < 0) newFrom = 0;
            ts.setVisibleLogicalRange({from: newFrom, to: newTo});
        } catch (_) {}
    }

    function tryUpdate(ser, row) {
        if (!row) return true;
        try {
            ser.update(row.value === null ? {time: row.time} : row);
            return true;
        } catch (err) {
            return false;
        }
    }

    function __applyRows(ser, rows) {
        if (!ser || !rows || !rows.length) return;
        const prev = ser.__cwN || 0;
        const n = rows.length;
        if (prev === 0 || n < prev) {
            try { ser.setData(rows); } catch (_) {}
            ser.__cwN = n;
            return;
        }
        // n === prev: refresh the last point (live tick). n > prev: append new bars.
        let ok = true;
        const start = (n === prev) ? n - 1 : prev;
        for (let i = start; i < n && ok; i++) {
            ok = tryUpdate(ser, rows[i]);
        }
        if (!ok) {
            // Out-of-order or stale tail: full (visual) replace for this series only.
            try { ser.setData(rows); } catch (_) {}
        }
        ser.__cwN = n;
    }

    function __applyList(byKey, list) {
        if (!list || !byKey) return;
        for (let i = 0; i < list.length; i++) {
            const s = list[i];
            if (s.type === 'Candlestick') continue;
            const series = byKey[s.key];
            if (!series) continue;
            if (s.flat) {
                // Flat lines (call/put walls): the whole array carries one
                // constant value; refresh with a single setData only when the
                // level or the bar count actually changed. Never per-tick.
                const arr = s.data || [];
                const lastV = arr.length ? arr[arr.length - 1].value : null;
                if (series.__cwLastV !== lastV || (series.__cwN || 0) !== arr.length) {
                    try { series.setData(arr); } catch (_) {}
                    series.__cwLastV = lastV;
                    series.__cwN = arr.length;
                }
                continue;
            }
            __applyRows(series, s.data);
            if (s.markers && series.setMarkers) {
                const msig = JSON.stringify(s.markers);
                if (series.__cwMSig !== msig) {
                    // Marker list changed (new bar, live reversal, or signal
                    // moved) → re-apply it.
                    try { series.setMarkers(s.markers); } catch (_) {}
                    series.__cwM = s.markers.length;
                    series.__cwMSig = msig;
                }
            }
        }
    }

    window['__cw_tick_' + ROOT_ID] = function(init) {
        try {
            window['__cw_last_init_' + ROOT_ID] = init;
            const cur = window[CHART_KEY + '__state'];
            const sig = __cwSigOf(init);
            // If the container vanished or was recreated empty (innerHTML reset,
            // fragment reconciliation), force a rebuild so the chart repaints.
            const containerNow = document.getElementById(ROOT_ID);
            const domOk = !!(containerNow && containerNow.childElementCount > 0);
            if (!cur || cur.sig !== sig || !domOk) {
                // On a symbol switch the saved pan/zoom (incl. PINNED price ranges)
                // belongs to the old ticker's price levels; restoring it would pin
                // the new ticker's price axis to wrong values. Clear it.
                try {
                    if (cur && cur.symbol && init.symbol && cur.symbol !== init.symbol) {
                        window['__lwc_saved_' + ROOT_ID] = null;
                    }
                } catch (_) {}
                try { if (cur && cur.chart && cur.chart.remove) cur.chart.remove(); } catch (_) {}
                window[CHART_KEY + '__state'] = null;
                DATA = {init: init};
                initChart();
                return;
            }
            let cs = null;
            let csSpec = null;
            const serList = init.series || [];
            for (let i = 0; i < serList.length; i++) {
                if (serList[i].type === 'Candlestick') { cs = serList[i].data; csSpec = serList[i]; break; }
            }
            if (cs) {
                const prevCsN = cur.candleSeries.__cwN || 0;
                __applyRows(cur.candleSeries, cs);
                // A new bar was appended: re-assert the 5-bar right margin.
                // Value-only refreshes never move the view.
                if (cs.length > prevCsN) __cwRightMarginGuard(cur.chart, cs.length - 1, 5);
                if (cur.candleSeries.setMarkers) {
                    const cms = (csSpec && csSpec.markers) ? csSpec.markers : [];
                    const cmsig = JSON.stringify(cms);
                    if (cur.candleSeries.__cwMSig !== cmsig) {
                        try { cur.candleSeries.setMarkers(cms); } catch (_) {}
                        cur.candleSeries.__cwM = cms.length;
                        cur.candleSeries.__cwMSig = cmsig;
                    }
                }
            }
            __applyList(cur.byKey, serList);
            __applyList(cur.byKey, init.volume_series);
            __applyList(cur.byKey, init.andean_series);
            try {
                if (window[CHART_KEY + '__setVp'] && init.vp_vols) window[CHART_KEY + '__setVp'](init.vp_vols);
            } catch (_) {}
            if (cur.setStatusFn) try { cur.setStatusFn(init.status); } catch (_) {}
        } catch (err) {
            if (window.console && console.error) console.error('cw tick error', err);
        }
    };

    // Watchdog: covers first-load races, e.g. the payload element executing
    // before the host script, or the chart library still downloading when the
    // first payload arrives. If the container is mounted but empty and a
    // payload has been cached, re-dispatch it; the dispatcher then decides
    // between rebuild and incremental update. Once the chart DOM is alive
    // this interval is a cheap no-op.
    let __cwWatchMiss = 0;
    let __cwLibRetries = 0;
    setInterval(function() {
        try {
            const c = document.getElementById(ROOT_ID);
            if (!c || c.childElementCount > 0) { __cwWatchMiss = 0; return; }
            const lastInit = window['__cw_last_init_' + ROOT_ID];
            if (!lastInit) return;
            if (typeof LightweightCharts !== 'undefined') {
                const fn = window['__cw_tick_' + ROOT_ID];
                if (fn) fn(lastInit);
            } else {
                __cwWatchMiss++;
                if (__cwWatchMiss === 10) {
                    __cwSetStatus({text: 'Loading chart library...', level: 'warning'});
                }
                // Runtime loader fallback: the original tag-driven library load may
                // have failed (static serving disabled, proxy path change,
                // MIME mismatch). Re-append the script tag directly via DOM
                // APIs — runtime-created nodes bypass HTML sanitization,
                // unlike anything embedded in the element body. Retries are
                // capped so a genuinely broken setup cannot loop forever.
                if (__cwWatchMiss >= 15 && __cwWatchMiss %% 15 === 0 && __cwLibRetries < 3) {
                    __cwLibRetries++;
                    try {
                        const s = document.createElement('script');
                        s.src = '%(static_url)s?r=' + Date.now();
                        document.head.appendChild(s);
                    } catch (_) {}
                }
            }
        } catch (e) {}
    }, 600);
})();
""" % {'root_id': root_id, 'static_url': _STATIC_LIB_URL}


def _convert_time(t, et_offset):
    if isinstance(t, (int, float)) and t > 1e11:
        t = int(t / 1000)
    return int(t) + et_offset


def _build_volume_maps(candles: list[dict], et_offset: int) -> tuple[dict, dict, dict]:
    """Per-bar timestamp -> (total, buy, sell) volume maps for the volume-type
    indicators (Volume / Volume Profile / VWAP share the same build)."""
    vol_map: dict = {}
    buy_map: dict = {}
    sell_map: dict = {}
    for c in candles:
        t = _convert_time(c["datetime"], et_offset)
        raw_vol = c.get("volume", 0)
        if raw_vol is None or raw_vol != raw_vol:
            raw_vol = 0
        vol_map[t] = float(raw_vol)
        if "buy_vol" in c and c.get("buy_vol") is not None:
            buy_map[t] = int(c.get("buy_vol", 0) or 0)
        if "sell_vol" in c and c.get("sell_vol") is not None:
            sell_map[t] = int(c.get("sell_vol", 0) or 0)
    return vol_map, buy_map, sell_map


def _bar_volume_split(c: dict, vol: float, buy_map: dict, sell_map: dict) -> tuple[int, int]:
    """Buy/sell volume for one bar, using the streamed split when available
    and otherwise estimating it from the close's position in the bar range."""
    t = c["time"]
    if t in buy_map and t in sell_map:
        bv = buy_map[t]
        sv = sell_map[t]
    else:
        hl = c["high"] - c["low"]
        if hl > 0:
            bv = round(vol * (c["close"] - c["low"]) / hl)
            sv = round(vol * (c["high"] - c["close"]) / hl)
        else:
            bv = sv = round(vol * 0.5)
    bv = 0 if (bv is None or bv != bv) else bv
    sv = 0 if (sv is None or sv != sv) else sv
    return bv, sv


# Cache for the flat wall line data (one constant value per bar). The wall
# level is unchanged on the vast majority of 2-second ticks, so rebuilding
# ~1500 dicts per wall per tick is pure waste; keyed on
# (level, bar count, first/last timestamp) so any bar change invalidates it.
_WALL_DATA_CACHE: dict[tuple[float, int, int, int], list[dict]] = {}


def _flat_wall_data(level: float, cd: list[dict]) -> list[dict]:
    key = (float(level), len(cd), cd[0]["time"], cd[-1]["time"])
    cached = _WALL_DATA_CACHE.get(key)
    if cached is None:
        cached = [{"time": c["time"], "value": level} for c in cd]
        # Keep the cache tiny: only the most recent wall levels matter.
        if len(_WALL_DATA_CACHE) > 8:
            _WALL_DATA_CACHE.clear()
        _WALL_DATA_CACHE[key] = cached
    return cached


def build_init_data(
    candles: list[dict],
    indicators: list[str] | None = None,
    call_wall: float | None = None,
    put_wall: float | None = None,
    last_close: float | None = None,
    forecast_data: pd.DataFrame | None = None,
    forecast_confidence: float | None = None,
    forecast_color: str = "#00ff00",
    forecast_type: str = "mean",
) -> dict:
    from scripts.charts import _get_est_offset, _sma, _ema, calculate_updn, calculate_pivot_trend, _andean_oscillator, _anchored_vwap, _squeeze_detector, INDICATORS
    
     # Handle forecast data conversion from list/dict to pandas DataFrame
    if forecast_data is not None:
        if isinstance(forecast_data, (list, dict)):
            # Convert list of Series or dict to pandas DataFrame
            if isinstance(forecast_data, list) and len(forecast_data) >= 2:
                # Handle list of Series (for confidence intervals)
                try:
                    forecast_data = pd.concat(forecast_data, axis=1)
                    # Handle different number of items: 2 items (mean, upper) or 3 items (mean, lower, upper)
                    if len(forecast_data.columns) == 2:
                        forecast_data.columns = ["lower", "upper"]
                    elif len(forecast_data.columns) == 3:
                        forecast_data.columns = ["mean", "lower", "upper"]
                    # If more than 3, keep default column names
                except Exception:
                    pass
            elif isinstance(forecast_data, dict):
                # Handle dict format (single sample forecast)
                try:
                    forecast_data = pd.DataFrame.from_dict(forecast_data, orient='index', columns=['price'])
                except Exception:
                    pass
    
    try:
        et_offset = _get_est_offset()
    except Exception:
        et_offset = 0

    cd = []
    for c in candles:
        t = _convert_time(c["datetime"], et_offset)
        cd.append({
            "time": t, "open": float(c["open"]),
            "high": float(c["high"]), "low": float(c["low"]),
            "close": float(c["close"]),
        })
    cd.sort(key=lambda x: x["time"])
    seen = set()
    deduped = []
    for c in cd:
        if c["time"] not in seen:
            seen.add(c["time"])
            deduped.append(c)
    cd = deduped

    closes = [c["close"] for c in cd]
    opens = [c["open"] for c in cd]
    highs = [c["high"] for c in cd]
    lows = [c["low"] for c in cd]

    series_list = []
    andean_series = None
    volume_series = None
    vp_vols = None

    candlestick_options = {
        "upColor": "#00cc96", "downColor": "#ef553b",
        "borderUpColor": "#00cc96", "borderDownColor": "#ef553b",
        "wickUpColor": "#00cc96", "wickDownColor": "#ef553b",
    }
    if last_close is not None:
        candlestick_options.update({
            "priceLineVisible": True,
            "priceLineColor": "#ffeb3b",
            "priceLineStyle": 2,
            "priceLineWidth": 1,
            "priceLineSource": 1,
        })

    series_list.append({
        "type": "Candlestick", "key": "candlestick", "data": cd,
        "options": candlestick_options,
    })

    for _key, _level, _color, _title in (
        ("call_wall", call_wall, "#ef553b", "Resistance"),
        ("put_wall", put_wall, "#00cc96", "Support"),
    ):
        if _level is None:
            continue
        series_list.append({
            "type": "Line", "key": _key, "flat": 1,
            "data": _flat_wall_data(_level, cd),
            "options": {"color": _color, "lineWidth": 1, "lineStyle": 2, "title": _title},
        })

    if indicators:
        vol_map = buy_map = sell_map = None
        for name in indicators:
            cfg = INDICATORS.get(name)
            if cfg is None:
                continue
            if name in ("Volume", "Volume Profile", "VWAP"):
                if vol_map is None:
                    vol_map, buy_map, sell_map = _build_volume_maps(candles, et_offset)
            if name == "Volume":
                buy_vol = []
                sell_vol = []
                for c in cd:
                    vol = vol_map.get(c["time"], 0)
                    bv, sv = _bar_volume_split(c, vol, buy_map, sell_map)
                    buy_vol.append({"time": c["time"], "value": bv, "color": "#26a69a"})
                    sell_vol.append({"time": c["time"], "value": sv, "color": "#ef5350"})
                volume_series = [
                    {"type": "Histogram", "key": "buy_vol", "data": buy_vol, "options": {"color": "#26a69a", "priceFormat": {"type": "volume"}, "priceScaleId": "volume", "lastValueVisible": False}},
                    {"type": "Histogram", "key": "sell_vol", "data": sell_vol, "options": {"color": "#ef5350", "priceFormat": {"type": "volume"}, "priceScaleId": "volume", "lastValueVisible": False}},
                ]
                continue
            if name == "Andean Squeeze":
                osc, signal = _andean_oscillator(opens, closes, cfg["length"], cfg["sigLength"])
                _oscd = []
                for i in range(len(cd)):
                    o = osc[i]
                    s = signal[i]
                    if o > 0 and o > s:
                        clr = "#00bcd4"
                    elif o > 0 and o < s:
                        clr = "#0d47a1"
                    elif o < 0 and o < s:
                        clr = "#ef5350"
                    else:
                        clr = "#ffa726"
                    _oscd.append({"time": cd[i]["time"], "value": o, "color": clr})
                sqzRed, sqzBlack, sqzOrange = _squeeze_detector(closes, highs, lows)
                # _squeeze_detector returns empty lists until sqzLength (20)
                # bars exist; indexing them for a short history raised IndexError
                # and broke the whole chart on the first ticks of a stream.
                _nSqz = min(len(cd), len(sqzRed), len(sqzBlack), len(sqzOrange))
                # Squeeze states are rendered as round dots sitting on the
                # Andean zero line (markers on the andean_zero series) instead
                # of square histogram stubs. The three states are mutually
                # exclusive per bar, so one dot per bar at most.
                _sqzStateColor = {"red": "#ef5350", "black": "#000000", "orange": "#ff9800"}
                sqz_markers = []
                for i in range(_nSqz):
                    for _sq in (sqzRed, sqzBlack, sqzOrange):
                        _st = (_sq[i] or {}).get("state") if _sq[i] else None
                        if _st:
                            sqz_markers.append({
                                "time": cd[i]["time"],
                                "position": "inBar",
                                "shape": "circle",
                                "color": _sqzStateColor.get(_st, "#ff9800"),
                                "size": 0.3,
                            })
                            break
                andean_series = [
                    {"type": "Histogram", "key": "andean_osc", "data": _oscd, "options": {"priceScaleId": "osc", "priceLineVisible": False, "lastValueVisible": False}},
                    # Signal line with slope-aware per-point coloring (same
                    # mechanism as EMA 200): green while the signal is rising,
                    # red otherwise. The first bar has no
                    # previous value to compare against.
                    {"type": "Line", "key": "andean_signal", "data": [
                        {
                            "time": cd[i]["time"],
                            "value": signal[i],
                            "color": "#26a69a" if (i > 0 and signal[i] > signal[i - 1]) else "#ef5350",
                        }
                        for i in range(len(cd))
                    ], "options": {"color": "#ef5350", "lineWidth": 2, "priceScaleId": "osc", "priceLineVisible": False, "lastValueVisible": False}},
                    {
                        "type": "Line", "key": "andean_zero",
                        "data": [{"time": cd[i]["time"], "value": 0} for i in range(len(cd))],
                        "options": {"color": "#808080", "lineWidth": 1, "lineStyle": 2, "priceScaleId": "osc", "priceLineVisible": False, "lastValueVisible": False, "crosshairMarkerVisible": False},
                        # Round squeeze dots on the zero line (circle markers).
                        "markers": sqz_markers,
                    },
                ]
                continue
            if name == "EMA 50":
                period = cfg.get("period", 50)
                if len(closes) < period:
                    continue
                ema50_vals = _ema(closes, period)
                offset = period - 1
                ema50_data = [{"time": cd[i]["time"], "value": ema50_vals[i - offset]} for i in range(offset, len(cd))]
                if ema50_data:
                    series_list.append({"type": "Line", "key": "ema50", "data": ema50_data, "options": {"color": cfg.get("color", "#ab63fa"), "lineWidth": cfg.get("lineWidth", 2), "lastValueVisible": False, "priceLineVisible": False}})
                continue
            if name == "Volume Profile":
                vp_vols = []
                for c in cd:
                    vol = vol_map.get(c["time"], 0)
                    if vol is None or vol != vol:
                        vol = 0
                    bv, sv = _bar_volume_split(c, vol, buy_map, sell_map)
                    vp_vols.append({"time": c["time"], "high": c["high"], "low": c["low"], "buy": float(bv), "sell": float(sv)})
                continue
            if name == "VWAP":
                vw_times = [c["time"] for c in cd]
                vw_highs = [c["high"] for c in cd]
                vw_lows = [c["low"] for c in cd]
                vw_closes = [c["close"] for c in cd]
                vw_vols = [vol_map.get(c["time"], 0) or 0 for c in cd]
                vw_vals = _anchored_vwap(vw_times, vw_highs, vw_lows, vw_closes, vw_vols)
                vw_data = [{"time": vw_times[i], "value": vw_vals[i]} for i in range(len(cd)) if vw_vals[i] is not None]
                if vw_data:
                    series_list.append({
                        "type": "Line", "key": "anchored_vwap",
                        "data": vw_data,
                        "options": {
                            "color": cfg.get("color", "#ff9800"),
                            "lineWidth": cfg.get("lineWidth", 2),
                            "lineStyle": 0,
                            "priceLineVisible": False,
                            "lastValueVisible": False,
                        },
                    })
                continue
            if name == "Trend Reversal":
                # ThinkScript UpDn Trend Reversal indicator: the UpDn line
                # follows the active trend (green up / red down) and arrows
                # mark confirmed trend flips (upSig below / dnSig above).
                res = calculate_updn(
                    pd.DataFrame({"high": highs, "low": lows, "close": closes}),
                    cfg.get("amplitude", 3),
                )
                updn_vals = res["UpDn"].to_numpy()
                trend_vals = res["trend"].to_numpy()
                up_sig_vals = res["upSig"].to_numpy()
                dn_sig_vals = res["dnSig"].to_numpy()
                tr_data = []
                tr_markers = []
                for i in range(len(cd)):
                    v = updn_vals[i]
                    trend = int(trend_vals[i])
                    if not pd.isna(v):
                        tr_data.append({
                            "time": cd[i]["time"],
                            "value": float(v),
                            "color": "#26a69a" if trend == 0 else "#ef5350",
                        })
                    if not pd.isna(up_sig_vals[i]):
                        tr_markers.append({
                            "time": cd[i]["time"],
                            "position": "belowBar",
                            "color": "#26a69a",
                            "shape": "arrowUp",
                        })
                    if not pd.isna(dn_sig_vals[i]):
                        tr_markers.append({
                            "time": cd[i]["time"],
                            "position": "aboveBar",
                            "color": "#ef5350",
                            "shape": "arrowDown",
                        })
                series_list.append({
                    "type": "Line",
                    "key": "trend_reversal",
                    "data": tr_data,
                    "options": {
                        "color": "#26a69a",
                        "lineWidth": cfg.get("lineWidth", 2),
                        "priceLineVisible": False,
                        "lastValueVisible": False,
                        "crosshairMarkerVisible": False,
                    },
                    "markers": tr_markers,
                })
                continue
            if name == "Pivot Signals":
                # Pivot Trend: WMA envelopes colored green when rising / red
                # when falling, and Buy/Sell arrow markers anchored to the
                # candlesticks.
                pv = calculate_pivot_trend(
                    pd.DataFrame({
                        "open": opens,
                        "high": highs,
                        "low": lows,
                        "close": closes,
                    }),
                    cfg.get("pivotLength", 2),
                    cfg.get("length", 50),
                )
                bull_wma_vals = pv["bullWMA"].to_numpy()
                bear_wma_vals = pv["bearWMA"].to_numpy()
                bull_color_vals = pv["bullWMA_color"].to_numpy()
                bear_color_vals = pv["bearWMA_color"].to_numpy()
                buy_sig_vals = pv["buySignal"].to_numpy()
                sell_sig_vals = pv["sellSignal"].to_numpy()
                bull_wma_data = []
                bear_wma_data = []
                pivot_markers = []
                for i in range(len(cd)):
                    t = cd[i]["time"]

                    bull_v = bull_wma_vals[i]
                    if not pd.isna(bull_v):
                        bull_wma_data.append({
                            "time": t,
                            "value": float(bull_v),
                            "color": "#26a69a" if bull_color_vals[i] == "GREEN" else "#ef5350",
                        })

                    bear_v = bear_wma_vals[i]
                    if not pd.isna(bear_v):
                        bear_wma_data.append({
                            "time": t,
                            "value": float(bear_v),
                            "color": "#26a69a" if bear_color_vals[i] == "GREEN" else "#ef5350",
                        })

                    if bool(buy_sig_vals[i]):
                        pivot_markers.append({
                            "time": t,
                            "position": "belowBar",
                            "color": "#26a69a",
                            "shape": "arrowUp",
                        })
                    if bool(sell_sig_vals[i]):
                        pivot_markers.append({
                            "time": t,
                            "position": "aboveBar",
                            "color": "#ef5350",
                            "shape": "arrowDown",
                        })

                if bull_wma_data:
                    series_list.append({
                        "type": "Line",
                        "key": "pivot_bull_wma",
                        "data": bull_wma_data,
                        "options": {
                            "color": "#26a69a",
                            "lineWidth": 2,
                            "priceLineVisible": False,
                            "lastValueVisible": False,
                            "crosshairMarkerVisible": False,
                        },
                    })
                if bear_wma_data:
                    series_list.append({
                        "type": "Line",
                        "key": "pivot_bear_wma",
                        "data": bear_wma_data,
                        "options": {
                            "color": "#ef5350",
                            "lineWidth": 2,
                            "priceLineVisible": False,
                            "lastValueVisible": False,
                            "crosshairMarkerVisible": False,
                        },
                    })
                for s in series_list:
                    if s.get("key") == "candlestick":
                        s["markers"] = list(s.get("markers") or []) + pivot_markers
                        break
                continue
            if name == "RSI":
                period = cfg.get("period", 14)
                if len(closes) < period:
                    continue
                import pandas_ta_classic as ta
                s = pd.Series(closes)
                rsi_series = ta.rsi(s, length=period)
                rsi_vals = rsi_series.dropna().tolist()
                offset = period - 1
                rsi_data = [{"time": cd[i]["time"], "value": rsi_vals[i - offset]} for i in range(offset, len(cd))]
                series_list.append({
                    "type": "Line",
                    "key": "rsi",
                    "data": rsi_data,
                    "options": {
                        "color": cfg.get("color", "#00C853"),
                        "lineWidth": cfg.get("lineWidth", 2),
                        "priceScaleId": "osc",
                        "lastValueVisible": False,
                        "priceLineVisible": False,
                    },
                })
                # Add RSI reference lines at 70 and 30
                series_list.append({
                    "type": "Line",
                    "key": "rsi_overbought",
                    "data": [{"time": cd[i]["time"], "value": 70} for i in range(offset, len(cd))],
                    "options": {
                        "color": "#ef5350",
                        "lineWidth": 1,
                        "lineStyle": 2,
                        "priceScaleId": "osc",
                        "lastValueVisible": False,
                        "priceLineVisible": False,
                    },
                })
                series_list.append({
                    "type": "Line",
                    "key": "rsi_oversold",
                    "data": [{"time": cd[i]["time"], "value": 30} for i in range(offset, len(cd))],
                    "options": {
                        "color": "#26a69a",
                        "lineWidth": 1,
                        "lineStyle": 2,
                        "priceScaleId": "osc",
                        "lastValueVisible": False,
                        "priceLineVisible": False,
                    },
                })
                continue
            if name == "ADX":
                length = cfg.get("length", 14)
                if len(closes) < length * 2:
                    continue
                import pandas_ta_classic as ta
                adx_df = ta.adx(
                    high=pd.Series(highs),
                    low=pd.Series(lows),
                    close=pd.Series(closes),
                    length=length,
                )
                if adx_df is None or adx_df.empty:
                    continue
                adx_col = f"ADX_{length}"
                if adx_col not in adx_df.columns:
                    adx_col = adx_df.columns[0]
                adx_vals = adx_df[adx_col].to_numpy()
                adx_data = [
                    {"time": cd[i]["time"], "value": float(adx_vals[i])}
                    for i in range(len(cd))
                    if not pd.isna(adx_vals[i])
                ]
                if adx_data:
                    series_list.append({
                        "type": "Line",
                        "key": "adx",
                        "data": adx_data,
                        "options": {
                            "color": cfg.get("color", "#FFD54F"),
                            "lineWidth": cfg.get("lineWidth", 2),
                            "priceScaleId": "osc",
                            "lastValueVisible": False,
                            "priceLineVisible": False,
                        },
                    })
                    # 25 is the common ADX trend-strength threshold.
                    series_list.append({
                        "type": "Line",
                        "key": "adx_threshold",
                        "data": [{"time": p["time"], "value": 25} for p in adx_data],
                        "options": {
                            "color": "#808080",
                            "lineWidth": 1,
                            "lineStyle": 2,
                            "priceScaleId": "osc",
                            "lastValueVisible": False,
                            "priceLineVisible": False,
                        },
                    })
                continue
            if name == "Supertrend":
                length = cfg.get("length", 10)
                multiplier = cfg.get("multiplier", 3.0)
                if len(highs) < length:
                    continue
                import pandas_ta_classic as ta
                st_df = ta.supertrend(high=pd.Series(highs), low=pd.Series(lows), close=pd.Series(closes), length=length, multiplier=multiplier)
                st_col = st_df.columns[0]
                dir_col = st_df.columns[1]
                st_vals = st_df[st_col].values
                dir_vals = st_df[dir_col].values
                st_data = []
                for i in range(len(cd)):
                    v = st_vals[i]
                    if pd.isna(v):
                        continue
                    d = dir_vals[i]
                    color = cfg.get("color", "#FFA500") if d > 0 else "#ef5350"
                    st_data.append({"time": cd[i]["time"], "value": float(v), "color": color})
                series_list.append({
                    "type": "Line",
                    "key": "supertrend",
                    "data": st_data,
                    "options": {
                        "color": cfg.get("color", "#FFA500"),
                        "lineWidth": cfg.get("lineWidth", 2),
                        "lastValueVisible": False,
                        "priceLineVisible": False,
                    },
                })
                continue
            period = cfg.get("period")
            if period is None: continue
            if len(closes) < period: continue
            vals = _ema(closes, period) if name.startswith("EMA") else _sma(closes, period)
            offset = period - 1
            if name == "EMA 200":
                # Rising EMA (current value above the previous one) renders
                # green, falling keeps the default #FF4D6D line color.
                ema_pts = []
                for i in range(offset, len(cd)):
                    vi = vals[i - offset]
                    prev = vals[i - offset - 1] if i > offset else None
                    color = "#26a69a" if (prev is not None and vi > prev) else cfg["color"]
                    ema_pts.append({"time": cd[i]["time"], "value": vi, "color": color})
                series_list.append({
                    "type": "Line", "key": "ma_EMA 200", "data": ema_pts,
                    # Default color only covers points without a per-point one.
                    # priceLineVisible must be off, otherwise lightweight-charts
                    # draws a dotted horizontal line at the series' last value
                    # across the whole chart (same as the EMA 50 branch below).
                    "options": {"color": cfg["color"], "lineWidth": cfg["lineWidth"], "lastValueVisible": False, "priceLineVisible": False},
                })
                continue
            if name in ("EMA 20", "SMA 50", "SMA 20"):
                opts = {"color": cfg["color"], "lineWidth": cfg["lineWidth"], "lastValueVisible": False, "priceLineVisible": False}
            else:
                opts = {"color": cfg["color"], "lineWidth": cfg["lineWidth"], "title": name}
            series_list.append({"type": "Line", "key": f"ma_{name}", "data": [{"time": cd[i]["time"], "value": vals[i - offset]} for i in range(offset, len(cd))], "options": opts})

    result = {"isDark": False, "series": series_list}
    if volume_series is not None:
        result["volume_series"] = volume_series
    if andean_series is not None:
        result["andean_series"] = andean_series
    if vp_vols is not None:
        result["vp_vols"] = vp_vols
    if forecast_data is not None:
        try:
            if forecast_type == "confidence":
                # Confidence band: expect a DataFrame with >= 2 columns.
                if isinstance(forecast_data, pd.DataFrame) and len(forecast_data.columns) >= 2:
                    lower_data = forecast_data.iloc[:, 0]
                    upper_data = forecast_data.iloc[:, 1]

                    if hasattr(lower_data, 'to_dict'):
                        lower_data = convert_series_to_dict(lower_data)
                    else:
                        lower_data = {k: float(v) for k, v in lower_data.items()}

                    if hasattr(upper_data, 'to_dict'):
                        upper_data = convert_series_to_dict(upper_data)
                    else:
                        upper_data = {k: float(v) for k, v in upper_data.items()}

                    # Convert timestamps to strings for JSON serialization
                    result["series"].append({
                        "type": "Line",
                        "key": "forecast_upper",
                        "data": [{"time": str(k) if hasattr(k, '__str__') else k, "value": float(v)} for k, v in upper_data.items()],
                        "options": {"color": forecast_color, "lineWidth": 1, "lineStyle": 3, "lastValueVisible": False, "priceLineVisible": False}
                    })
                    result["series"].append({
                        "type": "Line",
                        "key": "forecast_lower",
                        "data": [{"time": str(k) if hasattr(k, '__str__') else k, "value": float(v)} for k, v in lower_data.items()],
                        "options": {"color": forecast_color, "lineWidth": 1, "lineStyle": 3, "lastValueVisible": False, "priceLineVisible": False}
                    })
            else:
                # Mean forecast: single dict/Series, or a DataFrame's first column.
                if isinstance(forecast_data, pd.DataFrame):
                    if len(forecast_data.columns) > 0:
                        # Use convert_series_to_dict to properly convert timestamps to strings
                        forecast_data = convert_series_to_dict(forecast_data.iloc[:, 0])
                result["series"].append({
                    "type": "Line",
                    "key": "forecast_mean",
                    "data": [{"time": k, "value": float(v)} for k, v in forecast_data.items()],
                    "options": {"color": forecast_color, "lineWidth": 2, "lastValueVisible": False, "priceLineVisible": False}
                })
        except Exception:
            logger.exception("Error processing forecast data")
    return result


def render_chart_host():
    """Render the persistent chart host element (constant body).

    Must be called every fragment tick (including when there is no candle
    payload) so the host div always exists and the chart DOM survives.
    """
    st.html(get_host_html(), unsafe_allow_javascript=True, width="stretch")


def render_chart(candles, indicators=None, call_wall=None, put_wall=None, last_close=None, status=None, symbol="SPY", forecast_data=None, forecast_confidence=None, forecast_color="#00ff00", forecast_type="mean"):
    main_height = 420
    vol_height = 100 if (indicators and "Volume" in indicators) else 0
    osc_height = 100 if (indicators and "Andean Squeeze" in indicators) else 0

    init_data = build_init_data(candles, indicators, call_wall, put_wall, last_close=last_close, forecast_data=forecast_data, forecast_confidence=forecast_confidence, forecast_color=forecast_color, forecast_type=forecast_type)

    if status:
        init_data["status"] = status
    init_data["symbol"] = symbol
    init_data["heights"] = {
        "main": main_height, "vol": vol_height, "osc": osc_height,
    }
    init_data["theme"] = {"bg": "#ffffff", "text": "#1e293b", "grid": "#e9eef3"}

    # Dispatch the current data. The host element is rendered by
    # render_chart_host() (called every tick, unconditional). This element's
    # body changes every tick, so its script re-executes and the host
    # dispatcher either rebuilds (structure changed) or updates just the last
    # bar of each series.
    payload_js = json.dumps(init_data).replace("<", "\\u003c")
    # Cache the payload on window BEFORE dispatching: if the payload element
    # executes before the host script (or the library is still loading), the
    # host's watchdog can rebuild from the cached payload later.
    payload_html = (
        '<script>window.__cw_last_init_' + _ROOT_ID + ' = ' + payload_js + ';'
        'window.__cw_tick_' + _ROOT_ID
        + ' && window.__cw_tick_' + _ROOT_ID + '(window.__cw_last_init_' + _ROOT_ID + ');</script>'
    )
    st.html(payload_html, unsafe_allow_javascript=True, width="stretch")
    return init_data


_HOST_JS_CACHE: str | None = None


def get_host_html() -> str:
    """Constant host HTML: vendored LWC script tag + container div + chart code."""
    global _HOST_JS_CACHE
    if _HOST_JS_CACHE is None:
        _ensure_static_lib()
        _HOST_JS_CACHE = (
            '<script src="' + _STATIC_LIB_URL + '"></script>'
            '<div id="' + _ROOT_ID + '" style="width:100%;position:relative;"></div>'
            '<script>' + build_host_js(_ROOT_ID) + '</script>'
        )
    return _HOST_JS_CACHE
