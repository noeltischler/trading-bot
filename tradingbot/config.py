"""Lädt config.yaml."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml

from tradingbot.strategy import StrategyParams

TIMEFRAMES = ("1m", "5m", "15m", "30m", "1h", "4h", "1d")


@dataclass
class RiskConfig:
    risk_per_trade_pct: float = 0.75
    stop_pct: float = 1.0
    trailing_stop_pct: float = 1.0
    max_open_positions: int = 3
    # Sicherheitsregeln (0 = aus)
    stop_atr: float = 0.0             # Stop-Abstand in ATR statt in % (passt sich der Schwankung an)
    trail_atr: float = 0.0            # Trailing-Abstand in ATR statt in %
    take_profit_r: float = 0.0        # Gewinnziel als Vielfaches des Stop-Abstands
    max_position_pct: float = 0.0     # Positionswert höchstens so viel % vom Konto
    daily_loss_limit_pct: float = 0.0  # nach so viel % Tagesverlust keine neuen Trades bis Mitternacht (UTC)
    drawdown_brake_pct: float = 0.0   # Risiko halbieren, solange das Konto so viel % unter dem Höchststand ist
    event_pause_hours: float = 0.0    # so viele Stunden vor und nach Fed-, CPI-, Arbeitsmarkt- und EZB-Terminen keine neuen Trades
    cooldown_hours: float = 0.0       # nach einem Verlust-Stop so viele Stunden keinen neuen Trade auf diesem Coin
    cooldown_risk_factor: float = 0.5  # Größe der Pausen-Strategien (cooldown_only) im Verhältnis zum normalen Risiko
    btc_er_min: float = 0.0           # Seitwärts-Stopp: keine neuen Trades, solange die Effizienz von Bitcoin
                                      # (Kaufman, er_period Kerzen) nicht über diesem Wert liegt (z. B. 0.15, 0 = aus)
    er_period: int = 20


@dataclass
class Config:
    symbols: dict[str, str]
    name: str = "Trading-Bot"  # Name in Dashboard, Protokoll und Handy-Nachrichten (z. B. "Gold-Bot")
    exchange: str = "kraken"
    history_exchange: str = "coinbaseexchange"
    timeframe: str = "15m"
    history_days: int = 90
    live_bars: int = 400
    database: str = "data/market.db"
    paper_database: str = "data/paper.db"
    live_database: str = "data/live.db"  # Echtgeld auf Hyperliquid (gemeinsam für Krypto und Gold)
    start_equity: float = 10_000.0
    fee_pct: float = 0.1
    notify: bool = True  # Handy-Benachrichtigung über ntfy bei jedem Trade
    risk: RiskConfig = field(default_factory=RiskConfig)
    # Eine Strategie oder mehrere zusammen (Tupel), siehe strategy.signals
    strategy: StrategyParams | tuple[StrategyParams, ...] = field(default_factory=StrategyParams)
    # Eigene Einstellung einzelner Coins (vom Selbst-Lernen, siehe learn.py): Coin → dict mit
    # strategy (Liste von Strategie-Blöcken), stop_pct, trailing_stop_pct. Fehlt ein Coin, gilt das Obige.
    coin_settings: dict = field(default_factory=dict)

    def for_coin(self, coin: str) -> "Config":
        """Config, mit der dieser Coin handelt (eigene Einstellung, sonst die gemeinsame)."""
        import dataclasses

        own = self.coin_settings.get(coin)
        if not own:
            return self
        strategies = tuple(StrategyParams(**x) for x in own["strategy"])
        risk = dataclasses.replace(self.risk, stop_pct=float(own.get("stop_pct", self.risk.stop_pct)),
                                   trailing_stop_pct=float(own.get("trailing_stop_pct", self.risk.trailing_stop_pct)))
        return dataclasses.replace(self, strategy=strategies if len(strategies) > 1 else strategies[0], risk=risk,
                                   coin_settings={})

    def backtest_params(self, fee_pct: float | None = None):
        """Risikoregeln aus der Config als BacktestParams (gleich für Backtest und live)."""
        from tradingbot.backtest import BacktestParams

        r = self.risk
        return BacktestParams(
            start_equity=self.start_equity, risk_pct=r.risk_per_trade_pct, stop_pct=r.stop_pct,
            trail_pct=r.trailing_stop_pct, fee_pct=self.fee_pct if fee_pct is None else fee_pct,
            stop_atr=r.stop_atr, trail_atr=r.trail_atr, take_profit_r=r.take_profit_r,
            max_position_pct=r.max_position_pct, daily_loss_limit_pct=r.daily_loss_limit_pct,
            drawdown_brake_pct=r.drawdown_brake_pct, event_pause_hours=r.event_pause_hours,
            cooldown_hours=r.cooldown_hours, cooldown_risk_factor=r.cooldown_risk_factor,
            btc_er_min=r.btc_er_min, er_period=r.er_period,
        )


def _strategy(raw) -> StrategyParams | tuple[StrategyParams, ...]:
    """strategy: in config.yaml ist ein Block oder eine Liste von Blöcken."""
    if isinstance(raw, list):
        if not raw:
            raise ValueError("Die Liste unter 'strategy' ist leer.")
        return tuple(StrategyParams(**(x or {})) for x in raw)
    return StrategyParams(**(raw or {}))


def load_config(path: str | Path = "config.yaml") -> Config:
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(
            f"{path} fehlt. Kopiere config.example.yaml nach config.yaml."
        )
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}

    symbols = raw.get("symbols") or {}
    if not symbols:
        raise ValueError("In config.yaml ist kein Coin unter 'symbols' eingetragen.")

    timeframe = str(raw.get("timeframe", "15m"))
    if timeframe not in TIMEFRAMES:
        raise ValueError(f"Unbekannter Zeitrahmen {timeframe}. Erlaubt: {TIMEFRAMES}")

    risk = RiskConfig(**(raw.get("risk") or {}))
    if not 0 < risk.risk_per_trade_pct <= 1.0:
        raise ValueError("risk_per_trade_pct muss zwischen 0 und 1 % liegen.")

    return Config(
        symbols={str(k): str(v) for k, v in symbols.items()},
        name=str(raw.get("name") or "Trading-Bot"),
        exchange=str(raw.get("exchange", "kraken")),
        history_exchange=str(raw.get("history_exchange") or raw.get("exchange", "kraken")),
        timeframe=timeframe,
        history_days=int(raw.get("history_days", 90)),
        live_bars=int(raw.get("live_bars", 400)),
        database=str(raw.get("database", "data/market.db")),
        paper_database=str(raw.get("paper_database", "data/paper.db")),
        live_database=str(raw.get("live_database", "data/live.db")),
        start_equity=float(raw.get("start_equity", 10_000.0)),
        fee_pct=float(raw.get("fee_pct", 0.1)),
        notify=bool(raw.get("notify", True)),
        risk=risk,
        strategy=_strategy(raw.get("strategy")),
    )
