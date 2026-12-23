"""Dashboard: eine Handy-taugliche Webseite mit Kontostand, Positionen, Trades,
Kontoverlauf und Blockchain-Nachweisen, dazu ein Reiter "Chart" mit Kerzen je Coin
und den Ein- und Ausstiegen des Bots. Ohne externe Bibliotheken.

python -m tradingbot dashboard   startet einen kleinen Webserver (Standard Port 8080).
Mit DASHBOARD_PASSWORD (Umgebungsvariable) ist die Seite passwortgeschützt.
"""

from __future__ import annotations

import time
from http.cookies import SimpleCookie
import hmac
import html
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlparse
from pathlib import Path

import pandas as pd

from tradingbot.paper import PaperAccount
from tradingbot.storage import CandleStore
from tradingbot.indicators import efficiency_ratio, ema
from tradingbot.strategy import LONG, StrategyParams, allowed_sides, uses_trend_ema, with_btc


def _fmt_time(ts: int) -> str:
    return datetime.fromtimestamp(int(ts), timezone.utc).strftime("%d.%m. %H:%M")


def _money(v: float) -> str:
    return f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _price(v: float) -> str:
    """Kurs fürs Chart: große Kurse ohne Nachkommastellen, damit die Achse schmal bleibt."""
    return _money(v)[:-3] if abs(v) >= 1000 else _money(v)


def equity_svg(points: list[tuple[int, float]], width: int = 640, height: int = 180) -> str:
    """Kontoverlauf als Inline-SVG-Linie."""
    if len(points) < 2:
        return '<p class="muted">Der Verlauf erscheint nach den ersten abgeschlossenen Trades.</p>'
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    x0, x1 = min(xs), max(xs) or 1
    y0, y1 = min(ys), max(ys)
    pad = (y1 - y0) * 0.1 or 1.0
    y0, y1 = y0 - pad, y1 + pad

    def sx(x):
        return 8 + (x - x0) / ((x1 - x0) or 1) * (width - 16)

    def sy(y):
        return 8 + (1 - (y - y0) / (y1 - y0)) * (height - 16)

    path = " ".join(f"{'M' if i == 0 else 'L'}{sx(x):.1f},{sy(y):.1f}" for i, (x, y) in enumerate(points))
    base = sy(points[0][1])
    area = f"{path} L{sx(points[-1][0]):.1f},{height - 8} L{sx(points[0][0]):.1f},{height - 8} Z"
    return (
        f'<svg viewBox="0 0 {width} {height}" class="chart" role="img" aria-label="Kontoverlauf">'
        '<defs><linearGradient id="eqfill" x1="0" y1="0" x2="0" y2="1">'
        '<stop offset="0" stop-color="var(--accent)" stop-opacity=".28"/>'
        '<stop offset="1" stop-color="var(--accent)" stop-opacity="0"/></linearGradient>'
        '<linearGradient id="eqline" x1="0" y1="0" x2="1" y2="0">'
        '<stop offset="0" stop-color="var(--accent)"/><stop offset="1" stop-color="var(--accent2)"/></linearGradient></defs>'
        f'<path d="{area}" fill="url(#eqfill)"/>'
        f'<line x1="8" x2="{width - 8}" y1="{base:.1f}" y2="{base:.1f}" class="baseline"/>'
        f'<path d="{path}" class="line"/>'
        f'<circle cx="{sx(points[-1][0]):.1f}" cy="{sy(points[-1][1]):.1f}" r="4" class="dot"/></svg>'
    )


TIMEFRAME_SECONDS = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "4h": 14400, "1d": 86400}
RANGES = {"6h": ("6 Std", 6 * 3600), "1d": ("1 Tag", 86400), "1w": ("1 Woche", 7 * 86400),
          "1m": ("1 Monat", 30 * 86400), "3m": ("3 Monate", 91 * 86400), "all": ("Alles", None)}
REASONS = {"stop": "Stop", "signal": "Gegensignal", "target": "Gewinnziel"}

_CSS = """
:root { --bg:#f4f6fb; --card:rgba(255,255,255,.74); --solid:#fff; --text:#0f172a; --muted:#64748b; --line:rgba(15,23,42,.08);
  --up:#059669; --down:#e11d48; --accent:#4f46e5; --accent2:#06b6d4; --glow:rgba(79,70,229,.18); --ema:#d97706; --ema2:#7c3aed;
  --shadow:0 1px 2px rgba(15,23,42,.04), 0 10px 30px -12px rgba(15,23,42,.12); color-scheme:light;
  --edge:rgba(255,255,255,.9); --glass:rgba(255,255,255,.6); --dots:rgba(15,23,42,.07); --hover:rgba(15,23,42,.04); --base:rgba(15,23,42,.18);
  --blob1:rgba(99,102,241,.16); --blob2:rgba(6,182,212,.14); --blob3:rgba(168,85,247,.10); }
:root[data-theme="dark"] { --bg:#070b14; --card:rgba(17,24,39,.62); --solid:#0b1220; --text:#e5e9f2; --muted:#8b97ad; --line:rgba(148,163,184,.14);
  --up:#34d399; --down:#fb7185; --accent:#818cf8; --accent2:#22d3ee; --glow:rgba(129,140,248,.35); --ema:#fbbf24; --ema2:#c084fc;
  --shadow:0 1px 2px rgba(0,0,0,.4), 0 12px 32px -12px rgba(0,0,0,.6); color-scheme:dark;
  --edge:rgba(148,163,184,.10); --glass:rgba(17,24,39,.55); --dots:rgba(148,163,184,.10); --hover:rgba(148,163,184,.08); --base:rgba(148,163,184,.3);
  --blob1:rgba(99,102,241,.22); --blob2:rgba(6,182,212,.16); --blob3:rgba(168,85,247,.14); }
* { box-sizing:border-box; -webkit-tap-highlight-color:transparent }
html { background:var(--bg) }
body { margin:0; min-height:100vh; color:var(--text); background:var(--bg);
  font:15px/1.5 "Inter",-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; font-feature-settings:"tnum" 1, "cv11" 1; }
body::before { content:""; position:fixed; inset:0; z-index:-2; pointer-events:none;
  background:radial-gradient(900px 520px at 8% -8%, var(--blob1), transparent 60%),
             radial-gradient(760px 480px at 100% 0%, var(--blob2), transparent 60%),
             radial-gradient(700px 600px at 50% 110%, var(--blob3), transparent 60%); }
body::after { content:""; position:fixed; inset:0; z-index:-1; pointer-events:none; opacity:.55;
  background-image:radial-gradient(var(--dots) 1px, transparent 1px); background-size:22px 22px;
  -webkit-mask-image:linear-gradient(180deg,#000,transparent 70%); mask-image:linear-gradient(180deg,#000,transparent 70%); }
main { max-width:820px; margin:0 auto; padding:18px 16px 8px }
header.top { display:flex; align-items:center; gap:12px; margin:4px 0 14px }
header.top > div:nth-child(2) { flex:1; min-width:0 }
.logo { width:38px; height:38px; border-radius:11px; flex:none; display:grid; place-items:center;
  background:linear-gradient(135deg,var(--accent),var(--accent2)); box-shadow:0 6px 18px -4px var(--glow) }
.logo svg { width:20px; height:20px; stroke:#fff; fill:none; stroke-width:2.2; stroke-linecap:round; stroke-linejoin:round }
h1 { font-size:19px; letter-spacing:-.01em; margin:0; line-height:1.2 }
.sub { color:var(--muted); font-size:12.5px; display:flex; align-items:center; gap:6px }
.pulse { flex:none; width:7px; height:7px; border-radius:50%; background:var(--up); box-shadow:0 0 0 0 rgba(5,150,105,.5); animation:pulse 2s infinite }
@keyframes pulse { 70% { box-shadow:0 0 0 7px rgba(5,150,105,0) } 100% { box-shadow:0 0 0 0 rgba(5,150,105,0) } }
h2 { font-size:11.5px; margin:0 0 12px; color:var(--muted); font-weight:650; text-transform:uppercase; letter-spacing:.08em;
  display:flex; align-items:center; gap:8px }
h2::before { content:""; width:6px; height:6px; border-radius:2px; background:linear-gradient(135deg,var(--accent),var(--accent2)) }
h2 a { text-transform:none; letter-spacing:0; font-weight:600 }
.card { position:relative; background:var(--card); -webkit-backdrop-filter:blur(16px) saturate(160%); backdrop-filter:blur(16px) saturate(160%);
  border:1px solid var(--edge); outline:1px solid var(--line); outline-offset:-1px; border-radius:18px; padding:16px;
  margin-bottom:14px; overflow-x:auto; box-shadow:var(--shadow); transition:transform .25s ease, box-shadow .25s ease;
  animation:rise .5s cubic-bezier(.2,.7,.2,1) both }
@media (hover:hover) { .card:hover { transform:translateY(-2px); box-shadow:0 1px 2px rgba(15,23,42,.04), 0 18px 40px -16px rgba(79,70,229,.25) } }
@keyframes rise { from { opacity:0; transform:translateY(8px) } to { opacity:1; transform:none } }
main > :nth-child(3) { animation-delay:.03s } main > :nth-child(4) { animation-delay:.06s } main > :nth-child(5) { animation-delay:.09s }
main > :nth-child(6) { animation-delay:.12s } main > :nth-child(7) { animation-delay:.15s } main > :nth-child(8) { animation-delay:.18s }
.kpis { display:grid; grid-template-columns:repeat(4,1fr); gap:14px }
.kpis .kpi:first-child { grid-column:1 / -1 }
.kpis .kpi:first-child .v { font-size:34px; letter-spacing:-.02em; background:linear-gradient(90deg,var(--text),var(--accent));
  -webkit-background-clip:text; background-clip:text; color:transparent }
@media (max-width:560px) { .kpis { grid-template-columns:repeat(2,1fr) } }
.kpi .v { font-size:20px; font-weight:700; letter-spacing:-.01em } .kpi .l { color:var(--muted); font-size:12.5px }
.kpis .kpi .v.up { color:var(--up) } .kpis .kpi .v.down { color:var(--down) }
table { width:100%; border-collapse:collapse; font-size:13.5px }
td,th { padding:9px 6px; border-bottom:1px solid var(--line); text-align:left; white-space:nowrap }
th { color:var(--muted); font-weight:600; font-size:11.5px; text-transform:uppercase; letter-spacing:.05em }
tr:last-child td { border-bottom:0 }
tbody tr, table tr { transition:background .15s } table tr:hover td { background:var(--hover) }
.up { color:var(--up) } .down { color:var(--down) } .muted { color:var(--muted) } .mono { font-family:ui-monospace,"SF Mono",Menlo,monospace }
.chart { width:100%; height:auto; display:block } .line { fill:none; stroke:url(#eqline); stroke-width:2.5; stroke-linejoin:round; stroke-linecap:round }
.dot { fill:var(--solid); stroke:var(--accent); stroke-width:2.5 } .baseline { stroke:var(--base); stroke-dasharray:3 5 }
a { color:var(--accent); text-decoration:none; font-weight:550 } a:hover { text-decoration:underline }
footer { color:var(--muted); font-size:12px; text-align:center; margin:10px 0 28px }
a, button { position:relative; overflow:hidden; transition:transform .12s ease, background .2s, color .2s, box-shadow .2s }
a:active { transform:scale(.96) }
.ripple { position:absolute; border-radius:50%; pointer-events:none; background:currentColor; opacity:.22; transform:scale(0); animation:ripple .55s ease-out forwards }
@keyframes ripple { to { transform:scale(2.6); opacity:0 } }
nav.menu { position:fixed; z-index:40; left:12px; right:12px; bottom:calc(10px + env(safe-area-inset-bottom)); display:grid;
  grid-auto-flow:column; grid-auto-columns:1fr; gap:4px; padding:6px; border-radius:20px; background:var(--glass);
  -webkit-backdrop-filter:blur(18px) saturate(160%); backdrop-filter:blur(18px) saturate(160%);
  outline:1px solid var(--line); outline-offset:-1px; box-shadow:0 12px 32px -10px rgba(15,23,42,.28) }
nav.menu .menu-brand { display:none }
nav.menu a { display:flex; flex-direction:column; align-items:center; gap:2px; padding:7px 4px 6px; border-radius:14px;
  color:var(--muted); font-size:11.5px; font-weight:600; text-decoration:none }
nav.menu a svg { width:22px; height:22px; fill:none; stroke:currentColor; stroke-width:1.9; stroke-linecap:round; stroke-linejoin:round }
nav.menu a.on { color:#fff; background:linear-gradient(135deg,var(--accent),var(--accent2)); box-shadow:0 6px 16px -6px var(--glow) }
nav.menu a:not(.on):hover { color:var(--text); background:var(--hover); text-decoration:none }
nav.menu a.out:hover { color:var(--down) }
.wchip { flex:none; height:40px; display:flex; align-items:center; gap:8px; padding:0 14px 0 12px; border-radius:12px; border:0; cursor:pointer;
  font:inherit; font-size:13.5px; font-weight:650; color:#fff; background:linear-gradient(135deg,var(--accent),var(--accent2));
  box-shadow:0 6px 16px -6px var(--glow) }
.wchip svg { width:18px; height:18px; fill:none; stroke:currentColor; stroke-width:1.9; stroke-linecap:round; stroke-linejoin:round }
.wchip .dot { display:none; width:8px; height:8px; border-radius:50%; background:var(--up); box-shadow:0 0 0 3px rgba(16,185,129,.18) }
.wchip.on { color:var(--text); background:var(--glass); -webkit-backdrop-filter:blur(12px); backdrop-filter:blur(12px);
  outline:1px solid var(--line); outline-offset:-1px; box-shadow:var(--shadow); font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:12.5px }
.wchip.on .dot { display:block } .wchip.on svg { display:none }
.wchip:active { transform:scale(.95) }
.wchip .short { display:none }
.l-head { display:flex; gap:10px; align-items:center; flex-wrap:wrap; margin:0 0 10px }
.l-pill { font-size:12px; font-weight:700; padding:4px 10px; border-radius:999px; background:var(--glass); outline:1px solid var(--line); color:var(--muted) }
.l-pill.on { color:#fff; outline:0; background:linear-gradient(135deg,#10b981,#06b6d4) }
.l-steps { margin:0; padding-left:20px; line-height:2.2 } .l-steps li.done::marker { color:var(--up) }
.btn-sm { padding:6px 12px !important; font-size:13px !important }
.btn-ghost { background:var(--glass) !important; color:var(--text) !important; outline:1px solid var(--line) }
.btn-danger { background:linear-gradient(135deg,#ef4444,#f97316) !important }
.btn[disabled] { opacity:.45; cursor:not-allowed }
.wkpis { position:relative }
.wbal { position:absolute; top:14px; right:14px; min-width:150px; padding:10px 12px; border-radius:14px; text-align:right;
  background:linear-gradient(135deg,rgba(79,70,229,.10),rgba(6,182,212,.10)); outline:1px solid var(--line); outline-offset:-1px }
.wbal .wb-l { font-size:10.5px; font-weight:700; letter-spacing:.06em; text-transform:uppercase; color:var(--muted) }
.wbal .wb-v { font-size:17px; font-weight:750; margin:2px 0 4px; background:linear-gradient(90deg,var(--accent),var(--accent2));
  -webkit-background-clip:text; background-clip:text; color:transparent }
.wbal .wb-d { display:flex; gap:8px; justify-content:flex-end; font-size:10.5px; color:var(--muted) } .wbal .wb-d b { color:var(--text); font-weight:650 }
@media (max-width:560px) { .wbal { position:static; grid-column:1 / -1; text-align:left; margin-top:-4px } .wbal .wb-d { justify-content:flex-start } }
.seg { display:grid; grid-template-columns:1fr 1fr; gap:4px; padding:4px; border-radius:14px; background:var(--glass);
  outline:1px solid var(--line); outline-offset:-1px; box-shadow:var(--shadow) }
.seg button { font:inherit; font-size:15px; font-weight:650; padding:11px 10px; border:0; border-radius:10px; cursor:pointer;
  color:var(--muted); background:transparent }
.seg button small { font-size:11px; font-weight:600; opacity:.75; margin-left:3px }
.seg button.on { color:#fff; background:linear-gradient(135deg,var(--accent),var(--accent2)); box-shadow:0 6px 16px -6px var(--glow) }
.seg button:not(.on):hover { color:var(--text); background:var(--hover) }
.seg-sm button { font-size:14px; padding:9px 10px }
.w-sub { font-size:12px; font-weight:700; letter-spacing:.06em; text-transform:uppercase; color:var(--muted); margin:22px 0 8px;
  padding-top:16px; border-top:1px solid var(--line) }
.wmenu .wm-row { display:grid; grid-template-columns:1fr 1fr; gap:8px }
.wmenu { position:fixed; z-index:60; width:250px; max-width:calc(100vw - 16px); padding:12px; border-radius:16px; display:grid; gap:8px;
  background:rgba(255,255,255,.97); -webkit-backdrop-filter:blur(18px) saturate(160%); backdrop-filter:blur(18px) saturate(160%);
  outline:1px solid var(--line); outline-offset:-1px; box-shadow:0 18px 40px -12px rgba(15,23,42,.35); animation:pop .16s ease-out; font-size:13.5px }
:root[data-theme="dark"] .wmenu { background:rgba(15,21,36,.97) }
.wmenu .wm-addr { display:flex; align-items:center; gap:8px; font-weight:650 }
.wmenu .dot { width:8px; height:8px; border-radius:50%; background:var(--up); box-shadow:0 0 0 3px rgba(16,185,129,.18) }
.wmenu .wm-full { font-size:11.5px; color:var(--muted); word-break:break-all }
.wmenu a, .wmenu button { display:block; text-align:center; padding:10px; border-radius:11px; font:inherit; font-weight:650; text-decoration:none; cursor:pointer }
.wmenu a, .wmenu .wm-ref { color:var(--text); background:var(--hover); border:0 }
.wmenu .wm-off { border:0; color:#fff; background:var(--down) }
@media (max-width:560px) { .wchip { padding:0 11px; gap:6px } .wchip.on { font-size:12px } .wchip:not(.on) .long { display:none } .wchip:not(.on) .short { display:inline } }
main { padding-bottom:100px }
@media (min-width:1000px) {
  nav.menu { left:18px; right:auto; top:18px; bottom:18px; width:216px; display:flex; flex-direction:column; gap:4px; padding:14px 10px }
  nav.menu .menu-brand { display:flex; align-items:center; gap:10px; padding:4px 8px 18px; font-size:15px }
  nav.menu .menu-brand .logo { width:32px; height:32px; border-radius:9px }
  nav.menu .menu-brand .logo svg { width:17px; height:17px }
  nav.menu a { flex-direction:row; gap:12px; padding:11px 14px; font-size:14.5px }
  nav.menu a svg { width:20px; height:20px }
  nav.menu a.out { margin-top:auto }
  body { padding-left:236px } main { padding-bottom:8px }
}
.btn { font:inherit; font-weight:650; font-size:15px; padding:11px 20px; border:0; border-radius:12px; color:#fff; cursor:pointer;
  background:linear-gradient(135deg,var(--accent),var(--accent2)); box-shadow:0 6px 16px -6px var(--glow) }
.btn:active { transform:scale(.97) }
.w-form { display:grid; gap:12px; max-width:440px } .w-form label { display:grid; gap:6px; font-size:13.5px; font-weight:600 }
.w-form input, .w-form select { font:inherit; font-size:16px; font-weight:500; padding:11px 13px; border-radius:12px; border:0; outline:1px solid var(--line);
  background:var(--glass); color:var(--text); width:100% } .w-form input:focus, .w-form select:focus { outline:2px solid var(--accent) }
.w-msg { margin:10px 0 0; font-weight:600; font-size:13.5px } .w-msg:empty { display:none }
ol.steps { margin:0; padding-left:20px; line-height:1.65 } ol.steps li { margin-bottom:6px }
[hidden] { display:none !important }
nav.tabs, .pills { display:flex; gap:4px; flex-wrap:wrap; margin-bottom:14px }
nav.tabs { padding:4px; border-radius:14px; background:var(--glass); -webkit-backdrop-filter:blur(12px); backdrop-filter:blur(12px);
  outline:1px solid var(--line); outline-offset:-1px; box-shadow:var(--shadow); width:max-content; max-width:100% }
nav.tabs a { padding:8px 16px; border-radius:10px; color:var(--muted); font-weight:600; font-size:14px; text-decoration:none }
nav.tabs a.on { color:#fff; background:linear-gradient(135deg,var(--accent),var(--accent2)); box-shadow:0 6px 16px -6px var(--glow) }
nav.tabs a:not(.on):hover { color:var(--text); background:var(--hover) }
nav.bots { margin:0 }
nav.bots a { padding:7px 16px; font-size:14px }
@media (max-width:480px) { header.top { flex-wrap:wrap } nav.bots { margin:4px 0 0; width:100%; order:5 } nav.bots a { flex:1; text-align:center } }
.pills a { padding:6px 13px; border-radius:999px; background:var(--card); color:var(--text); text-decoration:none; font-size:13.5px;
  outline:1px solid var(--line); outline-offset:-1px; font-weight:550 }
.pills a.on { color:#fff; background:linear-gradient(135deg,var(--accent),var(--accent2)); outline-color:transparent }
.pills.small a { padding:4px 10px; font-size:12.5px }
svg.candles text { fill:var(--muted); font-size:15px }
svg.candles .grid { stroke:var(--line) }
svg.candles .c-up { fill:var(--up); stroke:var(--up) } svg.candles .c-down { fill:var(--down); stroke:var(--down) }
svg.candles .stop { stroke:var(--down); stroke-dasharray:5 4; stroke-width:1.5 }
svg.candles .price { stroke:var(--accent); stroke-dasharray:2 3; stroke-width:1.2 }
svg.candles text.price-l { fill:var(--accent); font-weight:600 } svg.candles text.stop-l { fill:var(--down); font-weight:600 }
svg.candles .trade-up { stroke:var(--up); stroke-width:1.5; stroke-dasharray:3 3 } svg.candles .trade-down { stroke:var(--down); stroke-width:1.5; stroke-dasharray:3 3 }
svg.candles .m-long { fill:var(--up); stroke:var(--solid); stroke-width:1 } svg.candles .m-short { fill:var(--down); stroke:var(--solid); stroke-width:1 }
svg.candles .entry { stroke:var(--text); stroke-dasharray:6 3; stroke-width:1; opacity:.6 } svg.candles text.entry-l { fill:var(--text); font-weight:600 }
.live { display:inline-block; padding:1px 8px; border-radius:999px; background:linear-gradient(135deg,var(--accent),var(--accent2)); color:#fff; font-size:12px; font-weight:650; margin-right:6px }
tr.hl td { background:rgba(79,70,229,.08) }
svg.candles .m-exit { fill:var(--solid); stroke:var(--text); stroke-width:2 }
svg.candles .ema { fill:none; stroke:var(--ema); stroke-width:2; stroke-linejoin:round } svg.candles text.ema-l { fill:var(--ema); font-weight:600 }
svg.candles .ema.btc { stroke:var(--ema2); stroke-dasharray:6 3 } svg.candles text.ema-l.btc { fill:var(--ema2) }
svg.candles .z-long { fill:var(--up); opacity:.75 } svg.candles .z-short { fill:var(--down); opacity:.75 }
.legend .ema { color:var(--ema); font-weight:700 } .legend .ema2 { color:var(--ema2); font-weight:700 }
.zone { display:inline-block; width:14px; height:6px; border-radius:2px; vertical-align:middle; opacity:.75 }
.zone.long { background:var(--up) } .zone.short { background:var(--down) }
table.sides td.ok { color:var(--up); font-weight:700 } table.sides td.no { color:var(--muted) } table.sides td:last-child { white-space:normal; font-size:12.5px; min-width:120px }
.legend { color:var(--muted); font-size:12.5px; margin-top:8px } .legend b.up, .legend b.down { font-weight:700 }
.lbtn { font:inherit; font-size:13px; font-weight:600; padding:6px 12px; border:0; border-radius:10px; color:#fff; cursor:pointer;
  background:linear-gradient(90deg,#4f46e5,#06b6d4); margin:6px 4px 0 0 }
.lbtn.ghost { background:transparent; color:var(--text); outline:1px solid var(--line); padding:3px 10px; margin:0 }
.lprop { margin:10px 0 4px; padding:10px 12px; border-radius:12px; outline:1px solid var(--line); background:var(--glass) }
.periods { display:grid; grid-template-columns:repeat(5,1fr); gap:8px; margin-bottom:14px; animation:rise .5s .05s both }
.periods a { display:block; text-align:center; padding:10px 4px; border-radius:14px; background:var(--card);
  -webkit-backdrop-filter:blur(12px); backdrop-filter:blur(12px); outline:1px solid var(--line); outline-offset:-1px;
  color:var(--text); text-decoration:none; box-shadow:var(--shadow) }
.periods a .l { font-size:11.5px; color:var(--muted); font-weight:600 } .periods a .v { font-size:14.5px; font-weight:700 }
.periods a.on { outline:2px solid var(--accent); outline-offset:-2px; box-shadow:0 8px 22px -10px var(--glow) }
svg.bars text { fill:var(--muted); font-size:16px } .chart.bars { max-width:560px; margin:0 auto } svg.bars .grid { stroke:var(--line) }
svg.bars .b-up { fill:var(--up) } svg.bars .b-down { fill:var(--down) } svg.bars rect { rx:3px }
.stats { display:grid; grid-template-columns:repeat(4,1fr); gap:10px; margin-top:12px }
@media (max-width:560px) { .stats { grid-template-columns:repeat(2,1fr) } }
.stats > div { padding:10px 12px; border-radius:12px; background:var(--glass); outline:1px solid var(--line); outline-offset:-1px }
.stats div .v { font-weight:700 } .stats div .l { color:var(--muted); font-size:11.5px }
.filters { display:flex; flex-direction:column; gap:8px; margin-bottom:14px } .filters .pills { margin:0 }
.filters .pills span { color:var(--muted); font-size:12px; font-weight:600; text-transform:uppercase; letter-spacing:.05em; align-self:center; min-width:70px }
code.mono { background:rgba(79,70,229,.07); padding:2px 6px; border-radius:6px; font-size:13px }
.theme { flex:none; width:40px; height:40px; border-radius:12px; border:0; cursor:pointer; display:grid; place-items:center; color:var(--text);
  background:var(--glass); -webkit-backdrop-filter:blur(12px); backdrop-filter:blur(12px); outline:1px solid var(--line); outline-offset:-1px; box-shadow:var(--shadow) }
.theme:active { transform:scale(.92) } .theme svg { width:19px; height:19px; fill:none; stroke:currentColor; stroke-width:2; stroke-linecap:round; stroke-linejoin:round }
.theme .moon { display:none } :root[data-theme="dark"] .theme .moon { display:block } :root[data-theme="dark"] .theme .sun { display:none }
body, .card, nav.tabs, .periods a, .pills a { transition:background-color .3s, color .3s, transform .25s ease, box-shadow .25s ease }
.hit { fill:transparent; cursor:pointer } .hit-g { cursor:pointer } .hit-g:hover line { stroke-width:2.5 }
svg.bars .hit:hover { fill:var(--hover) }
.tip { position:fixed; z-index:50; min-width:220px; max-width:min(320px, calc(100vw - 24px)); padding:12px 14px; border-radius:14px;
  background:rgba(255,255,255,.97); -webkit-backdrop-filter:blur(18px) saturate(160%); backdrop-filter:blur(18px) saturate(160%);
  outline:1px solid var(--line); outline-offset:-1px; box-shadow:0 18px 40px -12px rgba(15,23,42,.35); font-size:13px;
  animation:pop .16s ease-out; pointer-events:auto }
:root[data-theme="dark"] .tip { background:rgba(15,21,36,.97) }
@keyframes pop { from { opacity:0; transform:translateY(4px) scale(.97) } to { opacity:1; transform:none } }
.tip .th { font-weight:700; margin-bottom:6px; font-size:13.5px }
.tip .tr, .tip .tl { display:flex; justify-content:space-between; gap:14px; padding:2px 0 }
.tip .tr span { color:var(--muted) } .tip .tl { font-size:12.5px; border-top:1px solid var(--line); margin-top:4px; padding-top:5px }
.tip .tl + .tl { margin-top:0; border-top:0; padding-top:2px }
@media (prefers-reduced-motion:reduce) { *, *::before { animation:none !important; transition:none !important } }
"""


_LOGO = ('<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 17l5-6 4 4 8-9"/><path d="M15 6h5v5"/></svg>')

# Logo im Browser-Tab und auf dem Handy-Startbildschirm (Dateien in tradingbot/static)
_ICON_LINKS = ('<link rel="icon" href="/favicon.svg" type="image/svg+xml">'
               '<link rel="icon" href="/favicon.png" sizes="32x32" type="image/png">'
               '<link rel="apple-touch-icon" href="/apple-touch-icon.png">')
STATIC = {"favicon.svg": "image/svg+xml", "favicon.png": "image/png", "apple-touch-icon.png": "image/png"}


def static_file(path: str) -> tuple[bytes, str] | None:
    """Tab-Logo usw. (auch unter /echtgeld/... und ohne Anmeldung, wie Browser es erwarten)."""
    name = path.rsplit("/", 1)[-1]
    if name not in STATIC:
        return None
    return (Path(__file__).with_name("static") / name).read_bytes(), STATIC[name]


_SUN = ('<svg class="sun" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="4"/>'
        '<path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg>')
_LOGOUT = ('<a class="out" href="/logout" title="Abmelden">'
           '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/>'
           '<path d="M16 17l5-5-5-5"/><path d="M21 12H9"/></svg><span>Abmelden</span></a>')
_MOON = '<svg class="moon" viewBox="0 0 24 24" aria-hidden="true"><path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/></svg>'

_JS = """
document.addEventListener('pointerdown', function (e) {
  var a = e.target.closest('a, button'); if (!a) return;
  var r = a.getBoundingClientRect(), d = Math.max(r.width, r.height), s = document.createElement('span');
  s.className = 'ripple'; s.style.width = s.style.height = d + 'px';
  s.style.left = (e.clientX - r.left - d / 2) + 'px'; s.style.top = (e.clientY - r.top - d / 2) + 'px';
  a.appendChild(s); setTimeout(function () { s.remove(); }, 600);
});
var tipEl = null;
function closeTip() { if (tipEl) { tipEl.remove(); tipEl = null; } }
document.addEventListener('click', function (e) {
  var h = e.target.closest('[data-tip]');
  if (tipEl && tipEl.contains(e.target)) return;
  closeTip();
  if (!h) return;
  tipEl = document.createElement('div'); tipEl.className = 'tip'; tipEl.innerHTML = h.getAttribute('data-tip');
  document.body.appendChild(tipEl);
  var w = tipEl.offsetWidth, ht = tipEl.offsetHeight, x = e.clientX - w / 2, y = e.clientY - ht - 14;
  if (y < 8) y = e.clientY + 18;
  x = Math.max(8, Math.min(x, window.innerWidth - w - 8)); y = Math.min(y, window.innerHeight - ht - 8);
  tipEl.style.left = x + 'px'; tipEl.style.top = y + 'px';
});
window.addEventListener('scroll', closeTip, { passive: true });
function toggleTheme() {
  var d = document.documentElement, t = d.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
  d.setAttribute('data-theme', t);
  try { localStorage.setItem('theme', t); } catch (e) {}
  var m = document.querySelector('meta[name=theme-color]'); if (m) m.content = t === 'dark' ? '#070b14' : '#f4f6fb';
}
function hlAddr() { try { return localStorage.getItem('hl_addr'); } catch (e) { return null; } }
function chipShow() {
  var c = document.getElementById('wchip'), a = hlAddr();
  // Echtgeld-Ansicht zeigt Daten nur für die verbundene Wallet: Adresse als Cookie mitschicken
  var ck = (document.cookie.match(/(?:^|; )hl_addr=([^;]*)/) || [])[1] || '';
  if (ck !== (a || '').toLowerCase()) {
    document.cookie = 'hl_addr=' + (a || '').toLowerCase() + '; Path=/; Max-Age=' + (a ? 31536000 : 0) + '; SameSite=Lax; Secure';
    var once = null; try { once = sessionStorage.getItem('hl_rl'); sessionStorage.setItem('hl_rl', a || ''); } catch (e) {}
    if (document.body.hasAttribute('data-live') && once !== (a || '')) location.reload();  // nur einmal, falls Cookies gesperrt
  }
  if (!c) return;
  c.classList.toggle('on', !!a);
  var n = window.innerWidth < 560 ? 4 : 6;
  c.querySelector('.long').textContent = a ? a.slice(0, n) + '…' + a.slice(-4) : 'Wallet verbinden';
  c.title = a ? 'Verbunden: ' + a : 'Wallet verbinden';
}
function closeWmenu() { var m = document.getElementById('wmenu'); if (m) m.remove(); }
function walletRefresh() {
  closeWmenu(); if (typeof load === 'function' && document.getElementById('wallet')) load(); else location.reload();
}
function walletOff() {
  closeWmenu(); try { localStorage.removeItem('hl_addr'); } catch (e) {}
  if (window.ethereum) window.ethereum.request({ method: 'wallet_revokePermissions', params: [{ eth_accounts: {} }] }).catch(function () {});
  if (typeof disconnect === 'function' && document.getElementById('wallet')) disconnect(); else chipShow();
}
function walletMenu(c, a) {
  if (document.getElementById('wmenu')) { closeWmenu(); return; }
  var link = document.querySelector('nav.menu a[href$="wallet"]'), m = document.createElement('div'), r = c.getBoundingClientRect();
  m.id = 'wmenu'; m.className = 'wmenu';
  m.innerHTML = '<div class="wm-addr"><span class="dot"></span><span>Verbunden</span></div><div class="mono wm-full"></div>' +
    (document.getElementById('wallet') || !link ? '' : '<a href="' + link.href + '">Zur Wallet-Seite</a>') +
    '<div class="wm-row"><button type="button" class="wm-ref" onclick="walletRefresh()">Aktualisieren</button>' +
    '<button type="button" class="wm-off" onclick="walletOff()">Trennen</button></div>';
  m.querySelector('.wm-full').textContent = a;
  document.body.appendChild(m);
  m.style.top = (r.bottom + 8) + 'px'; m.style.right = Math.max(8, window.innerWidth - r.right) + 'px';
}
document.addEventListener('click', function (e) { if (!e.target.closest('#wmenu, #wchip')) closeWmenu(); });
window.addEventListener('scroll', closeWmenu, { passive: true });
function walletChip() {
  var onWallet = !!document.getElementById('wallet'), link = document.querySelector('nav.menu a[href$="wallet"]');
  if (hlAddr()) { walletMenu(document.getElementById('wchip'), hlAddr()); return; }
  if (onWallet) { connect(); return; }
  if (!window.ethereum) { if (link) location.href = link.href; return; }
  window.ethereum.request({ method: 'eth_requestAccounts' }).then(function (acc) {
    try { localStorage.setItem('hl_addr', acc[0]); } catch (e) {} chipShow();
  }).catch(function () {});
}
chipShow();
var autoReload = !document.body.hasAttribute('data-noreload');
setTimeout(function () { if (autoReload && document.visibilityState === 'visible') location.reload(); }, 60000);
document.addEventListener('visibilitychange', function () {
  if (autoReload && document.visibilityState === 'visible' && performance.now() > 60000) location.reload();
});
"""


_ICONS = {
    "overview": '<path d="M3 13h8V3H3zM13 21h8V11h-8zM3 21h8v-6H3zM13 3v6h8V3z"/>',
    "trades": '<path d="M4 6h16M4 12h16M4 18h10"/>',
    "chart": '<path d="M3 3v18h18"/><path d="M7 15l4-5 3 3 5-7"/>',
    "wallet": '<path d="M3 7a2 2 0 0 1 2-2h13v4"/><path d="M3 7v11a2 2 0 0 0 2 2h15V9H5a2 2 0 0 1-2-2z"/><circle cx="16" cy="14.5" r="1.3"/>',
}
MENU = (("overview", "/", "Übersicht"), ("trades", "/trades", "Trades"), ("chart", "/chart", "Chart"), ("wallet", "/wallet", "Wallet"))


def _page(title: str, tab: str, body: str, script: str = "", reload: bool = True) -> str:
    now = datetime.now(timezone.utc).strftime("%d.%m.%Y %H:%M UTC")
    menu = "".join(
        f'<a href="{href}" class="{"on" if key == tab else ""}"><svg viewBox="0 0 24 24" aria-hidden="true">{_ICONS[key]}</svg>'
        f'<span>{label}</span></a>'
        for key, href, label in MENU
    ) + "<!--logout-->"
    chip = ('<button class="wchip" id="wchip" type="button" onclick="walletChip()">'
            f'<svg viewBox="0 0 24 24" aria-hidden="true">{_ICONS["wallet"]}</svg><i class="dot"></i>'
            '<span class="long">Wallet verbinden</span><span class="short">Wallet</span></button>')
    return f"""<!doctype html>
<html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#f4f6fb">
<script>try {{ if (localStorage.getItem('theme') === 'dark') {{ document.documentElement.setAttribute('data-theme', 'dark');
document.querySelector('meta[name=theme-color]').content = '#070b14'; }} }} catch (e) {{}}</script>
<title>{html.escape(title)}</title>{_ICON_LINKS}
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
<style>{_CSS}</style></head><body{"" if reload else " data-noreload"}>
<nav class="menu" aria-label="Menü"><div class="menu-brand"><div class="logo">{_LOGO}</div><b>{html.escape(title)}</b></div>{menu}</nav>
<main>
<header class="top"><div class="logo">{_LOGO}</div><div><h1>{html.escape(title)}</h1>
<div class="sub"><span class="pulse"></span>Live · Übungskonto · Stand {now}</div></div><!--bots-->
{chip}<button class="theme" type="button" onclick="toggleTheme()" aria-label="Hell oder dunkel" title="Hell / Dunkel">{_SUN}{_MOON}</button></header>
{body}
<footer>{"Aktualisiert sich jede Minute von selbst" if reload else "Daten kommen direkt von der Hyperliquid-Blockchain"}</footer>
</main><script>{_JS}{script}</script></body></html>"""


PERIODS = {
    "1d": ("Tag", 86400, "hour"),
    "1w": ("Woche", 7 * 86400, "day"),
    "1m": ("Monat", 30 * 86400, "day"),
    "3m": ("3 Monate", 91 * 86400, "week"),
    "1y": ("Jahr", 365 * 86400, "month"),
}
_MONTHS = ("Jan", "Feb", "Mär", "Apr", "Mai", "Jun", "Jul", "Aug", "Sep", "Okt", "Nov", "Dez")


def _now(now: int | None) -> int:
    return int(now if now is not None else datetime.now(timezone.utc).timestamp())


def _signed(v: float, digits: int = 2) -> str:
    return f"{v:+,.{digits}f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _bucket_start(ts: int, unit: str) -> datetime:
    d = datetime.fromtimestamp(int(ts), timezone.utc)
    if unit == "hour":
        return d.replace(minute=0, second=0, microsecond=0)
    d = d.replace(hour=0, minute=0, second=0, microsecond=0)
    if unit == "week":
        return d - timedelta(days=d.weekday())
    if unit == "month":
        return d.replace(day=1)
    return d


def _next_bucket(d: datetime, unit: str) -> datetime:
    if unit == "hour":
        return d + timedelta(hours=1)
    if unit == "day":
        return d + timedelta(days=1)
    if unit == "week":
        return d + timedelta(days=7)
    return d.replace(year=d.year + (d.month == 12), month=d.month % 12 + 1)


def _bucket_label(d: datetime, unit: str) -> str:
    if unit == "hour":
        return d.strftime("%H:00")
    if unit == "month":
        return f"{_MONTHS[d.month - 1]} {d:%y}"
    return d.strftime("%d.%m.")


def pnl_buckets(trades: list[dict], since: int, now: int, unit: str) -> list[tuple[str, float, int]]:
    """Ergebnis je Stunde/Tag/Woche/Monat (nach Schlusszeit), auch leere Abschnitte.
    Liefert (Beschriftung, Ergebnis $, Anzahl Trades)."""
    buckets: dict[datetime, list] = {}
    d = _bucket_start(since, unit)
    while d.timestamp() <= now:
        buckets[d] = [0.0, 0]
        d = _next_bucket(d, unit)
    for t in trades:
        if since <= t["closed_at"] <= now:
            b = buckets.setdefault(_bucket_start(t["closed_at"], unit), [0.0, 0])
            b[0] += t["pnl"]
            b[1] += 1
    return [(_bucket_label(k, unit), v[0], v[1]) for k, v in sorted(buckets.items())]


def _acct_pct(t: dict) -> float:
    """Ergebnis eines Trades in % vom Kontostand davor."""
    before = t["balance"] - t["pnl"]
    return 100 * t["pnl"] / before if before else 0.0


def _pct(v: float) -> str:
    return f"{v:+.2f} %".replace(".", ",")


def _tip_row(label: str, value: str, cls: str = "") -> str:
    return f'<div class="tr"><span>{label}</span><b class="{cls}">{value}</b></div>'


def trade_tip(t: dict, coin: str | None = None) -> str:
    """Inhalt des Info-Felds für einen Trade (HTML, wird in data-tip escaped)."""
    side = "Long" if t["side"] == LONG else "Short"
    cls = "up" if t["pnl"] > 0 else "down" if t["pnl"] < 0 else ""
    head = f"{html.escape(coin or t.get('coin', ''))} · {side}"
    return (f'<div class="th">{head}</div>'
            + _tip_row("Zeitraum", f"{_fmt_time(t['opened_at'])} → {_fmt_time(t['closed_at'])} UTC")
            + _tip_row("Dauer", _duration(t["closed_at"] - t["opened_at"]))
            + _tip_row("Kurs", f"{_money(t['entry'])} → {_money(t['exit'])} ({_pct(_move_pct(t))})")
            + _tip_row("Ergebnis", f"{_signed(t['pnl'])} $", cls)
            + _tip_row("vom Konto", _pct(_acct_pct(t)), cls)
            + (_tip_row("Strategie", html.escape(t["strategy"])) if t.get("strategy") else ""))


def bucket_tips(trades: list[dict], since: int, now: int, unit: str) -> list[str]:
    """Info-Feld je Balken (gleiche Reihenfolge wie pnl_buckets)."""
    starts = []
    d = _bucket_start(since, unit)
    while d.timestamp() <= now:
        starts.append(d)
        d = _next_bucket(d, unit)
    keys = sorted(set(starts) | {_bucket_start(t["closed_at"], unit) for t in trades if since <= t["closed_at"] <= now})
    tips = []
    for k in keys:
        end = _next_bucket(k, unit)
        inside = [t for t in trades if since <= t["closed_at"] <= now and k.timestamp() <= t["closed_at"] < end.timestamp()]
        pnl = sum(t["pnl"] for t in inside)
        cls = "up" if pnl > 0 else "down" if pnl < 0 else ""
        start_bal = inside[0]["balance"] - inside[0]["pnl"] if inside else 0
        rows = [f'<div class="th">{_fmt_time(int(k.timestamp()))} → {_fmt_time(int(end.timestamp()))} UTC</div>',
                _tip_row("Ergebnis", f"{_signed(pnl)} $", cls),
                _tip_row("vom Konto", _pct(100 * pnl / start_bal) if start_bal else "–", cls),
                _tip_row("Trades", str(len(inside)))]
        for t in inside[:6]:
            c = "up" if t["pnl"] > 0 else "down" if t["pnl"] < 0 else ""
            rows.append(f'<div class="tl"><span>{html.escape(t.get("coin", ""))} {"Long" if t["side"] == LONG else "Short"}'
                        f' {_pct(_move_pct(t))}</span><b class="{c}">{_signed(t["pnl"])} $</b></div>')
        if len(inside) > 6:
            rows.append(f'<div class="tl muted">… und {len(inside) - 6} weitere</div>')
        tips.append("".join(rows))
    return tips


def bars_svg(buckets: list[tuple[str, float, int]], width: int = 520, height: int = 220,
             tips: list[str] | None = None) -> str:
    """Balkendiagramm: grün = Gewinn, rot = Verlust je Abschnitt."""
    if not buckets:
        return ""
    left, right, top, bottom = 4, 78, 12, 28
    pw, ph = width - left - right, height - top - bottom
    vals = [b[1] for b in buckets]
    hi, lo = max(max(vals), 0.0), min(min(vals), 0.0)
    if hi == lo:
        hi, lo = 1.0, -1.0
    pad = (hi - lo) * 0.08
    hi, lo = hi + (pad if hi > 0 else 0), lo - (pad if lo < 0 else 0)

    def sy(v):
        return top + (hi - v) / (hi - lo) * ph

    n = len(buckets)
    slot = pw / n
    bw = max(slot * 0.7, 1.0)
    out = [f'<svg viewBox="0 0 {width} {height}" class="chart bars" role="img" aria-label="Ergebnis je Zeitabschnitt">']
    for v in (hi, 0.0, lo):
        if v == 0.0 or abs(v) > 0:
            y = sy(v)
            out.append(f'<line x1="{left}" x2="{left + pw}" y1="{y:.1f}" y2="{y:.1f}" class="grid"/>'
                       f'<text x="{left + pw + 4}" y="{y + 4:.1f}">{_signed(v, 0 if abs(hi - lo) >= 20 else 2)} $</text>')
    zero = sy(0.0)
    for i, (label, v, count) in enumerate(buckets):
        x = left + i * slot + (slot - bw) / 2
        y = sy(max(v, 0.0))
        h = max(abs(sy(v) - zero), 1.0 if count else 0.0)
        if h:
            out.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{bw:.1f}" height="{h:.1f}" class="{"b-up" if v >= 0 else "b-down"}"/>')
        if tips and i < len(tips) and count:  # unsichtbare Tippfläche über die ganze Höhe
            out.append(f'<rect x="{left + i * slot:.1f}" y="{top}" width="{slot:.1f}" height="{ph}" class="hit" '
                       f'data-tip="{html.escape(tips[i], quote=True)}"/>')
    for i, anchor in ((0, "start"), (n // 2, "middle"), (n - 1, "end")):
        x = {"start": left, "middle": left + i * slot + slot / 2, "end": left + pw}[anchor]
        out.append(f'<text x="{x:.1f}" y="{height - 6}" text-anchor="{anchor}">{buckets[i][0]}</text>')
    out.append("</svg>")
    return "".join(out)


def _stats(trades: list[dict]) -> dict:
    wins = [t["pnl"] for t in trades if t["pnl"] > 0]
    losses = [t["pnl"] for t in trades if t["pnl"] <= 0]
    return {
        "count": len(trades),
        "pnl": sum(t["pnl"] for t in trades),
        "win_rate": 100 * len(wins) / len(trades) if trades else None,
        "avg_win": sum(wins) / len(wins) if wins else None,
        "avg_loss": sum(losses) / len(losses) if losses else None,
        "pf": sum(wins) / -sum(losses) if losses and sum(losses) < 0 else None,
        "best": max((t["pnl"] for t in trades), default=None),
        "worst": min((t["pnl"] for t in trades), default=None),
    }


def _stats_html(st: dict) -> str:
    def money(v):
        return "–" if v is None else f"<span class='{'up' if v > 0 else 'down' if v < 0 else ''}'>{_signed(v)} $</span>"

    items = [
        ("Ergebnis", money(st["pnl"])), ("Trades", str(st["count"])),
        ("Trefferquote", "–" if st["win_rate"] is None else f"{st['win_rate']:.0f} %"),
        ("Profitfaktor", "–" if st["pf"] is None else f"{st['pf']:.2f}".replace(".", ",")),
        ("Ø Gewinn", money(st["avg_win"])), ("Ø Verlust", money(st["avg_loss"])),
        ("Bester Trade", money(st["best"])), ("Schlechtester", money(st["worst"])),
    ]
    return '<div class="stats">' + "".join(f'<div><div class="v">{v}</div><div class="l">{l}</div></div>' for l, v in items) + "</div>"


def _market_html(account: PaperAccount, now: int) -> str:
    """Karte „Marktlage“: Fear & Greed Index und die nächsten Wirtschaftstermine."""
    from tradingbot.events import event_near, next_events

    raw = account.get_state("fear_greed")
    if raw:
        value, label, _ = raw.split(":", 2)
        v = int(value)
        color = "var(--down)" if v <= 25 else "var(--up)" if v >= 75 else "var(--muted)"
        fg = (f'<div class="kpi"><div class="v" style="color:{color}">{v}</div><div class="l">Fear &amp; Greed: {html.escape(label)}</div></div>'
              f'<div style="height:8px;border-radius:4px;margin:6px 0 12px;background:linear-gradient(90deg,var(--down),var(--muted),var(--up));position:relative">'
              f'<span style="position:absolute;left:calc({v}% - 2px);top:-3px;width:4px;height:14px;background:var(--text);border-radius:2px"></span></div>')
    else:
        fg = '<p class="muted">Fear &amp; Greed Index: noch kein Wert (lädt, sobald der Bot läuft).</p>'
    current = event_near(now, 2, 2)
    note = f'<p class="down" style="margin:0 0 8px">Gerade wichtiger Termin: {html.escape(current)}</p>' if current else ""
    rows = "".join(f"<tr><td>{_fmt_time(t)}</td><td>{html.escape(name)}</td></tr>" for t, name in next_events(now, 3)) \
        or "<tr><td colspan='2' class='muted'>Keine Termine eingetragen</td></tr>"
    from tradingbot import news

    items = news.recent(account.conn, now - 86400)
    m = news.mood(items)
    if m is None:
        mood_txt = "noch keine bewerteten Schlagzeilen"
    else:
        word = "eher positiv" if m >= 0.5 else "eher negativ" if m <= -0.5 else "gemischt"
        mood_txt = f'<b class="{"up" if m > 0 else "down" if m < 0 else ""}">{_signed(m, 2)} ({word})</b>'
    heads = "".join(
        f"<tr><td>{_fmt_time(i['published'])}</td><td class='{'up' if i['score'] > 0 else 'down' if i['score'] < 0 else 'muted'}'>{_signed(i['score'], 0)}</td>"
        f"<td><a href='{html.escape(i['link'])}' rel='noopener noreferrer' target='_blank'>{html.escape(i['title'])}</a>"
        f"<div class='muted' style='font-size:12px'>{html.escape(i['source'])}</div></td></tr>"
        for i in items[:8] if i["link"].startswith(("http://", "https://"))
    ) or "<tr><td colspan='3' class='muted'>Noch keine Schlagzeilen (werden alle 15 Minuten geladen)</td></tr>"
    return (f'<section class="card"><h2>Marktlage</h2>{fg}{note}'
            f'<table><tr><th>Nächste Termine (UTC)</th><th></th></tr>{rows}</table></section>'
            f'<section class="card"><h2>Nachrichtenlage (nur zur Beobachtung, kein Einfluss auf Trades)</h2>'
            f'<p style="margin:0 0 8px">Stimmung der letzten 24 Stunden: {mood_txt} · {len(items)} Schlagzeilen</p>'
            f'<table><tr><th>Zeit (UTC)</th><th>Wert</th><th>Schlagzeile</th></tr>{heads}</table></section>')


def _notify_html(account: PaperAccount) -> str:
    """Karte mit dem ntfy-Kanal zum Abonnieren auf dem Handy."""
    from tradingbot import notify

    t = html.escape(notify.topic(account))
    token, chat_id = notify.telegram_config()
    tg = ("<p style='margin:0 0 8px'><b>Telegram ist eingerichtet</b>: Jeder Trade kommt auch als Telegram-Nachricht.</p>"
          if token and chat_id else "")
    return (f'<section class="card"><h2>Benachrichtigungen aufs Handy</h2>{tg}'
            f'<ol style="margin:0;padding-left:20px;line-height:1.6">'
            f'<li>App <b>ntfy</b> installieren (App Store oder Google Play, kostenlos).</li>'
            f'<li>In der App auf <b>+</b> tippen und diesen Kanal eintragen:<br>'
            f'<code class="mono" style="user-select:all;word-break:break-all">{t}</code></li>'
            f'<li>Server bleibt <b>ntfy.sh</b>, dann „Abonnieren“.</li></ol>'
            f'<p class="muted" style="margin:8px 0 0">Der Kanalname ist wie ein Passwort: nicht weitergeben.</p></section>')


def _learn_html(account: PaperAccount) -> str:
    """Karte „Selbst lernen“: welche Einstellung gerade gilt, Vorschlag fürs Echtgeld, Verlauf."""
    from tradingbot import learn

    def get(key):
        return learn._get(account, key)

    def setting(slot, name):
        s = get(slot)
        if not s:
            return f"<p style='margin:0 0 6px'><b>{name}:</b> Grundeinstellung</p>"
        back = (f"<form method='post' action='/learn/revert-{slot}' style='display:inline'>"
                f"<button class='lbtn ghost'>Zurückdrehen</button></form>")
        return (f"<p style='margin:0 0 6px'><b>{name}:</b> {html.escape(s['label'])} "
                f"<span class='muted'>seit {_fmt_time(s.get('since', 0))}</span> {back}</p>")

    prop = get("proposal")
    prop_html = ""
    if prop:
        prop_html = (f"<div class='lprop'><b>Vorschlag fürs Echtgeld:</b> {html.escape(prop['label'])}<br>"
                     f"<span class='muted'>Seit dem Wechsel im Übungskonto {_signed(prop.get('paper_pnl', 0))} $, "
                     f"die Echtgeld-Einstellung hätte {_signed(prop.get('live_pnl', 0))} $ gebracht.</span><br>"
                     "<form method='post' action='/learn/accept' style='display:inline'><button class='lbtn'>Fürs Echtgeld übernehmen</button></form> "
                     "<form method='post' action='/learn/reject' style='display:inline'><button class='lbtn ghost'>Ablehnen</button></form>"
                     "<p class='legend' style='margin:6px 0 0'>Übernehmen geht nur mit verbundener Wallet, für die der Bot handelt.</p></div>")
    last = get("last")
    coins_html = _learn_coins_html(get("coins"), get("paper"), get("live"))
    hist = list(reversed(learn.history(account)))[:5]
    hist_html = "".join(f"<li><span class='muted'>{_fmt_time(h['time'])}</span> {html.escape(h['text'])}</li>" for h in hist)
    return (f'<section class="card"><h2>Selbst lernen</h2>'
            f"{setting('paper', 'Übungskonto')}{setting('live', 'Echtgeld')}{prop_html}"
            + (f"<p class='legend' style='margin:8px 0 0'>Letzte Prüfung: {_fmt_time(last['time'])}</p>" if last else
               "<p class='legend' style='margin:8px 0 0'>Der Bot prüft einmal pro Woche Varianten seiner Einstellung. "
               "Besseres übernimmt er zuerst nur im Übungskonto, fürs Echtgeld fragt er dich.</p>")
            + coins_html
            + (f"<details style='margin-top:8px'><summary>Verlauf</summary><ul style='margin:6px 0 0;padding-left:18px;line-height:1.5'>{hist_html}</ul></details>" if hist else "")
            + "</section>")


def _learn_coins_html(data: dict | None, paper: dict | None, live: dict | None) -> str:
    """Tabelle „Jeder Coin einzeln“: Ergebnis der letzten Wochen-Prüfung je Coin."""
    if not data or not data.get("rows"):
        return ""

    def money(v):
        cls = "up" if v > 0 else "down" if v < 0 else ""
        return f"<span class='{cls}'>{_signed(v, 0)} $</span>"

    live_coins = (live or {}).get("coins") or {}
    paper_coins = (paper or {}).get("coins") or {}
    body = ""
    for r in data["rows"]:
        g, o = r["shared"], r.get("own_result")
        coin = r["coin"]
        if r.get("own") and o:
            mine = (f"{html.escape(r['own'])}<br><span class='muted'>Lernen {money(o['train'])} · Test {money(o['test'])}"
                    f" · {o['train_trades'] + o['test_trades']} Trades</span>")
        else:
            mine = "<span class='muted'>gemeinsame Einstellung (keine eigene klar besser)</span>"
        where = []
        if coin in paper_coins:
            where.append("Übungskonto")
        if coin in live_coins:
            where.append("Echtgeld")
        tag = f"<br><span class='muted'>aktiv: {', '.join(where)}</span>" if where else ""
        body += (f"<tr><td><b>{html.escape(coin)}</b></td>"
                 f"<td>Lernen {money(g['train'])}<br>Test {money(g['test'])}</td><td>{mine}{tag}</td></tr>")
    return ("<details style='margin-top:8px'><summary>Jeder Coin einzeln</summary>"
            "<p class='legend' style='margin:6px 0'>Backtest letztes Jahr je Coin: gemeinsame Einstellung gegen die "
            "beste eigene. Eigene gilt nur, wenn sie in Lern- UND Testzeitraum klar besser ist.</p>"
            "<div style='overflow-x:auto'><table style='width:100%;font-size:13px'>"
            "<tr><th style='text-align:left'>Coin</th><th style='text-align:left'>Gemeinsam</th>"
            f"<th style='text-align:left'>Eigene</th></tr>{body}</table></div>"
            f"<p class='legend' style='margin:6px 0 0'>Stand {_fmt_time(data.get('time', 0))}</p></details>")


def _last_price(account: PaperAccount, coin: str) -> float | None:
    """Letzter gespeicherter Kurs eines Coins (vom Bot alle paar Minuten aktualisiert)."""
    raw = account.get_state(f"price:{coin}")
    try:
        return float(raw.split(":")[0]) if raw else None
    except ValueError:
        return None


def open_pnls(account: PaperAccount, positions: dict) -> dict:
    """Ergebnis jeder offenen Position zum letzten Kurs, inklusive Kosten (None ohne Kurs)."""
    out = {}
    for coin, pos in positions.items():
        price = _last_price(account, coin)
        out[coin] = pos.pnl(price, account.fee_pct) if price else None
    return out


def render(account: PaperAccount, title: str = "Trading-Bot", period: str | None = None, now: int | None = None,
           extras: bool = True) -> str:
    """extras=False (Echtgeld-Ansicht): ohne Marktlage, Benachrichtigungen und Nachweise."""
    cash, start = account.balance, account.start_equity
    trades = account.trades()
    positions = account.positions()
    pnls = open_pnls(account, positions)
    open_total = sum(v for v in pnls.values() if v is not None)
    balance = cash + open_total  # Kontostand inklusive offener Gewinne und Verluste
    change = 100 * (balance / start - 1) if start else 0.0
    wins = sum(1 for t in trades if t["pnl"] > 0)
    win_rate = f"{100 * wins / len(trades):.0f} %" if trades else "–"
    anchors = account.anchors()[-5:] if hasattr(account, "anchors") else []
    now = _now(now)
    period = period if period in PERIODS else "1m"
    label, seconds, unit = PERIODS[period]
    since = now - seconds
    in_period = [t for t in trades if since <= t["closed_at"] <= now]

    tiles = ""
    for key, (name, secs, _) in PERIODS.items():
        pnl = sum(t["pnl"] for t in trades if now - secs <= t["closed_at"] <= now)
        tiles += (f'<a href="/?p={key}" class="{"on" if key == period else ""}"><div class="l">{name}</div>'
                  f'<div class="v {"up" if pnl > 0 else "down" if pnl < 0 else ""}">{_signed(pnl, 0 if abs(pnl) >= 100 else 2)} $</div></a>')

    before = sum(t["pnl"] for t in trades if t["closed_at"] < since)
    points = [(since, start + before)] + [(t["closed_at"], t["balance"]) for t in in_period]
    if in_period:
        points.append((now, in_period[-1]["balance"]))
    if positions:
        points.append((now, balance))  # letzter Punkt mit offenen Positionen

    pos_rows = "".join(
        f"<tr><td><a href='/chart?coin={quote(c)}'>{html.escape(c)}</a></td><td class='{'up' if p.side == LONG else 'down'}'>{'Long' if p.side == LONG else 'Short'}</td>"
        f"<td class='{'up' if (pnls[c] or 0) > 0 else 'down' if (pnls[c] or 0) < 0 else ''}'><b>{_signed(pnls[c]) + ' $' if pnls[c] is not None else '–'}</b></td>"
        f"<td>{_money(p.entry)}</td><td>{_money(p.stop)}</td><td>{_fmt_time(p.opened_at)}</td>"
        f"<td>{html.escape(p.strategy or '–')}</td></tr>"
        for c, p in positions.items()
    ) or "<tr><td colspan='7' class='muted'>Keine offene Position</td></tr>"

    anchor_rows = "".join(
        f"<tr><td>{html.escape(a['day'])}</td><td class='mono'>{a['hash'][:16]}…</td>"
        f"<td>{('<a href=\"' + html.escape(a['tx_url']) + '\">ansehen</a>') if a.get('tx_url') else 'nur lokal'}</td></tr>"
        for a in reversed(anchors)
    ) or "<tr><td colspan='3' class='muted'>Noch kein Nachweis</td></tr>"

    unit_name = {"hour": "Stunde", "day": "Tag", "week": "Woche", "month": "Monat"}[unit]
    body = f"""<section class="card kpis">
  <div class="kpi"><div class="v">{_money(balance)} $</div><div class="l">Kontostand gesamt · <b class="{'up' if change >= 0 else 'down'}">{f'{change:+.2f}'.replace('.', ',')} %</b> seit Start ({_money(start)} $)</div></div>
  <div class="kpi"><div class="v">{_money(cash)} $</div><div class="l">Kapital</div></div>
  <div class="kpi"><div class="v {'up' if open_total > 0 else 'down' if open_total < 0 else ''}">{_signed(open_total)} $</div><div class="l">Offene Positionen ({len(positions)})</div></div>
  <div class="kpi"><div class="v">{len(trades)}</div><div class="l">Trades</div></div>
  <div class="kpi"><div class="v">{win_rate}</div><div class="l">Trefferquote</div></div>
</section>
<div class="periods">{tiles}</div>
<section class="card"><h2>Kontoverlauf · {label}</h2>{equity_svg(points)}</section>
<section class="card"><h2>Zeitraum {label} · Ergebnis je {unit_name}</h2>{bars_svg(pnl_buckets(trades, since, now, unit), tips=bucket_tips(trades, since, now, unit))}
<p class="legend">Tipp auf einen Balken für Details.</p>
{_stats_html(_stats(in_period))}
<p style="margin:10px 0 0"><a href="/trades?p={period}">Diese Trades ansehen →</a></p></section>
<section class="card"><h2>Offene Positionen</h2><table><tr><th>Coin</th><th>Seite</th><th>Jetzt</th><th>Einstieg</th><th>Stop</th><th>Seit</th><th>Strategie</th></tr>{pos_rows}</table>
<p class="legend">„Jetzt“ = Ergebnis zum aktuellen Kurs. Gesamt = Kapital + offene Positionen.</p></section>
<section class="card"><h2>Letzte Trades</h2>{_trade_table(trades[-10:])}<p style="margin:10px 0 0"><a href="/trades">Alle Trades →</a></p></section>
{_learn_html(account) + _market_html(account, now) + _notify_html(account) + '<section class="card"><h2>Blockchain-Nachweise</h2><table><tr><th>Tag</th><th>Fingerabdruck</th><th>Transaktion</th></tr>' + anchor_rows + '</table></section>' if extras else '<p class="legend">Echtgeld auf Hyperliquid. Kapital = Guthaben ohne offene Positionen, vom Bot alle 30 Sekunden aktualisiert. Ein- und Auszahlungen verändern es auch.</p>'}"""
    return _page(title, "overview", body)


def _trade_table(trades: list[dict], with_coin: bool = True, highlight: int | None = None) -> str:
    rows = "".join(
        f"<tr class='{'hl' if t.get('id') == highlight else ''}'><td><a href='/chart?trade={t.get('id')}'>{_fmt_time(t['opened_at'])} → {_fmt_time(t['closed_at'])}</a></td>"
        + (f"<td>{html.escape(t['coin'])}</td>" if with_coin else "")
        + f"<td>{'Long' if t['side'] == LONG else 'Short'}</td>"
        f"<td>{_money(t['entry'])} → {_money(t['exit'])}</td>"
        f"<td class='{'up' if t['pnl'] > 0 else 'down'}'>{_signed(t['pnl'])}</td></tr>"
        for t in reversed(trades)
    ) or f"<tr><td colspan='{5 if with_coin else 4}' class='muted'>Noch keine Trades</td></tr>"
    head = "<tr><th>Zeit (UTC)</th>" + ("<th>Coin</th>" if with_coin else "") + "<th>Seite</th><th>Kurs</th><th>Ergebnis $</th></tr>"
    return f"<table>{head}{rows}</table>"


def candle_svg(df: pd.DataFrame, tf_seconds: int, trades: list[dict], position=None,
               price: float | None = None, width: int = 520, height: int = 380,
               lines: list[tuple[str, pd.Series, str]] | None = None, zone: pd.Series | None = None) -> str:
    """Kerzenchart als Inline-SVG mit Ein- und Ausstiegen, Stop und aktuellem Kurs.
    lines: Linien wie die Trend-EMA, je (Beschriftung, Werte passend zu df, CSS-Klasse).
    zone: je Kerze 1 (Long erlaubt), -1 (Short erlaubt) oder 0, als Streifen am unteren Rand."""
    lines = [(label, pd.Series(v).reset_index(drop=True), cls) for label, v, cls in (lines or [])]
    if df.empty:
        return '<p class="muted">Für diesen Coin sind noch keine Kurse gespeichert. Sie erscheinen, sobald der Bot läuft.</p>'
    left, right, top, bottom = 4, 76, 12, 28
    pw, ph = width - left - right, height - top - bottom
    t0 = int(df.time.iloc[0])
    t1 = int(df.time.iloc[-1]) + 2 * tf_seconds  # Platz für die laufende Kerze

    levels = list(df.high) + list(df.low)
    for t in trades:
        levels += [t["entry"], t["exit"]]
    if position is not None:
        levels += [position.entry, position.stop]
    if price:
        levels.append(price)
    for _, v, _ in lines:
        levels += [x for x in v if pd.notna(x)]
    lo, hi = min(levels), max(levels)
    pad = (hi - lo) * 0.05 or hi * 0.01 or 1.0
    lo, hi = lo - pad, hi + pad

    def sx(t):
        return left + min(max((t - t0) / (t1 - t0), 0.0), 1.0) * pw

    def sy(v):
        return top + (1 - (v - lo) / (hi - lo)) * ph

    out = [f'<svg viewBox="0 0 {width} {height}" class="chart candles" role="img" aria-label="Kerzenchart">']
    grid = []
    for i in range(5):  # Preisraster
        v = lo + (hi - lo) * (i + 0.5) / 5
        grid.append((sy(v), _price(v)))
        out.append(f'<line x1="{left}" x2="{left + pw}" y1="{sy(v):.1f}" y2="{sy(v):.1f}" class="grid"/>')
    labels: list[tuple[float, str, str]] = []  # Beschriftungen rechts: Stop, Einstieg, Kurs
    for i, anchor in ((0, "start"), (1, "middle"), (2, "end")):  # Zeitachse
        t = t0 + (t1 - t0) * i / 2
        out.append(f'<text x="{sx(t):.1f}" y="{height - 6}" text-anchor="{anchor}">{_fmt_time(t)}</text>')

    bw = max(pw * tf_seconds / (t1 - t0) * 0.7, 1.0)
    for r in df.itertuples(index=False):
        cls = "c-up" if r.close >= r.open else "c-down"
        x = sx(r.time + tf_seconds / 2)
        y_top, y_bot = sy(max(r.open, r.close)), sy(min(r.open, r.close))
        out.append(f'<line x1="{x:.1f}" x2="{x:.1f}" y1="{sy(r.high):.1f}" y2="{sy(r.low):.1f}" class="{cls}"/>'
                   f'<rect x="{x - bw / 2:.1f}" y="{y_top:.1f}" width="{bw:.1f}" height="{max(y_bot - y_top, 0.8):.1f}" class="{cls}"/>')

    if zone is not None:  # Streifen: grün = Long erlaubt, rot = Short erlaubt
        z = list(pd.Series(zone).reset_index(drop=True))
        times = list(df.time)
        i = 0
        while i < len(z):
            j = i
            while j + 1 < len(z) and z[j + 1] == z[i]:
                j += 1
            if z[i]:
                x0, x1 = sx(times[i]), sx(times[j] + tf_seconds)
                out.append(f'<rect x="{x0:.1f}" y="{top + ph - 6:.1f}" width="{max(x1 - x0, 1):.1f}" height="6" '
                           f'class="{"z-long" if z[i] > 0 else "z-short"}"/>')
            i = j + 1
    for label, v, cls in lines:
        pts = [f"{sx(t + tf_seconds / 2):.1f},{sy(y):.1f}" for t, y in zip(df.time, v) if pd.notna(y)]
        if len(pts) > 1:
            out.append(f'<polyline points="{" ".join(pts)}" class="ema {cls}"><title>{html.escape(label)}</title></polyline>')
            last = v[v.notna()].iloc[-1]
            labels.append((sy(last), f"ema-l {cls}", html.escape(label.split(" ·")[0])))

    def entry_mark(t, v, side, label):
        x, y = sx(t), sy(v)
        pts = (f"{x:.1f},{y - 2:.1f} {x - 7:.1f},{y + 11:.1f} {x + 7:.1f},{y + 11:.1f}" if side == LONG
               else f"{x:.1f},{y + 2:.1f} {x - 7:.1f},{y - 11:.1f} {x + 7:.1f},{y - 11:.1f}")
        title = f"<title>{label}</title>" if label else ""
        return f'<polygon points="{pts}" class="{"m-long" if side == LONG else "m-short"}">{title}</polygon>'

    for t in trades:
        cls = "trade-up" if t["pnl"] > 0 else "trade-down"
        tip = html.escape(trade_tip(t), quote=True)
        x0, y0, x1, y1 = sx(t["opened_at"]), sy(t["entry"]), sx(t["closed_at"]), sy(t["exit"])
        out.append(f'<g class="hit-g" data-tip="{tip}">'
                   f'<line x1="{x0:.1f}" y1="{y0:.1f}" x2="{x1:.1f}" y2="{y1:.1f}" class="{cls}"/>'
                   + entry_mark(t["opened_at"], t["entry"], t["side"], "")
                   + f'<circle cx="{x1:.1f}" cy="{y1:.1f}" r="5" class="m-exit"/>'
                   f'<path d="M{min(x0, x1) - 8:.1f},{min(y0, y1) - 12:.1f} h{abs(x1 - x0) + 16:.1f} '
                   f'v{abs(y1 - y0) + 24:.1f} h-{abs(x1 - x0) + 16:.1f} Z" class="hit"/></g>')

    if position is not None:
        y = sy(position.stop)
        out.append(f'<line x1="{sx(position.opened_at):.1f}" x2="{left + pw}" y1="{y:.1f}" y2="{y:.1f}" class="stop"/>')
        labels.append((y, "stop-l", "Stop"))
        ye = sy(position.entry)
        out.append(f'<line x1="{sx(position.opened_at):.1f}" x2="{left + pw}" y1="{ye:.1f}" y2="{ye:.1f}" class="entry"/>')
        labels.append((ye, "entry-l", "Einstieg"))
        side = "Long" if position.side == LONG else "Short"
        out.append(entry_mark(position.opened_at, position.entry, position.side, f"{side} Einstieg {_money(position.entry)}"))
    if price:
        y = sy(price)
        out.append(f'<line x1="{left}" x2="{left + pw}" y1="{y:.1f}" y2="{y:.1f}" class="price"/>')
        labels.append((y, "price-l", _price(price)))
    # Rechte Beschriftungen so verschieben, dass sie sich nicht überdecken
    gap, placed = 16.0, []
    for y, cls, text in sorted(labels):
        y = max(y, placed[-1][0] + gap) if placed else y
        placed.append((y, cls, text))
    for y, text in grid:
        if all(abs(y - p[0]) > gap for p in placed):
            out.append(f'<text x="{left + pw + 4}" y="{y + 5:.1f}">{text}</text>')
    for y, cls, text in placed:
        out.append(f'<text x="{left + pw + 4}" y="{y + 5:.1f}" class="{cls}">{text}</text>')
    out.append("</svg>")
    return "".join(out)


def _default_range(tf_seconds: int) -> str:
    """Größter Zeitraum mit höchstens ~200 Kerzen, damit sie am Handy lesbar bleiben."""
    best = "6h"
    for key, (_, seconds) in RANGES.items():
        if seconds and seconds / tf_seconds <= 200:
            best = key
    return best


LIVE_BARS = 400  # so viele Kerzen rechnet der Bot pro Runde (config live_bars), für die Freigabe-Anzeige


def _strategy_list(strategy) -> list[StrategyParams]:
    if strategy is None:
        return []
    items = strategy if isinstance(strategy, (list, tuple)) else [strategy]
    return [x for x in items if not x.cooldown_only]  # Pausen-Strategien handeln nur kurz nach einem Verlust-Stop


def chart_filters(df: pd.DataFrame, strategy, btc: pd.DataFrame | None = None, er: tuple | None = None) -> dict:
    """Was der Bot für Long/Short prüft, fürs Chart: Trend-EMA-Linien des Coins,
    BTC-Filter als Streifen und die Freigabe je Strategie auf der letzten Kerze.
    df: alle gespeicherten Kerzen des Coins (die EMA braucht Vorlauf)."""
    items = _strategy_list(strategy)
    out = {"lines": [], "zone": None, "rows": [], "btc": None, "coin_ema": [], "er": None}
    if df.empty or not items:
        return out
    btc_len = sorted({x.btc_filter for x in items if x.btc_filter > 0})
    if btc is not None and not btc.empty and (btc_len or (er and er[0] > 0)):
        df = with_btc(df, btc)
    if "btc_close" not in df:
        btc_len = []
    for n in sorted({x.trend for x in items if uses_trend_ema(x)} | {x.ema_filter for x in items if x.ema_filter > 0}):
        out["lines"].append((f"EMA {n}", ema(df["close"], n), "" if not out["lines"] else "btc"))
    if btc_len:
        b = df["btc_close"]
        e = ema(b, btc_len[0])
        out["zone"] = pd.Series(0, index=df.index).mask(b > e, 1).mask(b < e, -1).where(e.notna(), 0)
    # Freigabe jetzt: wie der Bot auf den letzten LIVE_BARS Kerzen gerechnet
    tail = df.tail(LIVE_BARS).reset_index(drop=True)
    last = tail.iloc[-1]
    if btc_len:
        e = ema(tail["btc_close"], btc_len[0]).iloc[-1]
        out["btc"] = (btc_len[0], float(last.btc_close), None if pd.isna(e) else float(e))
    for n in sorted({x.trend for x in items if uses_trend_ema(x)}):
        e = ema(tail["close"], n).iloc[-1]
        out["coin_ema"].append((n, float(last.close), None if pd.isna(e) else float(e)))
    if er and er[0] > 0 and "btc_close" in tail:
        v = efficiency_ratio(tail["btc_close"], int(er[1])).iloc[-1]
        out["er"] = (None if pd.isna(v) else float(v), float(er[0]))
    for x in items:
        lo, sh = allowed_sides(tail, x)
        needs = []
        if x.btc_filter > 0:
            needs.append(f"BTC-EMA {x.btc_filter}")
        if uses_trend_ema(x):
            needs.append(f"EMA {x.trend}")
        if x.ema_filter > 0:
            needs.append(f"EMA {x.ema_filter}")
        if x.range_adx > 0:
            needs.append(f"seitwärts (ADX unter {x.range_adx:g}) frei")
        out["rows"].append((x.label(), bool(lo.iloc[-1]), bool(sh.iloc[-1]), x.allow_short, needs))
    return out


def _filter_html(coin: str, f: dict) -> str:
    """Karte unter dem Chart: Liegt der Kurs über/unter der EMA, welche Strategie darf Long/Short?"""
    if not f["rows"]:
        return ""

    def where(price, e):
        if e is None:
            return "<span class='muted'>noch zu wenig Kurse</span>"
        return "<b class='up'>über</b>" if price > e else "<b class='down'>unter</b>"

    parts = []
    if f["btc"]:
        n, price, e = f["btc"]
        verdict = "" if e is None else (" → BTC-Filter erlaubt <b class='up'>Long</b>" if price > e else " → BTC-Filter erlaubt <b class='down'>Short</b>")
        parts.append(f"<p style='margin:0 0 6px'>Bitcoin {_money(price)} $ liegt {where(price, e)} seiner EMA {n}"
                     f"{f' ({_money(e)} $)' if e else ''}{verdict}.</p>")
    if f.get("er"):
        v, lim = f["er"]
        if v is None:
            parts.append("<p style='margin:0 0 6px'>Seitwärts-Stopp: <span class='muted'>noch zu wenig Kurse</span></p>")
        elif v > lim:
            parts.append(f"<p style='margin:0 0 6px'>Bitcoin läuft im Trend (Effizienz {_money(v)} über {_money(lim)}) → "
                         "<b class='up'>neue Trades erlaubt</b>.</p>")
        else:
            parts.append(f"<p style='margin:0 0 6px'>Bitcoin läuft seitwärts im Zickzack (Effizienz {_money(v)}, "
                         f"nötig über {_money(lim)}) → <b class='down'>Seitwärts-Stopp: keine neuen Trades</b>, "
                         "offene Positionen laufen weiter.</p>")
    for n, price, e in f["coin_ema"]:
        if coin == "BTC" and f["btc"] and f["btc"][0] == n:
            continue  # auf dem Bitcoin-Chart ist das dieselbe Linie
        parts.append(f"<p style='margin:0 0 6px'>{html.escape(coin)} {_money(price)} $ liegt {where(price, e)} seiner EMA {n}"
                     f"{f' ({_money(e)} $)' if e else ''}.</p>")
    rows = "".join(
        f"<tr><td>{html.escape(name)}</td><td class='{'ok' if lo else 'no'}'>{'✓ ja' if lo else '✗ nein'}</td>"
        f"<td class='{'ok' if sh else 'no'}'>{('✓ ja' if sh else '✗ nein') if can_short else 'nie'}</td>"
        f"<td class='muted'>{html.escape(', '.join(dict.fromkeys(f'{coin}-{x}' if x.startswith('EMA ') else x for x in needs)) or '–')}</td></tr>"
        for name, lo, sh, can_short, needs in f["rows"])
    return (f'<section class="card"><h2>Wann darf der Bot Long? ({html.escape(coin)}, letzte Kerze)</h2>{"".join(parts)}'
            f'<table class="sides"><tr><th>Strategie</th><th>Long</th><th>Short</th><th>prüft</th></tr>{rows}</table>'
            "<p class='muted' style='margin:8px 0 0;font-size:12.5px'>Long nur, wenn der Kurs über der genannten EMA liegt, Short nur darunter. "
            "„Ja“ heißt: die Richtung ist frei, gehandelt wird erst, wenn das Einstiegsmuster der Strategie auftritt.</p></section>")


def render_chart(account: PaperAccount, candles: CandleStore, coins: list[str], timeframe: str,
                 coin: str | None = None, range_key: str | None = None, title: str = "Trading-Bot",
                 now: int | None = None, trade_id: int | None = None, timeframes: dict | None = None,
                 strategies: dict | None = None, er_settings: dict | None = None) -> str:
    """strategies: Coin → Strategie(n), mit der der Bot gerade handelt (für EMA-Linie und Freigabe).
    er_settings: Coin → (btc_er_min, er_period) für den Seitwärts-Stopp."""
    all_trades = account.trades()
    focus = next((t for t in all_trades if t["id"] == trade_id), None) if trade_id is not None else None
    coins = coins or sorted({t["coin"] for t in all_trades} | set(account.positions()))
    if focus and focus["coin"] not in coins:
        coins = [*coins, focus["coin"]]
    if not coins:
        return _page(title, "chart", '<section class="card muted">Noch keine Coins konfiguriert.</section>')
    coin = focus["coin"] if focus else coin if coin in coins else coins[0]
    timeframe = (timeframes or {}).get(coin, timeframe)
    tf = TIMEFRAME_SECONDS.get(timeframe, 3600)
    now = _now(now)
    until = None
    if focus:  # Ausschnitt um einen einzelnen Trade
        span = max(focus["closed_at"] - focus["opened_at"], 20 * tf)
        since, until = focus["opened_at"] - span, focus["closed_at"] + span
        range_key = None
    else:
        range_key = range_key if range_key in RANGES else _default_range(tf)
        seconds = RANGES[range_key][1]
        since = now - seconds if seconds else 0

    strategy = (strategies or {}).get(coin)
    if strategy is not None:  # EMA braucht Vorlauf: alle gespeicherten Kerzen laden, danach zuschneiden
        full = candles.load(coin, timeframe)
        er = (er_settings or {}).get(coin)
        needs_btc = any(x.btc_filter > 0 for x in _strategy_list(strategy)) or bool(er and er[0] > 0)
        btc = candles.load("BTC", timeframe) if needs_btc else None
        filters = chart_filters(full, strategy, btc, er)
        keep = (full.time >= since) & ((full.time <= until) if until is not None else True)
        df = full[keep].reset_index(drop=True)
        lines = [(label, v[keep], cls) for label, v, cls in filters["lines"]]
        zone = filters["zone"][keep] if filters["zone"] is not None else None
    else:
        df = candles.load(coin, timeframe, since=since)
        if until is not None:
            df = df[df.time <= until].reset_index(drop=True)
        filters, lines, zone = chart_filters(df, None), [], None
    trades = [t for t in all_trades if t["coin"] == coin]
    first = int(df.time.iloc[0]) if not df.empty else since
    visible = [t for t in trades if t["closed_at"] >= first and (until is None or t["opened_at"] <= until)]
    position = account.position(coin)
    price = None
    raw = account.get_state(f"price:{coin}")
    if raw:
        price = float(raw.split(":")[0])

    def link(c, r):
        return f"/chart?coin={quote(c)}&amp;range={r}"

    coin_pills = "".join(f'<a href="{link(c, range_key or "all")}" class="{"on" if c == coin else ""}">{html.escape(c)}</a>' for c in coins)
    range_pills = "".join(f'<a href="{link(coin, k)}" class="{"on" if k == range_key else ""}">{label}</a>'
                          for k, (label, _) in RANGES.items())

    if position is not None:
        side = "Long" if position.side == LONG else "Short"
        open_pnl = position.pnl(price, account.fee_pct) if price else None
        pnl_html = (f"<span class='{'up' if open_pnl > 0 else 'down'}'>{_signed(open_pnl)} $</span>"
                    if open_pnl is not None else "–")
        status = (f"<span class='live'>LIVE</span><b class='{'up' if position.side == LONG else 'down'}'>{side}</b> seit {_fmt_time(position.opened_at)} UTC · "
                  f"Einstieg {_money(position.entry)} · Stop {_money(position.stop)} · aktuell {_money(price) if price else '–'} · Ergebnis jetzt {pnl_html}")
    else:
        status = "<span class='muted'>Keine offene Position, der Bot wartet auf ein Signal.</span>"

    focus_html = ""
    if focus:
        focus_html = f"""<section class="card"><h2>Trade #{focus['id']}</h2>{_trade_detail(focus)}
<p style="margin:10px 0 0"><a href="{link(coin, _default_range(tf))}">← Zurück zum ganzen Chart</a> · <a href="/trades?coin={quote(coin)}">Alle Trades {html.escape(coin)}</a></p></section>"""

    coin_pnl = sum(t["pnl"] for t in trades)
    note = "" if df.empty or not trades or trades[0]["opened_at"] >= first else \
        f"<p class='muted' style='margin:6px 0 0;font-size:13px'>Kurse sind ab {_fmt_time(first)} gespeichert, ältere Trades stehen in der Liste.</p>"
    live_html = "" if focus else f'<section class="card"><h2>Live-Position {html.escape(coin)}</h2>{status}</section>'
    # Beim Blick auf einen alten Trade keine Live-Linien, die gehören nicht in den Ausschnitt
    chart = candle_svg(df, tf, visible, None if focus else position, None if focus else price, lines=lines, zone=zone)
    ema_legend = "".join(f" · <span class='{'ema' if not cls else 'ema2'}'>━</span> {html.escape(label)} (Trendlinie)"
                         for label, _, cls in lines)
    if zone is not None:
        ema_legend += (" · <span class='zone long'></span> / <span class='zone short'></span> unten: "
                       "Bitcoin über / unter seiner EMA (Long / Short erlaubt)")
    body = f"""<div class="pills">{coin_pills}</div>
{live_html}
<section class="card">
  <h2>{html.escape(coin)} · {html.escape(timeframe)}-Kerzen{f" · aktuell {_money(price)} $" if price and not focus else ""}</h2>
  <div class="pills small">{range_pills}</div>
  {chart}
  <div class="legend"><b class="up">▲</b> Einstieg Long · <b class="down">▼</b> Einstieg Short · ○ Ausstieg · <span class="down">- - -</span> Stop{ema_legend} · Zeiten in UTC</div>{note}
</section>
{"" if focus else _filter_html(coin, filters)}
{focus_html}
<section class="card"><h2>Trades {html.escape(coin)} ({len(trades)}, zusammen <span class='{'up' if coin_pnl > 0 else 'down'}'>{_signed(coin_pnl)} $</span>)</h2>{_trade_table(trades[-30:], with_coin=False, highlight=focus["id"] if focus else None)}</section>"""
    return _page(title, "chart", body)


def _duration(seconds: int) -> str:
    h = int(seconds) // 3600
    return f"{h // 24} T {h % 24} Std" if h >= 24 else f"{h} Std {int(seconds) % 3600 // 60} Min"


def _move_pct(t: dict) -> float:
    """Kursbewegung in Handelsrichtung, in %."""
    return t["side"] * (t["exit"] / t["entry"] - 1) * 100


def _trade_detail(t: dict) -> str:
    side = "Long" if t["side"] == LONG else "Short"
    rows = [
        ("Coin", html.escape(t["coin"])), ("Seite", side),
        ("Eröffnet", f"{_fmt_time(t['opened_at'])} UTC"), ("Geschlossen", f"{_fmt_time(t['closed_at'])} UTC"),
        ("Dauer", _duration(t["closed_at"] - t["opened_at"])), ("Menge", f"{t['qty']:.6g}"),
        ("Einstieg", f"{_money(t['entry'])} $"), ("Ausstieg", f"{_money(t['exit'])} $"),
        ("Bewegung", f"{_signed(_move_pct(t))} %"), ("Grund", REASONS.get(t["reason"], html.escape(t["reason"]))),
        ("Strategie", html.escape(t.get("strategy") or "–")),
        ("Ergebnis", f"<span class='{'up' if t['pnl'] > 0 else 'down'}'>{_signed(t['pnl'])} $</span>"),
        ("Kontostand danach", f"{_money(t['balance'])} $"),
    ]
    return '<div class="stats">' + "".join(f'<div><div class="v">{v}</div><div class="l">{l}</div></div>' for l, v in rows) + "</div>"


TRADE_FILTERS = {
    "side": {"long": ("Long", lambda t: t["side"] == LONG), "short": ("Short", lambda t: t["side"] != LONG)},
    "result": {"win": ("Gewinn", lambda t: t["pnl"] > 0), "loss": ("Verlust", lambda t: t["pnl"] <= 0)},
}


def filter_trades(trades: list[dict], coin: str | None = None, side: str | None = None, result: str | None = None,
                  period: str | None = None, now: int | None = None) -> list[dict]:
    now = _now(now)
    out = trades
    if coin:
        out = [t for t in out if t["coin"] == coin]
    for key, value in (("side", side), ("result", result)):
        if value in TRADE_FILTERS[key]:
            out = [t for t in out if TRADE_FILTERS[key][value][1](t)]
    if period in PERIODS:
        out = [t for t in out if t["closed_at"] >= now - PERIODS[period][1]]
    return out


def render_trades(account: PaperAccount, title: str = "Trading-Bot", coin: str | None = None, side: str | None = None,
                  result: str | None = None, period: str | None = None, now: int | None = None) -> str:
    trades = account.trades()
    sel = {"coin": coin or "", "side": side or "", "result": result or "", "p": period or ""}
    shown = filter_trades(trades, coin, side, result, period, now)

    def url(path: str = "/trades", **change) -> str:
        q = {**sel, **change}
        return path + "?" + "&amp;".join(f"{k}={quote(v)}" for k, v in q.items() if v)

    def pills(name: str, key: str, options: list[tuple[str, str]]) -> str:
        items = [("", "Alle"), *options]
        return (f'<div class="pills small"><span>{name}</span>'
                + "".join(f'<a href="{url(**{key: v})}" class="{"on" if sel[key] == v else ""}">{html.escape(l)}</a>' for v, l in items)
                + "</div>")

    coins = sorted({t["coin"] for t in trades})
    filters = (pills("Zeitraum", "p", [(k, v[0]) for k, v in PERIODS.items()])
               + pills("Coin", "coin", [(c, c) for c in coins])
               + pills("Seite", "side", [(k, v[0]) for k, v in TRADE_FILTERS["side"].items()])
               + pills("Ergebnis", "result", [(k, v[0]) for k, v in TRADE_FILTERS["result"].items()]))

    rows = "".join(
        f"<tr><td><a href='/chart?trade={t['id']}'>#{t['id']}</a></td><td>{html.escape(t['coin'])}</td>"
        f"<td class='{'up' if t['side'] == LONG else 'down'}'>{'Long' if t['side'] == LONG else 'Short'}</td>"
        f"<td class='{'up' if t['pnl'] > 0 else 'down'}'>{_signed(t['pnl'])}</td><td>{_signed(_move_pct(t))} %</td>"
        f"<td>{_fmt_time(t['opened_at'])}</td><td>{_fmt_time(t['closed_at'])}</td><td>{_duration(t['closed_at'] - t['opened_at'])}</td>"
        f"<td>{_money(t['entry'])}</td><td>{_money(t['exit'])}</td>"
        f"<td>{REASONS.get(t['reason'], html.escape(t['reason']))}</td><td>{html.escape(t.get('strategy') or '–')}</td>"
        f"<td>{_money(t['balance'])}</td></tr>"
        for t in reversed(shown)
    ) or "<tr><td colspan='13' class='muted'>Keine Trades für diese Auswahl</td></tr>"
    head = ("<tr><th>Chart</th><th>Coin</th><th>Seite</th><th>Ergebnis $</th><th>Bewegung</th><th>Eröffnet</th><th>Geschlossen</th>"
            "<th>Dauer</th><th>Einstieg</th><th>Ausstieg</th><th>Grund</th><th>Strategie</th><th>Kontostand</th></tr>")
    body = f"""<section class="card"><div class="filters">{filters}</div>{_stats_html(_stats(shown))}</section>
<section class="card"><h2>{len(shown)} Trades · Zeiten in UTC · <a href="{url("/trades.csv")}">als CSV herunterladen</a></h2>
<table>{head}{rows}</table></section>"""
    return _page(title, "trades", body)


def trades_csv(trades: list[dict]) -> str:
    """Trades als CSV (Semikolon, Dezimalkomma) für Excel/Numbers."""
    lines = ["Nr;Eröffnet (UTC);Geschlossen (UTC);Coin;Seite;Menge;Einstieg;Ausstieg;Bewegung %;Ergebnis $;Grund;Kontostand;Strategie"]
    for t in trades:
        cells = [t["id"], datetime.fromtimestamp(t["opened_at"], timezone.utc).strftime("%Y-%m-%d %H:%M"),
                 datetime.fromtimestamp(t["closed_at"], timezone.utc).strftime("%Y-%m-%d %H:%M"), t["coin"],
                 "Long" if t["side"] == LONG else "Short", f"{t['qty']:.8g}", f"{t['entry']:.8g}", f"{t['exit']:.8g}",
                 f"{_move_pct(t):.3f}", f"{t['pnl']:.2f}", REASONS.get(t["reason"], t["reason"]), f"{t['balance']:.2f}"]
        cells = [str(c).replace(".", ",") if i >= 5 else str(c) for i, c in enumerate(cells)]
        lines.append(";".join(cells + [t.get("strategy") or ""]))
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- Hyperliquid-Wallet
# Der Server kennt keinen Schlüssel. Er reicht nur Leseanfragen und von der Wallet
# des Nutzers unterschriebene Auszahlungen an Hyperliquid weiter.
HL_API = {"testnet": "https://api.hyperliquid-testnet.xyz", "mainnet": "https://api.hyperliquid.xyz"}
HL_APP = {"testnet": "https://app.hyperliquid-testnet.xyz", "mainnet": "https://app.hyperliquid.xyz"}
HL_INFO_TYPES = ("clearinghouseState", "userNonFundingLedgerUpdates", "extraAgents")


def hl_network() -> str:
    """Netz aus HL_NETWORK (testnet oder mainnet), Standard: Testnetz mit Spielgeld."""
    net = (os.getenv("HL_NETWORK") or "testnet").strip().lower()
    return net if net in HL_API else "testnet"


def _is_address(v) -> bool:
    return isinstance(v, str) and len(v) == 42 and v.startswith("0x") and all(c in "0123456789abcdefABCDEF" for c in v[2:])


def hl_info_allowed(body) -> bool:
    """Nur Lesen, und nur die Abfragen, die die Wallet-Seite braucht."""
    return isinstance(body, dict) and body.get("type") in HL_INFO_TYPES and _is_address(body.get("user")) \
        and set(body) <= {"type", "user", "startTime"}


AGENT_NAME = "tradingbot"


def hl_exchange_allowed(body, network: str, agent: str | None = None) -> bool:
    """Nur Aktionen, die die eigene Wallet unterschrieben hat, und nur ins eingestellte Netz:
    Auszahlung (withdraw3), Übertrag an Relay (sendAsset) und die Freigabe genau des
    Bot-Schlüssels dieses Servers (approveAgent; ein Agent kann nur handeln, nie auszahlen)."""
    if not isinstance(body, dict) or set(body) != {"action", "nonce", "signature"}:
        return False
    a, sig = body["action"], body["signature"]
    if not (isinstance(sig, dict) and set(sig) == {"r", "s", "v"} and isinstance(a, dict)):
        return False
    if a.get("type") == "approveAgent":
        return (set(a) == {"type", "signatureChainId", "hyperliquidChain", "agentAddress", "agentName", "nonce"}
                and bool(agent) and isinstance(a["agentAddress"], str) and a["agentAddress"].lower() == agent.lower()
                and a["agentName"] == AGENT_NAME and a["nonce"] == body["nonce"]
                and a["hyperliquidChain"] == ("Mainnet" if network == "mainnet" else "Testnet"))
    if a.get("type") == "sendAsset":  # Relay-Auszahlung: Übertrag an Relay, von der eigenen Wallet unterschrieben
        return (set(a) == {"type", "signatureChainId", "hyperliquidChain", "destination", "sourceDex", "destinationDex",
                           "token", "amount", "fromSubAccount", "nonce"}
                and network == "mainnet" and a["hyperliquidChain"] == "Mainnet"
                and _is_address(a["destination"]) and isinstance(a["amount"], str) and a["nonce"] == body["nonce"])
    return (a.get("type") == "withdraw3"
            and set(a) == {"type", "signatureChainId", "hyperliquidChain", "destination", "amount", "time"}
            and a["hyperliquidChain"] == ("Mainnet" if network == "mainnet" else "Testnet")
            and _is_address(a["destination"]) and isinstance(a["amount"], str) and a["time"] == body["nonce"]
            and isinstance(sig, dict) and set(sig) == {"r", "s", "v"})


def agent_approved(user: str, agent: str, network: str, post=None) -> bool:
    """Hat die Wallet den Bot-Schlüssel auf Hyperliquid freigegeben?"""
    import json

    code, data = (post or hl_post)("/info", {"type": "extraAgents", "user": user}, network)
    try:
        agents = json.loads(data) if code == 200 else []
    except ValueError:
        return False
    return any(isinstance(a, dict) and str(a.get("address", "")).lower() == agent.lower() for a in agents or [])


def live_request(kind: str, body, live_db: str, post=None) -> tuple[int, dict]:
    """Echtgeld-Schalter für das Dashboard. Schreibt nur Schalter in data/live.db; der Bot
    liest sie beim nächsten Durchlauf (alle 30 s). Kein Netzwerk, keine Schlüssel nach außen."""
    from tradingbot import hyperliquid as hl

    if not isinstance(body, dict):
        return 400, {"error": "Anfrage nicht erlaubt"}
    acc = PaperAccount(live_db, 0.0, hl.FEE_PCT)
    try:
        if kind == "agent":
            return 200, {"agent": hl.agent_address(live_db, create=True)}
        if kind == "start":
            user = body.get("user")
            if set(body) != {"user"} or not _is_address(user):
                return 400, {"error": "Anfrage nicht erlaubt"}
            agent = hl.agent_address(live_db)
            if not agent or not agent_approved(user, agent, hl.network(), post):
                return 400, {"error": "Bitte zuerst den Bot freigeben (Schritt 1)."}
            old = acc.get_state("live:account")
            if old and old.lower() != user.lower() and (acc.positions() or acc.get_state("live:enabled") == "1"):
                return 400, {"error": "Der Bot handelt gerade für eine andere Wallet."}
            acc.set_state("live:account", user)
            acc.set_state("live:enabled", "1")
        elif kind in ("stop", "panic"):
            account = acc.get_state("live:account")
            if set(body) != {"user"} or not _is_address(body["user"]) or (account and account.lower() != body["user"].lower()):
                return 403, {"error": "Nur die Wallet, für die der Bot handelt, kann ihn stoppen."}
            acc.set_state("live:enabled", "0")
            if kind == "panic":
                acc.set_state("live:panic", "1")
        elif kind != "status":
            return 404, {"error": "unbekannt"}
        account = acc.get_state("live:account")
        user = body.get("user")
        mine = bool(account) and isinstance(user, str) and user.lower() == account.lower()
        trades = acc.trades() if mine else []
        return 200, {
            "network": hl.network(), "agent": hl.agent_address(live_db), "mine": mine,
            "busy": bool(account) and not mine and acc.get_state("live:enabled") == "1",
            "enabled": mine and acc.get_state("live:enabled") == "1", "panic": acc.get_state("live:panic") == "1",
            "positions": [{"coin": c, "side": p.side, "entry": p.entry, "stop": p.stop, "qty": p.qty,
                           "opened_at": p.opened_at, "strategy": p.strategy} for c, p in acc.positions().items()] if mine else [],
            "trades": [{k: t[k] for k in ("coin", "side", "entry", "exit", "pnl", "closed_at", "reason")} for t in trades[-10:][::-1]],
            "pnl": round(sum(t["pnl"] for t in trades), 2), "count": len(trades),
        }
    finally:
        acc.close_db()


# Ein- und Auszahlen per Klick über Relay (BNB Chain <-> Hyperliquid), nur Echtgeld
RELAY_API = "https://api.relay.link"
RELAY_HL_CHAIN, RELAY_BSC_CHAIN = 1337, 56
RELAY_PERPS_USDC = "0x00000000000000000000000000000000"
RELAY_TOKENS = {"bsc_usdt": ("0x55d398326f99059fF775485246999027B3197955", 18),
                "bsc_usdc": ("0x8AC76a51cc950d9822D68b83fE1Ad97B32Cd580d", 18)}
RELAY_POST_ENDPOINTS = ("/authorize", "/execute/permits")


def _units(amount: str, decimals: int) -> str:
    whole, _, frac = amount.partition(".")
    if not whole.isdigit() or (frac and not frac.isdigit()) or len(frac) > 6:
        raise ValueError("ungültiger Betrag")
    return str(int(whole) * 10 ** decimals + int((frac or "0").ljust(decimals, "0")[:decimals]))


def relay_quote_body(req) -> dict:
    """Baut die Relay-Anfrage auf dem Server; der Browser bestimmt nur Richtung, Coin, Betrag und Adresse."""
    if not isinstance(req, dict) or set(req) != {"user", "kind", "token", "amount"}:
        raise ValueError("Anfrage nicht erlaubt")
    user, kind, token, amount = req["user"], req["kind"], req["token"], str(req["amount"])
    if not _is_address(user) or kind not in ("deposit", "withdraw") or token not in RELAY_TOKENS:
        raise ValueError("Anfrage nicht erlaubt")
    addr, dec = RELAY_TOKENS[token]
    base = {"user": user, "recipient": user, "refundTo": user, "tradeType": "EXACT_INPUT"}
    if kind == "deposit":
        return {**base, "originChainId": RELAY_BSC_CHAIN, "originCurrency": addr, "amount": _units(amount, dec),
                "destinationChainId": RELAY_HL_CHAIN, "destinationCurrency": RELAY_PERPS_USDC}
    return {**base, "originChainId": RELAY_HL_CHAIN, "originCurrency": RELAY_PERPS_USDC, "amount": _units(amount, 8),
            "destinationChainId": RELAY_BSC_CHAIN, "destinationCurrency": addr, "protocolVersion": "v2"}


def relay_call(method: str, path: str, payload=None) -> tuple[int, bytes]:
    import json
    import urllib.error
    import urllib.request

    headers = {"Content-Type": "application/json"}
    if os.getenv("RELAY_API_KEY"):
        headers["x-api-key"] = os.getenv("RELAY_API_KEY").strip()
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(RELAY_API + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except Exception as e:  # Netzwerkfehler
        return 502, json.dumps({"message": str(e)}).encode()


def relay_request(kind: str, body, call=relay_call) -> tuple[int, bytes]:
    """quote, post (Unterschrift an Relay) oder status. Alles andere wird abgelehnt."""
    import json
    import re
    from urllib.parse import quote

    if hl_network() != "mainnet":
        return 400, b'{"message": "Einzahlen per Klick gibt es nur mit Echtgeld (HL_NETWORK=mainnet)."}'
    try:
        if kind == "quote":
            if not os.getenv("RELAY_API_KEY"):
                return 503, json.dumps({"message": "Der Relay-Schlüssel fehlt noch auf dem Server."}).encode()
            return call("POST", "/quote/v2", relay_quote_body(body))
        if kind == "post":
            ok = (isinstance(body, dict) and set(body) == {"endpoint", "body", "signature"}
                  and body["endpoint"] in RELAY_POST_ENDPOINTS and isinstance(body["body"], dict)
                  and isinstance(body["signature"], str) and re.fullmatch(r"0x[0-9a-fA-F]{130}", body["signature"]))
            if not ok:
                raise ValueError("Anfrage nicht erlaubt")
            return call("POST", body["endpoint"] + "?signature=" + body["signature"], body["body"])
        if kind == "status":
            if not (isinstance(body, dict) and set(body) == {"requestId"}
                    and re.fullmatch(r"0x[0-9a-fA-F]{1,128}", str(body["requestId"]))):
                raise ValueError("Anfrage nicht erlaubt")
            return call("GET", "/intents/status/v3?requestId=" + quote(body["requestId"]))
    except ValueError as e:
        return 400, json.dumps({"message": str(e)}).encode()
    return 404, b'{"message": "unbekannt"}'


def hl_post(path: str, payload: dict, network: str) -> tuple[int, bytes]:
    import json
    import urllib.error
    import urllib.request

    req = urllib.request.Request(HL_API[network] + path, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except Exception as e:  # Netzwerkfehler
        return 502, json.dumps({"error": str(e)}).encode()


# Stablecoins in der eigenen Wallet (immer echte Netze, nur Lesen über öffentliche RPCs)
CHAIN_RPC = {"bsc": "https://bsc-dataseed.bnbchain.org", "arbitrum": "https://arb1.arbitrum.io/rpc"}
CHAIN_TOKENS = (
    ("bsc_usdt", "bsc", "0x55d398326f99059fF775485246999027B3197955", 18),
    ("bsc_usdc", "bsc", "0x8AC76a51cc950d9822D68b83fE1Ad97B32Cd580d", 18),
    ("arb_usdc", "arbitrum", "0xaf88d065e77c8cC2239327C5EDb3A432268e5831", 6),
)


def _rpc_post(url: str, payload: dict):
    import json
    import urllib.request

    req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=8) as r:
        return json.loads(r.read())


def chain_balances(user: str, post=_rpc_post) -> dict:
    """USDT/USDC-Guthaben einer Adresse auf BNB Chain und Arbitrum (balanceOf, nur Lesen)."""
    if not _is_address(user):
        raise ValueError("keine gültige Adresse")
    data = "0x70a08231" + user[2:].lower().rjust(64, "0")
    out = {}
    for key, chain, token, decimals in CHAIN_TOKENS:
        try:
            r = post(CHAIN_RPC[chain], {"jsonrpc": "2.0", "id": 1, "method": "eth_call",
                                        "params": [{"to": token, "data": data}, "latest"]})
            out[key] = int(r["result"], 16) / 10 ** decimals
        except Exception:
            out[key] = None
    return out


_WALLET_JS = r"""
var NET = document.getElementById('wallet').dataset.net, BASE = location.pathname.replace(/wallet$/, '');
var addr = null;
function $(id) { return document.getElementById(id); }
function money(v) { return Number(v).toLocaleString('de-DE', { minimumFractionDigits: 2, maximumFractionDigits: 2 }); }
function signed(v) { v = Number(v); return (v > 0 ? '+' : '') + money(v); }
function esc(t) { var d = document.createElement('div'); d.textContent = t; return d.innerHTML; }
function msg(t, bad) { var m = $('w-msg'); m.textContent = t; m.className = 'w-msg ' + (bad ? 'down' : 'up'); }
function api(path, body) {
  return fetch(BASE + 'hl/' + path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
    .then(function (r) { return r.json().then(function (j) { if (!r.ok) throw new Error(j && (j.response || j.error || j.message) || r.status); return j; }); });
}
function show(a) {
  addr = a; try { localStorage.setItem('hl_addr', a); } catch (e) {}
  $('w-off').hidden = true; chipShow(); load();
}
function connect() {
  if (!window.ethereum) { msg('Keine Wallet gefunden. Öffne das Dashboard im Browser der MetaMask-App oder installiere MetaMask/Rabby.', true); return; }
  window.ethereum.request({ method: 'eth_requestAccounts' }).then(function (acc) { show(acc[0]); })
    .catch(function (e) { msg('Verbinden abgebrochen: ' + (e.message || e), true); });
}
function disconnect() { addr = null; try { localStorage.removeItem('hl_addr'); } catch (e) {} $('w-off').hidden = false; chipShow(); }
function loadChain() {
  ['bsc_usdt', 'bsc_usdc', 'arb_usdc', 'chain_sum'].forEach(function (k) { $('w-' + k).textContent = '…'; });
  api('balances', { user: addr }).then(function (b) {
    var sum = 0, any = false;
    ['bsc_usdt', 'bsc_usdc', 'arb_usdc'].forEach(function (k) {
      if (b[k] === null || b[k] === undefined) { $('w-' + k).textContent = '?'; return; }
      sum += Number(b[k]); any = true; $('w-' + k).textContent = money(b[k]);
    });
    $('w-chain_sum').textContent = any ? money(sum) + ' $' : '–';
  }).catch(function () { $('w-chain_sum').textContent = 'nicht abrufbar'; });
}
function load() {
  if (!addr) return;
  loadChain(); liveLoad();
  api('info', { type: 'clearinghouseState', user: addr }).then(function (s) {
    var m = s.marginSummary || {}, pos = (s.assetPositions || []).map(function (p) { return p.position; });
    var upnl = pos.reduce(function (t, p) { return t + Number(p.unrealizedPnl || 0); }, 0);
    $('w-value').textContent = money(m.accountValue || 0) + ' $';
    // Sicher auszahlbar: offene Trades behalten doppelt so viel Sicherheit (Margin) wie nötig
    var free = Number(s.withdrawable || 0), safe = Math.max(0, Math.min(free, Number(m.accountValue || 0) - 2 * Number(m.totalMarginUsed || 0)));
    $('w-free').textContent = money(safe) + ' $'; $('w-max').textContent = money(free) + ' $';
    $('w-upnl').textContent = signed(upnl) + ' $'; $('w-upnl').className = 'v ' + (upnl > 0 ? 'up' : upnl < 0 ? 'down' : '');
    $('w-npos').textContent = pos.length;
  }).catch(function (e) { msg('Konnte Hyperliquid nicht erreichen: ' + (e.message || e), true); });
  api('info', { type: 'userNonFundingLedgerUpdates', user: addr, startTime: 0 }).then(function (rows) {
    // Relay bucht über Überweisungen (send/internalTransfer), nicht als deposit/withdraw
    var me = addr.toLowerCase();
    rows = (rows || []).filter(function (r) { return r.delta && /^(deposit|withdraw|send|internalTransfer|spotTransfer)$/.test(r.delta.type); }).reverse().slice(0, 30);
    $('w-ledger').innerHTML = rows.length ? '<table><tr><th>Datum</th><th>Art</th><th>Betrag</th></tr>' + rows.map(function (r) {
      var x = r.delta, d = new Date(r.time);
      var dep = x.type === 'deposit' || (x.type !== 'withdraw' && String(x.destination || '').toLowerCase() === me);
      var amt = Math.abs(Number(x.usdc || x.usdcValue || x.amount || 0));
      return '<tr><td>' + d.toLocaleDateString('de-DE') + ' ' + d.toLocaleTimeString('de-DE', { hour: '2-digit', minute: '2-digit' }) +
        '</td><td class="' + (dep ? 'up' : 'down') + '">' + (dep ? 'Einzahlung' : 'Auszahlung') + '</td><td><b>' + (dep ? '+' : '−') +
        money(amt) + ' $</b></td></tr>'; }).join('') + '</table>'
      : '<p class="muted" style="margin:0">Noch keine Ein- oder Auszahlungen.</p>';
  }).catch(function () { $('w-ledger').innerHTML = '<p class="muted">Verlauf gerade nicht abrufbar.</p>'; });
}
// ---- Ein- und Auszahlen per Klick über Relay ----
var rq = null, TOKENS = { bsc_usdt: 'USDT (BEP20)', bsc_usdc: 'USDC (BEP20)' };
document.addEventListener('click', function (e) {
  var b = e.target.closest('.seg button'); if (!b) return;
  var seg = b.parentNode; seg.querySelectorAll('button').forEach(function (x) { x.classList.toggle('on', x === b); });
  $(seg.dataset.for).value = b.dataset.v; relayLabels();
});
function rmsg(t, bad) { var m = $('r-msg'); m.textContent = t; m.className = 'w-msg ' + (bad ? 'down' : 'up'); }
function sleep(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }
function relayKind() { return $('r-dir').value; }
function relayLabels() {
  var dep = relayKind() === 'deposit', tk = TOKENS[$('r-token').value];
  $('r-from').textContent = dep ? tk + ' aus deiner Wallet (BNB Chain)' : 'USDC von Hyperliquid';
  $('r-to').textContent = dep ? 'USDC auf Hyperliquid' : tk + ' in deine Wallet (BNB Chain)';
  $('r-quote').hidden = true; $('r-go').hidden = true; rq = null;
}
async function relayQuote(ev) {
  ev.preventDefault();
  if (!addr) { rmsg('Erst Wallet verbinden.', true); return; }
  var amount = $('r-amount').value.replace(',', '.').trim();
  if (!/^\d+(\.\d{1,6})?$/.test(amount) || Number(amount) < 5) { rmsg('Bitte mindestens 5 eingeben.', true); return; }
  rmsg('Hole Angebot …');
  try {
    rq = await api('relay/quote', { user: addr, kind: relayKind(), token: $('r-token').value, amount: amount });
    var d = rq.details || {}, out = d.currencyOut || {}, f = rq.fees || {}, fee = 0;
    ['gas', 'relayer', 'app'].forEach(function (k) { if (f[k] && f[k].amountUsd) fee += Number(f[k].amountUsd); });
    $('r-out').textContent = (out.amountFormatted ? Number(out.amountFormatted).toLocaleString('de-DE', { maximumFractionDigits: 4 }) : '?') + ' ' + ((out.currency || {}).symbol || '');
    $('r-fee').textContent = money(fee) + ' $';
    $('r-time').textContent = d.timeEstimate ? 'etwa ' + Math.max(1, Math.round(d.timeEstimate / 60)) + ' Min.' : 'etwa 1 bis 5 Min.';
    $('r-quote').hidden = false; $('r-go').hidden = false; rmsg('');
  } catch (e) { rq = null; rmsg('Kein Angebot: ' + (e.message || e), true); }
}
function hexChain(id) { return '0x' + Number(id).toString(16); }
async function ensureChain(id) {
  var cur = parseInt(await window.ethereum.request({ method: 'eth_chainId' }), 16);
  if (cur === Number(id)) return;
  await window.ethereum.request({ method: 'wallet_switchEthereumChain', params: [{ chainId: hexChain(id) }] });
}
async function waitReceipt(hash) {
  for (var i = 0; i < 120; i++) {
    var r = await window.ethereum.request({ method: 'eth_getTransactionReceipt', params: [hash] });
    if (r) { if (r.status === '0x0') throw new Error('Transaktion fehlgeschlagen'); return r; }
    await sleep(2000);
  }
  throw new Error('Transaktion noch nicht bestätigt');
}
function splitSig(sig) { return { r: '0x' + sig.slice(2, 66), s: '0x' + sig.slice(66, 130), v: parseInt(sig.slice(130, 132), 16) }; }
async function signTyped(domain, types, primaryType, message) {
  var t = Object.assign({}, types);
  if (!t.EIP712Domain) t.EIP712Domain = [{ name: 'name', type: 'string' }, { name: 'version', type: 'string' }, { name: 'chainId', type: 'uint256' }, { name: 'verifyingContract', type: 'address' }]
    .filter(function (f) { return domain[f.name] !== undefined; });
  return window.ethereum.request({ method: 'eth_signTypedData_v4', params: [addr, JSON.stringify({ domain: domain, types: t, primaryType: primaryType, message: message })] });
}
async function relayItem(step, item, n, total) {
  var data = item.data || {}, label = 'Schritt ' + n + ' von ' + total + ': ';
  var cid = parseInt(await window.ethereum.request({ method: 'eth_chainId' }), 16);
  if (step.kind === 'signature') {
    var sg = data.sign, post = data.post, body = Object.assign({}, post.body);
    rmsg(label + 'bitte in der Wallet unterschreiben …');
    var dom = Object.assign({}, sg.domain); if (dom.chainId !== undefined) dom.chainId = cid;
    if (body.signatureChainId !== undefined) body.signatureChainId = typeof body.signatureChainId === 'number' ? cid : hexChain(cid);
    var sig = sg.signatureKind === 'eip191'
      ? await window.ethereum.request({ method: 'personal_sign', params: [sg.message, addr] })
      : await signTyped(dom, sg.types, sg.primaryType, sg.value);
    await api('relay/post', { endpoint: post.endpoint, body: body, signature: sig });
    return;
  }
  if (data.action) {  // Hyperliquid-Übertrag an Relay
    var p = Object.assign({}, data.action.parameters);
    rmsg(label + 'bitte in der Wallet unterschreiben …');
    var s2 = await signTyped({ name: 'HyperliquidSignTransaction', version: '1', chainId: cid, verifyingContract: '0x0000000000000000000000000000000000000000' },
      data.eip712Types, data.eip712PrimaryType, p);
    var action = Object.assign({ type: data.action.type, signatureChainId: hexChain(cid) }, p);
    var r = await api('exchange', { action: action, nonce: data.nonce, signature: splitSig(s2) });
    if (!r || r.status !== 'ok') throw new Error('Hyperliquid hat abgelehnt: ' + JSON.stringify(r && r.response || r));
    return;
  }
  await ensureChain(data.chainId);
  rmsg(label + 'bitte in der Wallet bestätigen …');
  var tx = { from: addr, to: data.to, data: data.data || '0x', value: '0x0' };
  if (data.value) tx.value = '0x' + BigInt(data.value).toString(16);
  if (data.gas) tx.gas = '0x' + BigInt(data.gas).toString(16);
  var hash = await window.ethereum.request({ method: 'eth_sendTransaction', params: [tx] });
  rmsg(label + 'warte auf Bestätigung der Blockchain …');
  await waitReceipt(hash);
}
async function relayGo() {
  if (!rq || !rq.steps) return;
  var kind = relayKind(), amt = $('r-amount').value, steps = rq.steps, items = [], reqId = null;
  if (!confirm((kind === 'deposit' ? 'Einzahlen: ' : 'Auszahlen: ') + amt + ' ' + TOKENS[$('r-token').value] +
      '\nDu bekommst etwa ' + $('r-out').textContent + ' (Gebühren ' + $('r-fee').textContent + ').\n\nFortfahren?')) return;
  steps.forEach(function (st) { (st.items || []).forEach(function (it) { if (it.status !== 'complete') items.push([st, it]); if (st.requestId) reqId = st.requestId; }); });
  $('r-go').disabled = true;
  try {
    for (var i = 0; i < items.length; i++) await relayItem(items[i][0], items[i][1], i + 1, items.length);
    rmsg('Gesendet. Warte, bis das Geld ankommt …');
    for (var k = 0; reqId && k < 150; k++) {
      var st = await api('relay/status', { requestId: reqId }).catch(function () { return {}; });
      if (st.status === 'success') { rmsg('Fertig! Das Geld ist angekommen.'); break; }
      if (st.status === 'failure' || st.status === 'refund') { rmsg('Relay meldet: ' + st.status + '. Das Geld geht an deine Wallet zurück.', true); break; }
      await sleep(4000);
    }
    rq = null; $('r-quote').hidden = true; $('r-go').hidden = true; setTimeout(load, 3000);
  } catch (e) { rmsg('Abgebrochen: ' + (e.message || e), true); }
  $('r-go').disabled = false;
}
// ---- Echtgeld-Handel: Bot freigeben, starten, stoppen, Not-Aus ----
var LV = null;
function lmsg(t, bad) { var m = $('l-msg'); m.textContent = t; m.className = 'w-msg ' + (bad ? 'down' : 'up'); }
function short(a) { return a ? a.slice(0, 6) + '…' + a.slice(-4) : ''; }
function liveLoad() {
  return Promise.all([api('live/status', { user: addr }), api('info', { type: 'extraAgents', user: addr }).catch(function () { return []; })])
    .then(function (r) {
      LV = r[0];
      LV.approved = !!LV.agent && (r[1] || []).some(function (a) { return String(a.address).toLowerCase() === LV.agent.toLowerCase(); });
      liveRender();
    }).catch(function (e) { $('l-body').innerHTML = '<p class="muted" style="margin:0">Echtgeld-Status gerade nicht abrufbar.</p>'; });
}
function liveRender() {
  var s = LV, other = s.busy, on = s.enabled;
  var h = '<div class="l-head"><span class="l-pill ' + (on ? 'on' : '') + '">' + (on ? 'Läuft' : 'Aus') + '</span>' +
    '<span class="muted">' + (on ? 'Der Bot handelt mit deinem Guthaben auf Hyperliquid, mit denselben Regeln wie das Übungskonto.'
      : 'Der Bot handelt nur auf dem Übungskonto.') + '</span></div>';
  h += '<ol class="l-steps"><li class="' + (s.approved ? 'done' : '') + '"><b>Bot freigeben</b> · ' +
    (s.approved ? 'erledigt (Bot ' + esc(short(s.agent)) + ', darf nur handeln, nie auszahlen)'
      : '<button class="btn btn-sm" type="button" onclick="liveApprove()">In der Wallet freigeben</button>') + '</li>';
  h += '<li class="' + (on ? 'done' : '') + '"><b>Echtgeld-Handel</b> · ' + (on
      ? '<button class="btn btn-sm btn-ghost" type="button" onclick="liveSwitch(\'stop\')">Ausschalten</button>'
      : '<button class="btn btn-sm" type="button" onclick="liveSwitch(\'start\')"' + (s.approved && !other ? '' : ' disabled') + '>Einschalten</button>') + '</li></ol>';
  if (other) h += '<p class="down" style="margin:6px 0">Der Bot handelt gerade für eine andere Wallet.</p>';
  var rows = s.positions.map(function (p) {
    return '<tr><td>' + esc(p.coin) + '</td><td class="' + (p.side > 0 ? 'up' : 'down') + '">' + (p.side > 0 ? 'Long' : 'Short') +
      '</td><td>' + money(p.entry) + '</td><td>' + money(p.stop) + '</td><td>' + money(p.entry * p.qty) + ' $</td></tr>'; }).join('');
  h += '<h3 class="w-sub">Offene Echtgeld-Positionen</h3>' + (rows ? '<table><tr><th>Coin</th><th>Seite</th><th>Einstieg</th><th>Stop</th><th>Größe</th></tr>' + rows + '</table>'
    : '<p class="muted" style="margin:0">Keine.</p>');
  if (s.positions.length) h += '<p style="margin:10px 0 0"><button class="btn btn-sm btn-danger" type="button" onclick="livePanic()">Not-Aus: alles schließen</button></p>';
  if (s.count) h += '<h3 class="w-sub">Echtgeld-Trades</h3><p style="margin:0 0 6px">' + s.count + (s.count === 1 ? ' Trade' : ' Trades') + ', Ergebnis <b class="' + (s.pnl >= 0 ? 'up' : 'down') + '">' + signed(s.pnl) + ' $</b></p>' +
    '<table><tr><th>Coin</th><th>Seite</th><th>Kurs</th><th>Ergebnis</th></tr>' + s.trades.map(function (t) {
      return '<tr><td>' + esc(t.coin) + '</td><td>' + (t.side > 0 ? 'Long' : 'Short') + '</td><td>' + money(t.entry) + ' → ' + money(t.exit) +
        '</td><td class="' + (t.pnl > 0 ? 'up' : 'down') + '">' + signed(t.pnl) + ' $</td></tr>'; }).join('') + '</table>';
  $('l-body').innerHTML = h;
}
async function liveApprove() {
  try {
    var st = await api('live/agent', {});
    var cid = parseInt(await window.ethereum.request({ method: 'eth_chainId' }), 16), nonce = Date.now();
    var m = { hyperliquidChain: NET === 'mainnet' ? 'Mainnet' : 'Testnet', agentAddress: st.agent, agentName: 'tradingbot', nonce: nonce };
    lmsg('Bitte in der Wallet unterschreiben … (erlaubt dem Bot nur das Handeln)');
    var sig = await signTyped({ name: 'HyperliquidSignTransaction', version: '1', chainId: cid, verifyingContract: '0x0000000000000000000000000000000000000000' },
      { 'HyperliquidTransaction:ApproveAgent': [{ name: 'hyperliquidChain', type: 'string' }, { name: 'agentAddress', type: 'address' },
        { name: 'agentName', type: 'string' }, { name: 'nonce', type: 'uint64' }] }, 'HyperliquidTransaction:ApproveAgent', m);
    var r = await api('exchange', { action: Object.assign({ type: 'approveAgent', signatureChainId: hexChain(cid) }, m), nonce: nonce, signature: splitSig(sig) });
    if (!r || r.status !== 'ok') throw new Error(JSON.stringify(r && r.response || r));
    lmsg('Bot freigegeben. Er kann jetzt handeln, aber nichts auszahlen.'); liveLoad();
  } catch (e) { lmsg('Freigabe abgebrochen: ' + (e.message || e), true); }
}
function liveSwitch(kind) {
  if (kind === 'start' && !confirm('Echtgeld-Handel einschalten? Der Bot handelt dann mit deinem Guthaben auf Hyperliquid.')) return;
  api('live/' + kind, { user: addr }).then(function (s) {
    lmsg(kind === 'start' ? 'Eingeschaltet. Der Bot prüft alle 30 Sekunden und handelt beim nächsten Signal.'
      : 'Ausgeschaltet. Keine neuen Trades; offene Positionen betreut der Bot weiter bis zum Stop.'); liveLoad();
  }).catch(function (e) { lmsg(e.message || e, true); });
}
function livePanic() {
  if (!confirm('Not-Aus: Alle Echtgeld-Positionen sofort zum Marktpreis schließen und den Handel ausschalten?')) return;
  api('live/panic', { user: addr }).then(function () { lmsg('Not-Aus gesendet. Der Bot schließt alles innerhalb von ca. 30 Sekunden.'); setTimeout(liveLoad, 35000); })
    .catch(function (e) { lmsg(e.message || e, true); });
}
try { var saved = localStorage.getItem('hl_addr'); if (saved) show(saved); } catch (e) {}
if (window.ethereum && window.ethereum.on) window.ethereum.on('accountsChanged', function (a) { if (a && a[0]) show(a[0]); else disconnect(); });
"""


def render_wallet(title: str, network: str | None = None) -> str:
    net = network or hl_network()
    app = HL_APP[net]
    badge = ('<span class="live" style="background:linear-gradient(135deg,#f59e0b,#ef4444)">TESTNETZ · Spielgeld</span>'
             if net == "testnet" else '<span class="live">ECHTGELD</span>')
    if net == "mainnet":
        relay = """<form onsubmit="relayQuote(event)" class="w-form">
<input type="hidden" id="r-dir" value="deposit"><input type="hidden" id="r-token" value="bsc_usdt">
<div class="seg" data-for="r-dir"><button type="button" class="on" data-v="deposit">Einzahlen</button><button type="button" data-v="withdraw">Auszahlen</button></div>
<div class="seg seg-sm" data-for="r-token"><button type="button" class="on" data-v="bsc_usdt">USDT <small>BEP20</small></button><button type="button" data-v="bsc_usdc">USDC <small>BEP20</small></button></div>
<label>Betrag <span class="muted">(mindestens 5)</span><input id="r-amount" inputmode="decimal" placeholder="z. B. 20" autocomplete="off"
oninput="document.getElementById('r-quote').hidden=true;document.getElementById('r-go').hidden=true"></label>
<p class="legend" style="margin:0">Von: <b id="r-from">USDT (BEP20) aus deiner Wallet (BNB Chain)</b><br>Nach: <b id="r-to">USDC auf Hyperliquid</b></p>
<button class="btn" type="submit">Angebot holen</button></form>
<div id="r-quote" hidden class="stats" style="max-width:440px;grid-template-columns:repeat(3,1fr)">
<div><div class="v" id="r-out">–</div><div class="l">Du bekommst</div></div><div><div class="v" id="r-fee">–</div><div class="l">Gebühren</div></div>
<div><div class="v" id="r-time">–</div><div class="l">Dauer</div></div></div>
<p><button class="btn" type="button" id="r-go" hidden onclick="relayGo()">Jetzt ausführen</button></p>
<p id="r-msg" class="w-msg"></p>
<p class="legend">Läuft über die Bridge Relay. Du bestätigst nur in deiner Wallet: Einzahlen braucht eine Freigabe (nur beim ersten Mal)
und eine Überweisung, dafür etwas BNB für die Gebühr. Auszahlen braucht zwei Unterschriften und kein BNB.</p>"""
    else:
        relay = f"""<p class="muted" style="margin:0">Ein- und Auszahlen per Klick gibt es nur mit Echtgeld, weil die Bridge kein Testnetz kennt.
Spielgeld holst du dir im <a href="{app}/drip" target="_blank" rel="noopener">Hyperliquid-Testnetz (Faucet)</a>.</p>"""
    body = f"""<section class="card" id="wallet" data-net="{net}"><h2>Hyperliquid-Wallet</h2>
<p style="margin:0">{badge} Dein Geld liegt auf <b>deiner</b> Wallet-Adresse auf der Hyperliquid-Blockchain.
Nur du kannst auszahlen, der Bot kann nur handeln. Dein Schlüssel bleibt in deiner Wallet, der Server sieht ihn nie.</p>
<div id="w-off" style="margin-top:12px"><button class="btn" type="button" onclick="connect()">Wallet verbinden</button>
<p class="legend">Funktioniert mit MetaMask oder Rabby. Am iPhone das Dashboard im Browser der MetaMask-App öffnen.</p></div>
<p id="w-msg" class="w-msg"></p></section>
<section class="card kpis wkpis"><div class="kpi"><div class="v" id="w-value">–</div><div class="l">Guthaben auf Hyperliquid</div></div>
<div class="wbal" title="USDT und USDC in deiner Wallet, direkt von der Blockchain"><div class="wb-l">In deiner Wallet</div>
<div class="wb-v" id="w-chain_sum">–</div>
<div class="wb-d"><span>USDT <b id="w-bsc_usdt">–</b></span><span>USDC <b id="w-bsc_usdc">–</b></span><span>Arb <b id="w-arb_usdc">–</b></span></div></div>
<div class="kpi" title="So viel kannst du abheben, ohne offene Trades zu gefährden: Sie behalten doppelt so viel Sicherheit, wie Hyperliquid verlangt. „Max.“ ist die technische Obergrenze."><div class="v" id="w-free">–</div><div class="l">Sicher auszahlbar · max. <span id="w-max">–</span></div></div>
<div class="kpi"><div class="v" id="w-upnl">–</div><div class="l">Offene Positionen</div></div>
<div class="kpi"><div class="v" id="w-npos">–</div><div class="l">Anzahl Positionen</div></div></section>
<section class="card" id="live"><h2>Echtgeld-Handel</h2><div id="l-body"><p class="muted" style="margin:0">Erst Wallet verbinden.</p></div>
<p id="l-msg" class="w-msg"></p></section>
<section class="card"><h2>Ein- und Auszahlungen</h2>{relay}
<h3 class="w-sub">Verlauf</h3><div id="w-ledger"><p class="muted" style="margin:0">Erst Wallet verbinden.</p></div></section>"""
    return _page(title, "wallet", body, script=_WALLET_JS, reload=False)


class LiveView(PaperAccount):
    """Echtgeld-Konto (data/live.db) zum Anzeigen: Trades und Positionen von dort,
    Kontostand vom Bot gespeichert, Kurse und Marktdaten vom Übungskonto."""

    def __init__(self, live_db: str, paper_db: str, wallet: str | None = None):
        from tradingbot.hyperliquid import FEE_PCT

        super().__init__(live_db, 0.0, FEE_PCT)
        self.paper = PaperAccount(paper_db)
        account = PaperAccount.get_state(self, "live:account")
        # Nur die Wallet, für die der Bot handelt, sieht die Zahlen; alle anderen sehen 0
        self.visible = bool(account and wallet and account.lower() == wallet.lower())

    def positions(self):
        return super().positions() if self.visible else {}

    def trades(self):
        return super().trades() if self.visible else []

    @property
    def balance(self) -> float:
        raw = PaperAccount.get_state(self, "live:balance")
        return float(raw) if raw and self.visible else 0.0

    @property
    def start_equity(self) -> float:
        raw = PaperAccount.get_state(self, "live:start_equity")
        return float(raw) if raw and self.visible else self.balance

    def get_state(self, key: str) -> str | None:
        return PaperAccount.get_state(self, key) if key.startswith("live:") else self.paper.get_state(key)

    def close_db(self) -> None:
        self.paper.close_db()
        super().close_db()


@dataclass
class Bot:
    """Ein Konto im Dashboard. Der erste Bot liegt unter /, jeder weitere unter /<slug>/."""
    slug: str
    label: str           # Name im Umschalter, z. B. "Krypto" oder "Gold"
    title: str           # Seitentitel, z. B. "Gold-Bot"
    db_path: str
    start_equity: float
    fee_pct: float
    coins: list[str] = field(default_factory=list)
    timeframe: str = "1h"
    timeframes: dict[str, str] = field(default_factory=dict)  # Coin → Zeitrahmen, wenn er abweicht
    aliases: list[str] = field(default_factory=list)          # alte Adressen, z. B. /gold
    live: bool = False        # Echtgeld-Ansicht (db_path = data/live.db)
    candles_db: str = ""      # Kerzen fürs Chart, wenn nicht in db_path (Echtgeld: vom Übungskonto)
    configs: dict = field(default_factory=dict)  # Coin → Config, für EMA-Linie und Long/Short-Freigabe im Chart
    learned: set = field(default_factory=set)    # Coins, für die "Selbst lernen" die Einstellung ändern kann

    def prefix(self, first: bool) -> str:
        return "" if first else f"/{self.slug}"

    def add_coins(self, slug: str, coins: list[str], timeframe: str, cfg=None) -> None:
        """Ein zweiter Bot mit demselben Konto (z. B. Gold): seine Coins erscheinen hier mit."""
        self.coins += [c for c in coins if c not in self.coins]
        if cfg is not None:
            self.configs.update({c: cfg for c in coins})
        self.timeframes.update({c: timeframe for c in coins if timeframe != self.timeframe})
        self.aliases.append(slug)


PAGES = ("/", "/index.html", "/chart", "/trades", "/trades.csv", "/wallet")


def route(bots: list[Bot], path: str) -> tuple[Bot, str] | None:
    """Welcher Bot und welche Seite zu einem Pfad gehört, None = gibt es nicht."""
    for bot in bots[1:]:
        p = bot.prefix(False)
        if path == p or path.startswith(p + "/"):
            sub = path[len(p):] or "/"
            return (bot, sub) if sub in PAGES else None
    for bot in bots:
        for slug in bot.aliases:  # alte Lesezeichen wie /gold/ führen ins gemeinsame Konto
            p = f"/{slug}"
            if path == p or path.startswith(p + "/"):
                sub = path[len(p):] or "/"
                return (bot, sub) if sub in PAGES else None
    return (bots[0], path) if path in PAGES else None


def bot_switch(bots: list[Bot], current: Bot) -> str:
    if len(bots) < 2:
        return ""
    links = "".join(
        f'<a href="{b.prefix(i == 0) or "/"}" class="{"on" if b is current else ""}">{html.escape(b.label)}</a>'
        for i, b in enumerate(bots))
    return f'<nav class="tabs bots">{links}</nav>'


def _strategies(bot: Bot, account, er_out: dict | None = None) -> dict:
    """Coin → Strategie(n), mit denen dieses Konto gerade handelt (gelernte Einstellung eingerechnet).
    er_out: wird mit Coin → (btc_er_min, er_period) gefüllt."""
    from tradingbot import learn

    out = {}
    for coin, cfg in bot.configs.items():
        try:
            if coin in bot.learned:
                cfg = learn.effective(cfg, account, "live" if bot.live else "paper")
        except Exception:  # kaputte gespeicherte Einstellung: dann config.yaml zeigen
            pass
        cfg = cfg.for_coin(coin)  # eigene Einstellung dieses Coins aus dem Selbst-Lernen
        out[coin] = cfg.strategy
        if er_out is not None:
            er_out[coin] = (cfg.risk.btc_er_min, cfg.risk.er_period)
    return out


def page_for(bots: list[Bot], bot: Bot, path: str, query: dict, wallet: str | None = None) -> tuple[str, str]:
    """(Inhalt, Content-Type) einer Seite. Links zeigen beim zweiten Bot auf /<slug>/…"""

    def arg(name):
        return query.get(name, [None])[0]

    account = LiveView(bot.db_path, bot.candles_db, wallet) if bot.live else PaperAccount(bot.db_path, bot.start_equity, bot.fee_pct)
    hidden = bot.live and not account.visible
    try:
        if path == "/chart":
            candles = CandleStore(bot.candles_db or bot.db_path)
            try:
                trade = arg("trade")
                er_settings: dict = {}
                strategies = _strategies(bot, account, er_settings)
                page = render_chart(account, candles, bot.coins, bot.timeframe, arg("coin"), arg("range"), bot.title,
                                    trade_id=int(trade) if trade and trade.isdigit() else None,
                                    timeframes=bot.timeframes, strategies=strategies, er_settings=er_settings)
            finally:
                candles.close()
        elif path == "/trades":
            page = render_trades(account, bot.title, arg("coin"), arg("side"), arg("result"), arg("p"))
        elif path == "/wallet":
            page = render_wallet(bot.title)
        elif path == "/trades.csv":
            return (trades_csv(filter_trades(account.trades(), arg("coin"), arg("side"), arg("result"), arg("p"))),
                    "text/csv; charset=utf-8")
        else:
            page = render(account, bot.title, arg("p"), extras=not bot.live)
    finally:
        account.close_db()
    if bot.live:
        page = page.replace("Live · Übungskonto", "Echtgeld · Hyperliquid", 1).replace("<body", "<body data-live", 1)
        if hidden and path != "/wallet":
            note = ('<section class="card"><p style="margin:0"><b>Verbinde oben rechts deine Wallet</b>, um deine Echtgeld-Daten zu sehen. '
                    'Angezeigt werden nur die Daten der Wallet, für die der Bot handelt.</p></section>')
            page = page.replace("</header>", "</header>" + note, 1)
    prefix = bot.prefix(bot is bots[0])
    if prefix:
        page = page.replace('href="/', f'href="{prefix}/').replace("href='/", f"href='{prefix}/")
    page = page.replace("<!--bots-->", bot_switch(bots, bot), 1)
    return page, "text/html; charset=utf-8"


def learn_action(action: str, paper_db: str, live_db: str, wallet: str | None) -> tuple[int, str]:
    """Knöpfe der Karte „Selbst lernen“. Alles, was das Echtgeld betrifft, nur mit der
    Wallet, für die der Bot handelt."""
    from tradingbot import learn

    if action in ("accept", "revert-live"):
        live = PaperAccount(live_db, 0.0)
        try:
            owner = live.get_state("live:account")
        finally:
            live.close_db()
        if owner and (not wallet or wallet.lower() != owner.lower()):
            return 403, "Fürs Echtgeld bitte zuerst oben rechts die Wallet verbinden, für die der Bot handelt."
    acc = PaperAccount(paper_db, 0.0)
    try:
        if action == "accept":
            learn.accept(acc)
        elif action == "reject":
            learn.reject(acc)
        else:
            learn.revert(acc, action.split("-")[1])
    finally:
        acc.close_db()
    return 200, "ok"


SESSION_COOKIE = "tb_session"
SESSION_DAYS = 30


def session_token(password: str, now: int | None = None) -> str:
    """Anmelde-Cookie: Ablaufzeit plus Unterschrift mit dem Passwort.
    Ein neues Passwort macht alle alten Anmeldungen ungültig."""
    expires = _now(now) + SESSION_DAYS * 86400
    sig = hmac.new(password.encode(), str(expires).encode(), "sha256").hexdigest()
    return f"{expires}.{sig}"


def session_valid(token: str, password: str, now: int | None = None) -> bool:
    expires, _, sig = token.partition(".")
    if not expires.isdigit() or int(expires) < _now(now):
        return False
    good = hmac.new(password.encode(), expires.encode(), "sha256").hexdigest()
    return hmac.compare_digest(sig, good)


def login_page(title: str, error: bool = False, next_url: str = "/") -> str:
    msg = '<p class="down" style="margin:0 0 12px">Falsches Passwort. Bitte nochmal versuchen.</p>' if error else ""
    return f"""<!doctype html>
<html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<script>try {{ if (localStorage.getItem('theme') === 'dark') document.documentElement.setAttribute('data-theme', 'dark'); }} catch (e) {{}}</script>
<title>Anmelden · {html.escape(title)}</title>{_ICON_LINKS}
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
<style>{_CSS}
body.lp {{ padding-left:0 !important }}
/* waagerecht mittig, senkrecht in der Mitte der oberen Bildschirmhälfte */
body.lp main {{ max-width:none; min-height:100vh; min-height:100dvh; box-sizing:border-box; padding:0 16px;
  display:grid; grid-template-rows:50vh 1fr; grid-template-rows:50dvh 1fr; justify-items:center; align-items:center }}
.login {{ width:100%; max-width:380px; margin:0 }}
@media (max-height:560px) {{ body.lp main {{ grid-template-rows:auto; align-items:start; padding-top:16px }} }}
.login input {{ width:100%; box-sizing:border-box; font:inherit; font-size:16px; padding:12px 14px; border-radius:12px; border:0;
  outline:1px solid var(--line); background:var(--glass); color:var(--text); margin:0 0 12px }}
.login button {{ width:100%; font:inherit; font-weight:600; font-size:16px; padding:12px; border:0; border-radius:12px; color:#fff; cursor:pointer;
  background:linear-gradient(90deg,#4f46e5,#06b6d4) }}
</style></head><body class="lp"><main>
<section class="card login">
<header class="top"><div class="logo">{_LOGO}</div><div><h1>{html.escape(title)}</h1><div class="sub">Bitte anmelden</div></div></header>
{msg}<form method="post" action="/login"><input type="hidden" name="next" value="{html.escape(next_url)}">
<input type="password" name="password" placeholder="Passwort" autocomplete="current-password" autofocus required>
<button type="submit">Anmelden</button></form>
</section></main></body></html>"""


def _safe_next(url: str) -> str:
    return url if url.startswith("/") and not url.startswith("//") and "\\" not in url else "/"


def serve(db_path: str | None = None, start_equity: float = 10_000.0, fee_pct: float = 0.1, port: int = 8080,
          password: str | None = None, title: str = "Trading-Bot", host: str = "127.0.0.1",
          coins: list[str] | None = None, timeframe: str = "1h", bots: list[Bot] | None = None,
          live_db: str = "data/live.db") -> None:
    """Mit bots: mehrere Konten in einem Dashboard, oben umschaltbar."""
    password = password if password is not None else os.getenv("DASHBOARD_PASSWORD")
    bots = bots or [Bot("main", title, title, db_path, start_equity, fee_pct, coins or [], timeframe)]

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            url = urlparse(self.path)
            icon = static_file(url.path)
            if icon is not None:
                body, kind = icon
                self.send_response(200)
                self.send_header("Content-Type", kind)
                self.send_header("Cache-Control", "public, max-age=604800")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if password:
                if url.path == "/login":
                    return self._send(200, login_page(title, next_url=_safe_next(parse_qs(url.query).get("next", ["/"])[0])))
                if url.path.endswith("/logout"):
                    return self._redirect("/login", f"{SESSION_COOKIE}=; Max-Age=0; Path=/; HttpOnly; Secure; SameSite=Lax")
                if not self._authorized():
                    return self._redirect("/login?next=" + quote(_safe_next(self.path)))
            found = route(bots, url.path)
            if found is None:
                self.send_response(404)
                self.end_headers()
                return
            bot, path = found
            jar = SimpleCookie()
            try:
                jar.load(self.headers.get("Cookie", ""))
            except Exception:
                pass
            wallet = jar["hl_addr"].value if "hl_addr" in jar and _is_address(jar["hl_addr"].value) else None
            page, content_type = page_for(bots, bot, path, parse_qs(url.query), wallet)
            if password:
                page = page.replace("<!--logout-->", _LOGOUT, 1)
            csv = path == "/trades.csv"
            self._send(200, page, content_type, csv)

        def do_POST(self):  # noqa: N802
            path = urlparse(self.path).path
            if "/hl/live/" in path and path.rsplit("/", 1)[1] in ("status", "agent", "start", "stop", "panic"):
                return self._hyperliquid("live-" + path.rsplit("/", 1)[1])
            if "/hl/relay/" in path and path.rsplit("/", 1)[1] in ("quote", "post", "status"):
                return self._hyperliquid("relay-" + path.rsplit("/", 1)[1])
            if path.endswith("/hl/info") or path.endswith("/hl/exchange") or path.endswith("/hl/balances"):
                return self._hyperliquid(path.rsplit("/", 1)[1])
            if path.startswith("/learn/") and path.rsplit("/", 1)[1] in ("accept", "reject", "revert-paper", "revert-live"):
                return self._learn(path.rsplit("/", 1)[1])
            if not password or path != "/login":
                self.send_response(404)
                self.end_headers()
                return
            length = min(int(self.headers.get("Content-Length") or 0), 4096)
            form = parse_qs(self.rfile.read(length).decode("utf-8", "replace"))
            given = form.get("password", [""])[0]
            next_url = _safe_next(form.get("next", ["/"])[0])
            if hmac.compare_digest(given.encode(), password.encode()):
                return self._redirect(next_url, f"{SESSION_COOKIE}={session_token(password)}; Max-Age={SESSION_DAYS * 86400}; "
                                                "Path=/; HttpOnly; Secure; SameSite=Lax")
            time.sleep(1)  # bremst Durchprobieren von Passwörtern
            self._send(401, login_page(title, error=True, next_url=next_url))

        def _learn(self, action: str):
            if password and not self._authorized():
                return self._redirect("/login")
            jar = SimpleCookie()
            try:
                jar.load(self.headers.get("Cookie", ""))
            except Exception:
                pass
            wallet = jar["hl_addr"].value if "hl_addr" in jar else None
            code, msg = learn_action(action, bots[0].db_path, live_db, wallet)
            if code != 200:
                return self._send(code, _page(title, "overview", f'<section class="card"><p style="margin:0">{html.escape(msg)}</p>'
                                                                 '<p><a href="/">Zurück zur Übersicht</a></p></section>'))
            self._redirect("/")

        def _hyperliquid(self, kind: str):
            import json

            if password and not self._authorized():
                return self._send(401, '{"error": "nicht angemeldet"}', "application/json")
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(min(length, 8192)) or b"null")
            except ValueError:
                body = None
            if kind.startswith("live-"):
                code, out = live_request(kind[5:], body, live_db)
                return self._send(code, json.dumps(out), "application/json")
            if kind.startswith("relay-"):
                code, data = relay_request(kind[6:], body)
                return self._send(code, data.decode("utf-8", "replace"), "application/json")
            if kind == "balances":
                if not isinstance(body, dict) or set(body) != {"user"} or not _is_address(body.get("user")):
                    return self._send(400, '{"error": "Anfrage nicht erlaubt"}', "application/json")
                return self._send(200, json.dumps(chain_balances(body["user"])), "application/json")
            net = hl_network()
            if kind == "info":
                ok = hl_info_allowed(body)
            else:
                from tradingbot.hyperliquid import agent_address
                ok = hl_exchange_allowed(body, net, agent_address(live_db))
            if not ok:
                return self._send(400, '{"error": "Anfrage nicht erlaubt"}', "application/json")
            code, data = hl_post("/" + kind, body, net)
            self._send(code, data.decode("utf-8", "replace"), "application/json")

        def _send(self, code: int, page: str, content_type: str = "text/html; charset=utf-8", csv: bool = False):
            body = page.encode("utf-8-sig" if csv else "utf-8")
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            if csv:
                self.send_header("Content-Disposition", 'attachment; filename="trades.csv"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _redirect(self, where: str, cookie: str | None = None):
            self.send_response(303)
            self.send_header("Location", where)
            if cookie:
                self.send_header("Set-Cookie", cookie)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _authorized(self) -> bool:
            jar = SimpleCookie()
            try:
                jar.load(self.headers.get("Cookie", ""))
            except Exception:
                return False
            morsel = jar.get(SESSION_COOKIE)
            return bool(morsel) and session_valid(morsel.value, password)

        def log_message(self, *args):
            pass

    print(f"Dashboard läuft auf http://localhost:{port}  (Strg+C beendet)")
    ThreadingHTTPServer((host, port), Handler).serve_forever()
