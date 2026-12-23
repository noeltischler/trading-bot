"""Einstiegssignale. Drei Strategie-Arten, wählbar über StrategyParams.kind:

- "ema":      Trendfolge. Long, wenn die schnelle EMA über die langsame kreuzt, der
              Kurs über der Trend-EMA liegt und der RSI nicht überkauft ist.
- "breakout": Ausbruch. Long, wenn der Schlusskurs das Hoch der letzten
              `lookback` Kerzen überschreitet und der Kurs über der Trend-EMA liegt.
- "meanrev":  Gegenbewegung. Long, wenn der RSI unter `rsi_low` fällt, während der
              Kurs über der Trend-EMA liegt (Rücksetzer im Aufwärtstrend).
- "wedge":    Keil- und Dreieck-Ausbruch. Durch die Hoch- und Tiefpunkte der letzten
              `lookback` Kerzen wird je eine Trendlinie gelegt. Laufen die Linien
              zusammen (Keil oder Dreieck), gilt: Long, wenn der Schlusskurs über die
              fallende obere Linie ausbricht (fallender Keil, absteigendes oder
              symmetrisches Dreieck); Short, wenn er unter die steigende untere Linie
              fällt (steigender Keil, aufsteigendes Dreieck). Ohne Trend-EMA-Filter.
- "fvg":      Fair Value Gap (Smart Money Concepts). Eine Lücke entsteht, wenn das
              Tief einer Kerze über dem Hoch der vorletzten liegt (mindestens
              fvg_min_atr × ATR groß). Long, wenn der Kurs später in die Lücke
              zurückläuft und über ihrer Unterkante schließt (höchstens lookback
              Kerzen nach der Lücke). Mit Trend-EMA-Filter, wenn use_trend.
- "supertrend": Trendfolge mit dem Supertrend-Indikator (ATR st_period, Faktor
              st_factor). Long, wenn er auf Aufwärtstrend dreht.
- "fib":      Fibonacci-Rücksetzer („Golden Pocket“). Im Aufwärtstrend vom Tief zum
              Hoch der letzten lookback Kerzen: Long, wenn der Kurs bis unter die
              61,8-%-Marke zurückfällt, aber über der 78,6-%-Marke schließt.
- "squeeze":  Bollinger-Squeeze. Die Bandbreite (Bollinger 20, 2 Standardabweichungen)
              war vor Kurzem die engste der letzten lookback Kerzen (ruhiger Markt).
              Long, wenn der Kurs danach über das obere Band ausbricht.
- "sweep":    Liquiditäts-Sweep („Turtle Soup“). Long, wenn eine Kerze unter das
              Tief der letzten lookback Kerzen sticht, aber wieder darüber schließt
              (Stopps abgeholt, Ausbruch gescheitert). Mit Trend-EMA-Filter, wenn use_trend.
- "holygrail": „Holy Grail“ nach Linda Raschke. Bei starkem Trend (ADX über 30, oder
              adx_min) und steigender EMA fast (20): Long, wenn die letzte Kerze die EMA
              berührt hat und der Kurs über ihr Hoch steigt. Im Backtest 2026 bei Krypto
              auf 4h ohne Vorteil, nur zum Vergleich enthalten.

Mehrere Strategien lassen sich kombinieren (Liste statt einzelner Parameter): Es zählt
das Signal der ersten Strategie, die auf dieser Kerze eines hat.

Short jeweils spiegelverkehrt. Signale sind Ereignisse (nur auf der Kerze, auf der
die Bedingung neu eintritt). Das Signal gilt beim Schluss einer Kerze; gehandelt
wird zur Eröffnung der nächsten.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from tradingbot.indicators import adx, atr, ema, macd_hist, rsi, supertrend

LONG, FLAT, SHORT = 1, 0, -1
KINDS = ("ema", "breakout", "meanrev", "wedge", "fvg", "supertrend", "fib", "sweep", "squeeze", "holygrail", "candle")


@dataclass
class StrategyParams:
    kind: str = "ema"
    fast: int = 20
    slow: int = 50
    trend: int = 200
    lookback: int = 20           # breakout: Hoch/Tief der letzten N Kerzen; wedge: Länge des Musters
    pivot: int = 2               # wedge: Hoch-/Tiefpunkt = Extrem über pivot Kerzen links und rechts
    rsi_period: int = 14
    rsi_max_long: float = 70.0   # ema: nicht kaufen, wenn schon überkauft
    rsi_min_short: float = 30.0  # ema: nicht shorten, wenn schon überverkauft
    rsi_low: float = 30.0        # meanrev: überverkauft
    rsi_high: float = 70.0       # meanrev: überkauft
    allow_short: bool = True
    use_trend: bool = True       # fvg, fib, sweep: nur mit dem Trend (Kurs über/unter Trend-EMA)
    atr_period: int = 14
    fvg_min_atr: float = 0.5     # fvg: Mindestgröße der Lücke in ATR
    st_period: int = 10          # supertrend: ATR-Länge
    st_factor: float = 3.0       # supertrend: Bandabstand in ATR
    volume_ratio: float = 0.0    # alle: nur Signale mit Volumen über volume_ratio × Ø der letzten 20 Kerzen (0 = aus)
    # Bestätigung durch Indikatoren (alle Strategien, 0/False = aus)
    ema_filter: int = 0          # Long nur über, Short nur unter dieser EMA (z. B. 50)
    adx_min: float = 0.0         # nur bei Trendstärke ADX über diesem Wert (z. B. 20)
    macd_confirm: bool = False   # Long nur bei MACD-Histogramm > 0, Short < 0
    rsi_confirm: bool = False    # Long nicht bei RSI > rsi_max_long, Short nicht bei RSI < rsi_min_short
    btc_filter: int = 0          # Long nur, wenn Bitcoin über seiner EMA dieser Länge liegt, Short nur darunter
                                 # (z. B. 200). Braucht die Spalte btc_close, siehe with_btc.
    range_adx: float = 0.0       # Seitwärts-Erkennung: liegt der ADX des Coins unter diesem Wert (z. B. 20),
                                 # hat der Markt keinen Trend. Dann gelten Trend-, EMA- und BTC-Filter nicht,
                                 # die Strategie darf in beide Richtungen handeln (0 = aus).
    fg_mode: str = ""            # Fear & Greed: "" aus, "contrarian" (bei extremer Angst kein Short,
                                 # bei extremer Gier kein Long) oder "follow" (umgekehrt).
                                 # Braucht die Spalte fear_greed, siehe sentiment.with_fear_greed.
    fg_low: float = 25.0         # bis hierhin gilt: extreme Angst
    fg_high: float = 75.0        # ab hier gilt: extreme Gier
    adx_max: float = 0.0         # nur bei schwachem Trend: ADX unter diesem Wert (z. B. 25, 0 = aus)
    cooldown_only: bool = False  # Strategie handelt nur, solange der Coin nach einem Verlust-Stop
                                 # in der Pause ist (risk.cooldown_hours), mit kleinerer Größe
                                 # (risk.cooldown_risk_factor). Sonst wird sie ignoriert.

    def __post_init__(self):
        if self.kind not in KINDS:
            raise ValueError(f"Unbekannte Strategie '{self.kind}'. Erlaubt: {KINDS}")
        if self.fg_mode not in ("", "contrarian", "follow"):
            raise ValueError("fg_mode muss leer, 'contrarian' oder 'follow' sein.")

    def _name(self) -> str:
        if self.kind == "ema":
            return f"EMA {self.fast}/{self.slow}"
        if self.kind == "breakout":
            return f"Ausbruch {self.lookback}"
        if self.kind == "wedge":
            return f"Keil {self.lookback}"
        if self.kind == "fvg":
            return f"FVG {self.fvg_min_atr:g}"
        if self.kind == "supertrend":
            return f"Supertrend {self.st_factor:g}"
        if self.kind == "fib":
            return f"Fibonacci {self.lookback}"
        if self.kind == "sweep":
            return f"Sweep {self.lookback}"
        if self.kind == "squeeze":
            return f"Squeeze {self.lookback}"
        if self.kind == "holygrail":
            return f"Holy Grail {self.fast}"
        if self.kind == "candle":
            return f"Kerzen {self.lookback}" + (" (Pause)" if self.cooldown_only else "")
        period = "" if self.rsi_period == 14 else f"-{self.rsi_period}"
        return f"RSI{period} {self.rsi_low:g}/{self.rsi_high:g}"

    def label(self) -> str:
        name = self._name()
        return f"{name} ~{self.range_adx:g}" if self.range_adx > 0 else name


def _rising(cond: pd.Series) -> pd.Series:
    """True nur auf der Kerze, auf der cond von False zu True wechselt."""
    return cond & ~cond.shift(fill_value=False)


def _line(xs: list[int], ys: list[float]) -> tuple[float, float]:
    """Ausgleichsgerade y = a + b*x durch die Punkte (kleinste Quadrate)."""
    x, y = np.asarray(xs, dtype=float), np.asarray(ys, dtype=float)
    xm, ym = x.mean(), y.mean()
    b = float(((x - xm) * (y - ym)).sum() / ((x - xm) ** 2).sum())
    return ym - b * xm, b


def wedge_lines(df: pd.DataFrame, lookback: int, pivot: int = 2) -> pd.DataFrame:
    """Obere und untere Trendlinie je Kerze, nur aus Wissen bis zu dieser Kerze.

    Ein Hochpunkt ist eine Kerze, deren Hoch das höchste von pivot Kerzen links
    und rechts ist. Er steht also erst pivot Kerzen später fest und wird erst ab
    dann benutzt (kein Blick in die Zukunft). Pro Kerze zählen die Hoch- und
    Tiefpunkte der letzten lookback Kerzen, mindestens je zwei.
    Spalten: upper, lower (Linienwert auf dieser Kerze), upper_slope, lower_slope.
    """
    high, low = df["high"].to_numpy(), df["low"].to_numpy()
    n, win = len(df), 2 * pivot + 1
    is_high = df["high"].rolling(win, center=True).max().to_numpy() == high
    is_low = df["low"].rolling(win, center=True).min().to_numpy() == low
    out = np.full((n, 4), np.nan)
    highs: list[int] = []
    lows: list[int] = []
    last_key, lines = None, None
    for i in range(n):
        j = i - pivot  # Kandidat, der mit Kerze i bestätigt wird
        if j >= pivot:
            if is_high[j]:
                highs.append(j)
            if is_low[j]:
                lows.append(j)
        while highs and highs[0] <= i - lookback:
            highs.pop(0)
        while lows and lows[0] <= i - lookback:
            lows.pop(0)
        hs, ls = highs, lows
        if len(hs) < 2 or len(ls) < 2:
            continue
        key = (hs[0], hs[-1], len(hs), ls[0], ls[-1], len(ls))
        if key != last_key:  # Linien ändern sich nur mit neuen oder wegfallenden Punkten
            last_key, lines = key, (_line(hs, high[hs]), _line(ls, low[ls]))
        (au, bu), (al, bl) = lines
        out[i] = (au + bu * i, al + bl * i, bu, bl)
    return pd.DataFrame(out, columns=["upper", "lower", "upper_slope", "lower_slope"], index=df.index)


def fvg_retests(df: pd.DataFrame, min_atr: float, max_age: int, atr_period: int = 14) -> tuple[np.ndarray, np.ndarray]:
    """Kerzen, auf denen der Kurs in eine offene Fair Value Gap zurückläuft und hält.

    Bullische Lücke auf Kerze i: Tief[i] > Hoch[i-2]; Zone = Hoch[i-2] bis Tief[i].
    Sie gilt ab der nächsten Kerze, höchstens max_age Kerzen lang. Long-Treffer:
    Tief berührt die Oberkante, Schluss bleibt über der Unterkante. Schließt der Kurs
    unter der Zone, ist sie verbraucht. Jede Zone löst höchstens einmal aus.
    Bärisch spiegelverkehrt. Gibt zwei Bool-Arrays (long, short) zurück.
    """
    high, low, close = (df[k].to_numpy() for k in ("high", "low", "close"))
    a = atr(df, atr_period).to_numpy()
    n = len(df)
    long_, short = np.zeros(n, dtype=bool), np.zeros(n, dtype=bool)
    bulls: list[tuple[int, float, float]] = []  # (Entstehung, unten, oben)
    bears: list[tuple[int, float, float]] = []
    for i in range(n):
        bulls = [z for z in bulls if i - z[0] <= max_age]
        bears = [z for z in bears if i - z[0] <= max_age]
        keep = []
        for z in bulls:
            _, bottom, top = z
            if close[i] < bottom:
                continue  # durchbrochen
            if low[i] <= top:
                long_[i] = True  # Rücklauf in die Lücke, Schluss darüber
                continue
            keep.append(z)
        bulls = keep
        keep = []
        for z in bears:
            _, bottom, top = z
            if close[i] > top:
                continue
            if high[i] >= bottom:
                short[i] = True
                continue
            keep.append(z)
        bears = keep
        if i >= 2 and not np.isnan(a[i]):
            if low[i] - high[i - 2] >= min_atr * a[i] and low[i] > high[i - 2]:
                bulls.append((i, high[i - 2], low[i]))
            if low[i - 2] - high[i] >= min_atr * a[i] and high[i] < low[i - 2]:
                bears.append((i, high[i], low[i - 2]))
    return long_, short


def fib_pullbacks(df: pd.DataFrame, lookback: int) -> tuple[np.ndarray, np.ndarray]:
    """Rücksetzer in den Bereich 61,8 bis 78,6 % der letzten Bewegung.

    Bewegung = Tief und Hoch der lookback Kerzen VOR der aktuellen. Long: das Tief
    lag vor dem Hoch (Aufwärtsbewegung), die aktuelle Kerze sticht unter die
    61,8-%-Marke und schließt über der 78,6-%-Marke. Short spiegelverkehrt.
    """
    from numpy.lib.stride_tricks import sliding_window_view

    high, low, close = (df[k].to_numpy() for k in ("high", "low", "close"))
    n = len(df)
    long_, short = np.zeros(n, dtype=bool), np.zeros(n, dtype=bool)
    if n <= lookback:
        return long_, short
    hw, lw = sliding_window_view(high, lookback), sliding_window_view(low, lookback)
    # Fenster k umfasst Kerzen k .. k+lookback-1 und gilt für Kerze i = k+lookback
    hi_pos, lo_pos = hw.argmax(axis=1), lw.argmin(axis=1)
    hi, lo = hw.max(axis=1), lw.min(axis=1)
    i = np.arange(lookback, n)
    hi, lo, hi_pos, lo_pos = hi[: len(i)], lo[: len(i)], hi_pos[: len(i)], lo_pos[: len(i)]
    rng = hi - lo
    up_move, down_move = lo_pos < hi_pos, hi_pos < lo_pos
    l618, l786 = hi - 0.618 * rng, hi - 0.786 * rng
    long_[i] = up_move & (low[i] <= l618) & (close[i] >= l786) & (close[i] <= hi)
    s618, s786 = lo + 0.618 * rng, lo + 0.786 * rng
    short[i] = down_move & (high[i] >= s618) & (close[i] <= s786) & (close[i] >= lo)
    return long_, short


def candle_patterns(df: pd.DataFrame) -> tuple[pd.Series, pd.Series]:
    """Umkehr-Kerzen: (bullish, bearish).
    bullish: Hammer, Bullish Engulfing oder Morning Star; bearish: Shooting Star,
    Bearish Engulfing oder Evening Star. Nur Daten bis zur jeweiligen Kerze."""
    o, h, l, c = df["open"], df["high"], df["low"], df["close"]
    body = (c - o).abs()
    rng = (h - l).replace(0, np.nan)
    upper = h - np.maximum(o, c)
    lower = np.minimum(o, c) - l
    hammer = (lower >= 2 * body) & (upper <= 0.3 * body + 0.1 * rng) & (body > 0.05 * rng)
    star = (upper >= 2 * body) & (lower <= 0.3 * body + 0.1 * rng) & (body > 0.05 * rng)
    po, pc = o.shift(), c.shift()
    bull_eng = (c > o) & (pc < po) & (c >= po) & (o <= pc)
    bear_eng = (c < o) & (pc > po) & (c <= po) & (o >= pc)
    o2, c2, b1 = o.shift(2), c.shift(2), body.shift()
    morning = (c2 < o2) & (b1 < 0.5 * (c2 - o2).abs()) & (c > o) & (c > (o2 + c2) / 2)
    evening = (c2 > o2) & (b1 < 0.5 * (c2 - o2).abs()) & (c < o) & (c < (o2 + c2) / 2)
    return (hammer | bull_eng | morning).fillna(False), (star | bear_eng | evening).fillna(False)


def with_btc(df: pd.DataFrame, btc: pd.DataFrame) -> pd.DataFrame:
    """Hängt den Bitcoin-Schlusskurs zur selben Zeit als Spalte btc_close an
    (für btc_filter). Fehlende Zeiten bekommen den letzten bekannten Kurs."""
    b = btc.set_index("time")["close"]
    out = df.copy()
    out["btc_close"] = b.reindex(df["time"]).ffill().to_numpy()
    return out


def uses_btc(p: "StrategyParams | tuple | list") -> bool:
    return any(x.btc_filter > 0 for x in p) if isinstance(p, (list, tuple)) else p.btc_filter > 0


def uses_fear_greed(p: "StrategyParams | tuple | list") -> bool:
    return any(x.fg_mode for x in p) if isinstance(p, (list, tuple)) else bool(p.fg_mode)


def label(p: "StrategyParams | tuple | list") -> str:
    """Name einer Strategie oder einer Kombination, z. B. 'Keil 80 + Sweep 50'."""
    return " + ".join(x.label() for x in p) if isinstance(p, (list, tuple)) else p.label()


def uses_trend_ema(p: StrategyParams) -> bool:
    """Braucht die Strategie den Kurs des Coins über (Long) bzw. unter (Short) seiner Trend-EMA?"""
    return p.kind in ("ema", "breakout", "meanrev") or (
        p.kind in ("fvg", "fib", "sweep", "squeeze", "holygrail") and p.use_trend)


def allowed_sides(df: pd.DataFrame, p: StrategyParams) -> tuple[pd.Series, pd.Series]:
    """Richtungsfilter einer Strategie je Kerze, ohne das Einstiegsmuster selbst:
    (darf Long eröffnen, darf Short eröffnen). Berücksichtigt Trend-EMA des Coins,
    ema_filter, BTC-Filter, Seitwärts-Erkennung (range_adx) und allow_short, genau
    wie signals(). Fürs Chart im Dashboard."""
    close = df["close"]
    side = (adx(df) < p.range_adx).fillna(False) if p.range_adx > 0 else pd.Series(False, index=df.index)
    long_ = pd.Series(True, index=df.index)
    short = pd.Series(True, index=df.index)
    if uses_trend_ema(p):
        t = ema(close, p.trend)
        long_, short = long_ & ((close > t) | side), short & ((close < t) | side)
    if p.ema_filter > 0:
        e = ema(close, p.ema_filter)
        long_, short = long_ & ((close > e) | side), short & ((close < e) | side)
    if p.btc_filter > 0 and "btc_close" in df:
        b = df["btc_close"]
        e = ema(b, p.btc_filter)
        long_, short = long_ & ((b > e) | side), short & ((b < e) | side)
    if not p.allow_short:
        short = pd.Series(False, index=df.index)
    return long_, short


def _pick(p, cooldown: bool) -> list:
    """Strategien für den normalen Betrieb oder (cooldown=True) für die Pause nach einem Verlust-Stop."""
    return [x for x in (p if isinstance(p, (list, tuple)) else [p]) if x.cooldown_only == cooldown]


def has_cooldown_strategy(p) -> bool:
    return bool(_pick(p, True))


def last_signal(df: pd.DataFrame, p: "StrategyParams | tuple | list", cooldown: bool = False) -> tuple[int, str]:
    """Signal der letzten Kerze und der Name der Strategie, die es ausgelöst hat
    (bei mehreren die erste in der Liste, wie in signals). cooldown=True: nur die
    Strategien mit cooldown_only, sonst nur die übrigen."""
    for one in _pick(p, cooldown):
        sig = int(signals(df, one, cooldown=cooldown).iloc[-1])
        if sig != FLAT:
            return sig, one.label()
    return FLAT, ""


def signals(df: pd.DataFrame, p: "StrategyParams | tuple | list | None" = None, cooldown: bool = False) -> pd.Series:
    """cooldown=False: Signale der normalen Strategien; True: nur der Strategien mit
    cooldown_only (für die Pause nach einem Verlust-Stop)."""
    if isinstance(p, (list, tuple)) or (p is not None and p.cooldown_only != cooldown):
        out = pd.Series(FLAT, index=df.index)
        for one in reversed(_pick(p, cooldown)):  # die erste Strategie in der Liste hat Vorrang
            sig = signals(df, one, cooldown)
            out = sig.where(sig != FLAT, out)
        return out
    p = p or StrategyParams()
    close = df["close"]
    trend = ema(close, p.trend)
    up, down = close > trend, close < trend
    # Seitwärtsphase (schwacher Trend): Richtungsfilter aufheben, beide Seiten erlaubt
    side = (adx(df) < p.range_adx).fillna(False) if p.range_adx > 0 else pd.Series(False, index=df.index)
    up, down = up | side, down | side

    if p.kind == "ema":
        fast, slow, r = ema(close, p.fast), ema(close, p.slow), rsi(close, p.rsi_period)
        ready = fast.notna() & slow.notna() & trend.notna() & r.notna()
        above = fast > slow
        long_ = ready & _rising(above) & up & (r < p.rsi_max_long)
        short = ready & _rising(~above & fast.notna() & slow.notna()) & down & (r > p.rsi_min_short)
    elif p.kind == "breakout":
        prev_high = df["high"].rolling(p.lookback).max().shift()
        prev_low = df["low"].rolling(p.lookback).min().shift()
        ready = prev_high.notna() & trend.notna()
        long_ = ready & _rising(close > prev_high) & up
        short = ready & _rising(close < prev_low) & down
    elif p.kind == "wedge":
        w = wedge_lines(df, p.lookback, p.pivot)
        converging = (w.upper_slope < w.lower_slope) & (w.upper > w.lower)
        long_ = converging & (w.upper_slope < 0) & _rising(close > w.upper)
        short = converging & (w.lower_slope > 0) & _rising(close < w.lower)
    elif p.kind == "fvg":
        lo, sh = fvg_retests(df, p.fvg_min_atr, p.lookback, p.atr_period)
        long_, short = pd.Series(lo, index=df.index), pd.Series(sh, index=df.index)
        if p.use_trend:
            long_, short = long_ & up, short & down
    elif p.kind == "supertrend":
        st = supertrend(df, p.st_period, p.st_factor)
        long_ = _rising(st == 1) & (st.shift() == -1)
        short = _rising(st == -1) & (st.shift() == 1)
    elif p.kind == "fib":
        lo, sh = fib_pullbacks(df, p.lookback)
        long_, short = _rising(pd.Series(lo, index=df.index)), _rising(pd.Series(sh, index=df.index))
        if p.use_trend:
            long_, short = long_ & up, short & down
    elif p.kind == "sweep":
        prev_high = df["high"].rolling(p.lookback).max().shift()
        prev_low = df["low"].rolling(p.lookback).min().shift()
        long_ = (df["low"] < prev_low) & (close > prev_low)
        short = (df["high"] > prev_high) & (close < prev_high)
        if p.use_trend:
            long_, short = long_ & up, short & down
    elif p.kind == "squeeze":
        mid = close.rolling(20).mean()
        sd = close.rolling(20).std()
        upper, lower = mid + 2 * sd, mid - 2 * sd
        width = (upper - lower) / mid
        # Squeeze: engste Bandbreite seit lookback Kerzen, irgendwann in den letzten 10 Kerzen
        squeezed = (width <= width.rolling(p.lookback).min()).astype(float).rolling(10).max() > 0
        long_ = squeezed & _rising(close > upper)
        short = squeezed & _rising(close < lower)
        if p.use_trend:
            long_, short = long_ & up, short & down
    elif p.kind == "holygrail":
        # Linda Raschke: starker Trend (ADX über 30), Rücksetzer an die EMA fast (20),
        # Einstieg, sobald der Kurs über das Hoch (unter das Tief) der Rücksetzer-Kerze steigt (fällt)
        e = ema(close, p.fast)
        strong = (adx(df) > (p.adx_min or 30)).shift(fill_value=False)
        rising_e, falling_e = e.shift() > e.shift(4), e.shift() < e.shift(4)
        touched_up = df["low"].shift() <= e.shift()
        touched_down = df["high"].shift() >= e.shift()
        long_ = _rising(strong & rising_e & touched_up & (close > df["high"].shift()))
        short = _rising(strong & falling_e & touched_down & (close < df["low"].shift()))
        if p.use_trend:
            long_, short = long_ & up, short & down
    elif p.kind == "candle":
        # Seitwärtsphase: Umkehr-Kerze (Hammer, Engulfing, Morning/Evening Star) am Rand
        # der Spanne der letzten lookback Kerzen. Long unten, Short oben.
        bull, bear = candle_patterns(df)
        lo = df["low"].rolling(p.lookback).min()
        hi = df["high"].rolling(p.lookback).max()
        long_ = bull & (df["low"] <= lo * 1.01)
        short = bear & (df["high"] >= hi * 0.99)
    else:  # meanrev
        r = rsi(close, p.rsi_period)
        ready = r.notna() & trend.notna()
        long_ = ready & _rising(r < p.rsi_low) & up
        short = ready & _rising(r > p.rsi_high) & down

    if p.ema_filter > 0:
        e = ema(close, p.ema_filter)
        long_, short = long_ & ((close > e) | side), short & ((close < e) | side)
    if p.adx_min > 0:
        strong = adx(df) > p.adx_min
        long_, short = long_ & strong, short & strong
    if p.adx_max > 0:
        weak = adx(df) < p.adx_max
        long_, short = long_ & weak, short & weak
    if p.macd_confirm:
        h = macd_hist(close)
        long_, short = long_ & (h > 0), short & (h < 0)
    if p.rsi_confirm:
        r = rsi(close, 14)
        long_, short = long_ & (r < p.rsi_max_long), short & (r > p.rsi_min_short)
    if p.btc_filter > 0:
        if "btc_close" not in df:
            raise ValueError("btc_filter braucht Bitcoin-Kurse (Spalte btc_close, siehe with_btc).")
        b = df["btc_close"]
        e = ema(b, p.btc_filter)
        long_, short = long_ & ((b > e) | side), short & ((b < e) | side)
    if p.fg_mode:
        if "fear_greed" not in df:
            raise ValueError("fg_mode braucht den Fear & Greed Index (Spalte fear_greed).")
        fg = df["fear_greed"]
        fear, greed = fg <= p.fg_low, fg >= p.fg_high
        if p.fg_mode == "contrarian":
            long_, short = long_ & ~greed, short & ~fear
        else:
            long_, short = long_ & ~fear, short & ~greed
    if p.volume_ratio > 0:
        loud = df["volume"] > p.volume_ratio * df["volume"].rolling(20).mean().shift()
        long_, short = long_ & loud, short & loud
    sig = pd.Series(FLAT, index=df.index)
    sig[long_.fillna(False)] = LONG
    if p.allow_short:
        sig[short.fillna(False)] = SHORT
    return sig
