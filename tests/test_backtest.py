import numpy as np
import pandas as pd
import pytest

from tradingbot.backtest import BacktestParams, run
from tradingbot.strategy import LONG, SHORT, StrategyParams, signals


def _frame(closes):
    closes = np.asarray(closes, dtype=float)
    opens = np.concatenate([[closes[0]], closes[:-1]])
    return pd.DataFrame({
        "time": np.arange(len(closes)) * 900,
        "open": opens,
        "high": np.maximum(opens, closes) * 1.001,
        "low": np.minimum(opens, closes) * 0.999,
        "close": closes,
        "volume": 1.0,
    })


SMALL = StrategyParams(fast=3, slow=6, trend=10, rsi_max_long=100, rsi_min_short=0)


def _dip_then_rally():
    # Erst seitwärts/leicht fallend, dann kurzer Rücksetzer im Aufwärtstrend, dann Rally
    return list(np.linspace(100, 110, 30)) + list(np.linspace(110, 107, 5)) + list(np.linspace(107, 140, 40))


def test_long_signal_in_uptrend():
    sig = signals(_frame(_dip_then_rally()), SMALL)
    assert (sig == LONG).any()


def test_trailing_stop_locks_in_profit_on_rally_then_crash():
    closes = _dip_then_rally() + list(np.linspace(140, 100, 20))
    res = run(_frame(closes), BacktestParams(fee_pct=0.0), SMALL)
    winners = [t for t in res.trades if t.side == LONG and t.reason == "stop" and t.pnl > 0]
    assert winners, res.trades
    assert winners[0].exit > 130  # Stop wurde mit nach oben gezogen


def test_losing_trade_costs_exactly_risk_pct():
    bp = BacktestParams(start_equity=10_000, risk_pct=1.0, stop_pct=1.0, fee_pct=0.0)
    df = _frame([100, 98, 97])
    sig = pd.Series([LONG, 0, 0])
    res = run(df, bp, sig=sig)
    t = res.trades[0]
    assert t.reason == "stop"
    assert t.exit == pytest.approx(99.0)
    assert t.pnl == pytest.approx(-100.0)  # 1 % von 10.000


def test_short_trade_profits_when_price_falls():
    df = _frame(list(np.linspace(100, 80, 30)) + [85] * 3)
    sig = pd.Series([SHORT] + [0] * 32)
    res = run(df, BacktestParams(fee_pct=0.0), sig=sig)
    assert res.trades[0].side == SHORT
    assert res.trades[0].pnl > 0


def test_fees_reduce_result():
    closes = _dip_then_rally() + list(np.linspace(140, 100, 20))
    no_fee = run(_frame(closes), BacktestParams(fee_pct=0.0), SMALL)
    fee = run(_frame(closes), BacktestParams(fee_pct=0.1), SMALL)
    assert fee.equity.iloc[-1] < no_fee.equity.iloc[-1]
    assert fee.summary()["trades"] == no_fee.summary()["trades"]


def test_breakout_long_on_new_high_in_uptrend():
    sp = StrategyParams(kind="breakout", lookback=5, trend=10)
    closes = list(np.linspace(100, 110, 30)) + [110] * 6 + [115]
    sig = signals(_frame(closes), sp)
    assert sig.iloc[-1] == LONG


def test_meanrev_long_on_dip_in_uptrend_once():
    sp = StrategyParams(kind="meanrev", trend=50, rsi_low=40)
    closes = list(np.linspace(100, 150, 80)) + [148, 145, 142, 140, 139, 138]
    sig = signals(_frame(closes), sp)
    assert (sig == LONG).sum() == 1


def test_unknown_strategy_rejected():
    with pytest.raises(ValueError):
        StrategyParams(kind="magic")


def test_cooldown_after_losing_stop_skips_new_entries():
    from tradingbot.strategy import FLAT
    closes = [100.0] * 10 + [96.0] + [100.0] * 20
    df = _frame(closes)
    sig = pd.Series(FLAT, index=df.index)
    sig[2] = LONG    # Long, wird bei 96 ausgestoppt (Verlust)
    sig[12] = LONG   # kurz danach: in der Pause
    sig[25] = LONG   # nach der Pause
    bp = BacktestParams(fee_pct=0.0, stop_pct=1.0, trail_pct=50.0, cooldown_hours=2)  # 2 h = 8 Kerzen à 15 min
    res = run(df, bp, sig=sig)
    entries = [t.entry_time // 900 for t in res.trades]
    assert entries == [3, 26]
    res0 = run(df, BacktestParams(fee_pct=0.0, stop_pct=1.0, trail_pct=50.0), sig=sig)
    assert [t.entry_time // 900 for t in res0.trades] == [3, 13]  # ohne Pause sofort wieder drin (Position bleibt offen)


def test_pause_strategy_trades_only_during_cooldown_with_smaller_size():
    from tradingbot.strategy import FLAT
    closes = [100.0] * 10 + [96.0] + [100.0] * 20
    df = _frame(closes)
    sig = pd.Series(FLAT, index=df.index)
    sig[2] = LONG                      # wird ausgestoppt -> Pause
    cool = pd.Series(FLAT, index=df.index)
    cool[5] = LONG                     # vor dem Stop: ignoriert
    cool[12] = LONG                    # in der Pause: halbe Größe
    bp = BacktestParams(fee_pct=0.0, stop_pct=1.0, trail_pct=50.0, cooldown_hours=24, cooldown_risk_factor=0.5)
    res = run(df, bp, sig=sig, cool_sig=cool)
    assert [t.entry_time // 900 for t in res.trades] == [3, 13]
    risk0 = res.trades[0].qty * res.trades[0].entry * 0.01
    risk1 = res.trades[1].qty * res.trades[1].entry * 0.01
    assert risk1 == pytest.approx(risk0 / 2, rel=0.05)


def test_candle_strategy_finds_hammer_at_range_low():
    from tradingbot.strategy import candle_patterns
    rows = [(100, 101, 99, 100)] * 25 + [(99, 99.6, 95, 99.5)]  # Hammer am Tief der Spanne
    df = pd.DataFrame(rows, columns=["open", "high", "low", "close"])
    df["time"], df["volume"] = np.arange(len(df)) * 900, 1.0
    bull, bear = candle_patterns(df)
    assert bull.iloc[-1] and not bear.iloc[-1]
    p = StrategyParams(kind="candle", lookback=20, cooldown_only=True)
    assert signals(df, p).iloc[-1] == 0                      # normal: nie
    assert signals(df, p, cooldown=True).iloc[-1] == LONG    # in der Pause: Long
    assert p.label() == "Kerzen 20 (Pause)"


def test_efficiency_ratio_trend_vs_zigzag():
    from tradingbot.indicators import efficiency_ratio
    trend = pd.Series(np.linspace(100, 120, 40))
    zigzag = pd.Series([100.0 + (1 if i % 2 else -1) for i in range(40)])
    assert efficiency_ratio(trend, 20).iloc[-1] == pytest.approx(1.0)
    assert efficiency_ratio(zigzag, 20).iloc[-1] < 0.1


def test_sideways_stop_skips_entries_in_zigzag():
    from tradingbot.strategy import FLAT
    closes = list(np.linspace(100, 130, 60))
    df = _frame(closes)
    df["btc_close"] = [100.0 + (1 if i % 2 else -1) for i in range(len(df))]
    sig = pd.Series(FLAT, index=df.index)
    sig[30] = LONG
    bp = BacktestParams(fee_pct=0.0, stop_pct=1.0, trail_pct=50.0)
    assert len(run(df, bp, sig=sig).trades) == 1
    assert run(df, dataclasses_replace(bp, btc_er_min=0.15), sig=sig).trades == []
    df["btc_close"] = np.linspace(100, 130, len(df))  # Bitcoin im Trend
    assert len(run(df, dataclasses_replace(bp, btc_er_min=0.15), sig=sig).trades) == 1


def dataclasses_replace(obj, **kw):
    import dataclasses
    return dataclasses.replace(obj, **kw)
