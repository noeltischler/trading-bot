"""Einfacher Kerzen-Backtest mit Gebühren, Trailing-Stop und Kontorisiko.

Annahmen (bewusst vorsichtig):
- Einstieg zur Eröffnung der Kerze nach dem Signal.
- Liegt der Stop innerhalb einer Kerze, wird er dort ausgeführt; öffnet die Kerze
  schon jenseits des Stops (Kurslücke), zum schlechteren Eröffnungskurs.
- Der Stop wird erst nach Abschluss einer Kerze nachgezogen, nie innerhalb derselben.
- Ein Gegensignal schließt die offene Position und dreht sie.
- Gebühren/Spread werden pro Seite als Prozent vom Handelswert abgezogen.
- Sicherheitsregeln wie live: Tagesverlust-Grenze, Risiko-Bremse nach Verlusten,
  Obergrenze für den Positionswert, Stop und Trailing optional nach ATR.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import pandas as pd

from tradingbot.events import event_near
from tradingbot.indicators import atr, efficiency_ratio
from tradingbot.position import Position
from tradingbot.strategy import FLAT, StrategyParams, has_cooldown_strategy, signals


@dataclass
class BacktestParams:
    start_equity: float = 10_000.0
    risk_pct: float = 0.75
    stop_pct: float = 1.0
    trail_pct: float = 1.0
    fee_pct: float = 0.05  # pro Seite, inkl. Spread
    stop_atr: float = 0.0          # >0: Stop-Abstand = stop_atr × ATR statt stop_pct
    trail_atr: float = 0.0         # >0: Trailing-Abstand = trail_atr × ATR statt trail_pct
    take_profit_r: float = 0.0     # >0: Gewinnziel = so viel mal der Stop-Abstand
    max_position_pct: float = 0.0  # >0: Positionswert höchstens so viel % vom Konto
    daily_loss_limit_pct: float = 0.0  # >0: nach so viel % Verlust am Tag keine neuen Trades
    drawdown_brake_pct: float = 0.0    # >0: Risiko halbieren, solange Konto so viel % unter Höchststand
    event_pause_hours: float = 0.0     # >0: so viele Stunden vor und nach wichtigen Wirtschaftsterminen keine neuen Trades
    cooldown_hours: float = 0.0        # >0: nach einem Verlust-Stop so viele Stunden kein neuer Trade auf dem Coin
    cooldown_risk_factor: float = 0.5  # Risiko-Faktor für Pausen-Strategien (cooldown_only) während der Pause
    btc_er_min: float = 0.0            # >0: Seitwärts-Stopp, keine neuen Trades bei BTC-Effizienz bis zu diesem Wert
    er_period: int = 20


def entry_risk(bp, equity: float, peak: float, day_start: float, now: float | None = None) -> float:
    """Risiko für einen neuen Trade in % (0 = gerade nicht handeln)."""
    if bp.event_pause_hours > 0 and now is not None and event_near(now, bp.event_pause_hours, bp.event_pause_hours):
        return 0.0
    if bp.daily_loss_limit_pct > 0 and equity <= day_start * (1 - bp.daily_loss_limit_pct / 100):
        return 0.0
    if bp.drawdown_brake_pct > 0 and equity < peak * (1 - bp.drawdown_brake_pct / 100):
        return bp.risk_pct / 2
    return bp.risk_pct


def in_cooldown(bp, last_loss_stop: float | None, now: float) -> bool:
    """True, solange nach dem letzten Verlust-Stop dieses Coins die Pause läuft.
    Nach einer Stop-Serie (z. B. alle Shorts bei einem Sprung nach oben ausgestoppt)
    springt der Bot so nicht sofort wieder in denselben Zickzack-Markt."""
    return bool(bp.cooldown_hours > 0 and last_loss_stop is not None
                and now - last_loss_stop < bp.cooldown_hours * 3600)


def sideways_stop(bp, df: pd.DataFrame):
    """True je Kerze, wenn der Seitwärts-Stopp greift (Bitcoin bewegt sich im Zickzack).
    None, wenn aus oder keine Bitcoin-Kurse (Spalte btc_close) vorhanden sind."""
    if bp.btc_er_min <= 0 or "btc_close" not in df:
        return None
    er = efficiency_ratio(df["btc_close"], bp.er_period)
    return (~(er > bp.btc_er_min)).to_numpy()


def atr_pcts(bp, atr_value: float, price: float) -> tuple[float, float]:
    """Stop- und Trailing-Abstand in % für einen neuen Trade. Trailing 0 heißt:
    der Position keinen eigenen Abstand geben, sondern trail_pct der Config nutzen."""
    stop, trail = bp.stop_pct, 0.0
    if atr_value == atr_value and atr_value > 0:  # nicht NaN
        if bp.stop_atr > 0:
            stop = bp.stop_atr * atr_value / price * 100
        if bp.trail_atr > 0:
            trail = bp.trail_atr * atr_value / price * 100
    return stop, trail


@dataclass
class Trade:
    side: int
    entry_time: int
    entry: float
    exit_time: int
    exit: float
    qty: float
    pnl: float
    reason: str


@dataclass
class Result:
    trades: list[Trade]
    equity: pd.Series
    params: BacktestParams = field(repr=False)

    def summary(self) -> dict:
        return summarize([t.pnl for t in self.trades], self.equity, self.params.start_equity)


def kelly_pct(pnls: list[float]) -> float | None:
    """Kelly-Kriterium: f = W - (1 - W) / R mit Trefferquote W und Verhältnis
    R = Ø Gewinn / Ø Verlust. Gibt den Anteil in % zurück, None bei zu wenig Daten.
    Negativ heißt: Die Strategie hat keinen Vorteil."""
    wins = [p for p in pnls if p > 0]
    losses = [-p for p in pnls if p <= 0]
    if len(pnls) < 10 or not wins or not losses or sum(losses) == 0:
        return None
    w = len(wins) / len(pnls)
    r = (sum(wins) / len(wins)) / (sum(losses) / len(losses))
    return round(100 * (w - (1 - w) / r), 1)


def summarize(pnls: list[float], equity: pd.Series, start_equity: float) -> dict:
    n = len(pnls)
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    dd = (equity / equity.cummax() - 1).min() if len(equity) else 0.0
    return {
        "trades": n,
        "win_rate_pct": round(100 * len(wins) / n, 1) if n else 0.0,
        "return_pct": round(100 * (equity.iloc[-1] / start_equity - 1), 2) if len(equity) else 0.0,
        "max_drawdown_pct": round(100 * dd, 2),
        "profit_factor": round(sum(wins) / -sum(losses), 2) if losses and sum(losses) < 0 else None,
        "avg_trade": round(sum(pnls) / n, 2) if n else 0.0,
        "kelly_pct": kelly_pct(pnls),
    }


def run(
    df: pd.DataFrame,
    bp: BacktestParams | None = None,
    sp: StrategyParams | None = None,
    sig: pd.Series | None = None,
    cool_sig: pd.Series | None = None,
) -> Result:
    """sig: optional fertige Signale (1/0/-1) statt der Standardstrategie.
    cool_sig: Signale der Pausen-Strategien (cooldown_only); ohne sig aus sp berechnet."""
    bp = bp or BacktestParams()
    df = df.reset_index(drop=True)
    if sig is None:
        sp_ = sp or StrategyParams()
        sig = signals(df, sp_)
        if cool_sig is None and has_cooldown_strategy(sp_):
            cool_sig = signals(df, sp_, cooldown=True)
    sig = sig.to_numpy()
    csig = cool_sig.to_numpy() if cool_sig is not None else None
    o, h, l, c, t = (df[k].to_numpy() for k in ("open", "high", "low", "close", "time"))
    a = atr(df).to_numpy()
    chop = sideways_stop(bp, df)

    equity = peak = day_start = bp.start_equity
    day = None
    trades: list[Trade] = []
    curve = []
    pos: Position | None = None
    last_loss_stop = None  # Zeitpunkt des letzten Verlust-Stops (für cooldown_hours)

    def close(i: int, price: float, reason: str) -> None:
        nonlocal equity, pos, peak, last_loss_stop
        pnl = pos.pnl(price, bp.fee_pct)
        if reason == "stop" and pnl < 0:
            last_loss_stop = int(t[i])
        equity += pnl
        peak = max(peak, equity)
        trades.append(Trade(pos.side, int(pos.opened_at), pos.entry, int(t[i]), price, pos.qty, pnl, reason))
        pos = None

    for i in range(1, len(df)):
        if t[i] // 86400 != day:
            day, day_start = t[i] // 86400, equity
        # In der Pause nach einem Verlust-Stop gelten nur die Pausen-Strategien (kleiner)
        cooling = in_cooldown(bp, last_loss_stop, t[i])
        prev = (csig[i - 1] if csig is not None else FLAT) if cooling else sig[i - 1]
        # Signal der Vorkerze zur Eröffnung dieser Kerze umsetzen
        if prev != FLAT:
            if pos and pos.side != prev:
                close(i, o[i], "signal")
            risk = entry_risk(bp, equity, peak, day_start, t[i])
            if cooling:
                risk *= bp.cooldown_risk_factor
            elif chop is not None and chop[i - 1]:
                risk = 0.0  # Seitwärts-Stopp: keine neuen Trades (Pausen-Strategien sind ausgenommen)
            if pos is None and risk > 0:
                stop_pct, trail_pct = atr_pcts(bp, a[i - 1], o[i])
                pos = Position.open("", int(prev), o[i], equity, risk, stop_pct, int(t[i]),
                                    bp.take_profit_r, trail_pct, bp.max_position_pct)

        if pos:
            hit = pos.on_candle(o[i], h[i], l[i], bp.trail_pct)
            if hit is not None:
                close(i, hit, pos.hit_reason(hit))

        open_pnl = (c[i] - pos.entry) * pos.qty * pos.side if pos else 0.0
        curve.append((t[i], equity + open_pnl))

    if pos:
        close(len(df) - 1, c[-1], "end")
        curve[-1] = (t[-1], equity)

    eq = pd.Series([v for _, v in curve], index=[k for k, _ in curve], dtype=float)
    return Result(trades, eq, bp)
