"""Live-Schleife: holt nach jedem Kerzenschluss die Kurse, prüft Stops,
zieht sie nach und handelt neue Signale auf dem Übungskonto.

Gleiche Regeln wie im Backtest: Signal auf Kerzenschluss, Ausführung zum
aktuellen Kurs (≈ Eröffnung der nächsten Kerze), Stop-Prüfung je Kerze.
"""

from __future__ import annotations

import logging
import time

import pandas as pd

from tradingbot.anchor import anchor_due_days
from tradingbot.backtest import atr_pcts, entry_risk, in_cooldown, sideways_stop
from tradingbot import news, notify
from tradingbot.config import Config
from tradingbot.events import event_near, upcoming_gap
from tradingbot.indicators import atr
from tradingbot.paper import PaperAccount
from tradingbot.position import Position
from tradingbot.storage import CandleStore
from tradingbot.sentiment import LABELS_DE, fetch_fear_greed, with_fear_greed
from tradingbot.strategy import FLAT, LONG, last_signal, uses_btc, uses_fear_greed, with_btc

log = logging.getLogger("tradingbot")

SIDE_NAME = {LONG: "LONG", -LONG: "SHORT"}


def account_marks(account: PaperAccount, now: float | None = None) -> tuple[float, float]:
    """Höchster Kontostand bisher und Kontostand zu Beginn des heutigen Tages (UTC)."""
    today = int(now if now is not None else time.time()) // 86400
    peak = day_start = account.start_equity
    for t in account.trades():
        peak = max(peak, t["balance"])
        if t["closed_at"] // 86400 < today:
            day_start = t["balance"]
    return peak, day_start


def last_loss_stop(account: PaperAccount, coin: str) -> int | None:
    """Zeitpunkt (Unix-Sekunden) des letzten Verlust-Stops auf diesem Coin, sonst None."""
    row = account.conn.execute(
        "SELECT MAX(closed_at) FROM trades WHERE coin = ? AND reason = 'stop' AND pnl < 0", (coin,)).fetchone()
    return row[0] if row and row[0] is not None else None


def own_open(account: PaperAccount, cfg: Config) -> int:
    """Offene Positionen dieses Bots. Teilen sich Krypto- und Gold-Bot ein Konto,
    zählt jeder nur seine eigenen Coins für max_open_positions."""
    return sum(1 for coin in account.positions() if coin in cfg.symbols)


_fg_cache: dict = {"at": 0.0, "df": None}


def fear_greed_now(max_age: float = 3600) -> "pd.DataFrame | None":
    """Fear & Greed Verlauf, höchstens einmal pro Stunde neu geladen. Bei Netzfehlern
    bleibt der letzte Stand; ohne Daten ist der Filter einfach wirkungslos."""
    now = time.time()
    if _fg_cache["df"] is None or now - _fg_cache["at"] > max_age:
        try:
            _fg_cache["df"] = fetch_fear_greed(limit=30)
        except Exception as exc:  # Netz, API-Änderung: weiterhandeln ohne Stimmungsfilter
            log.warning("Fear & Greed Index nicht abrufbar: %s", exc)
        _fg_cache["at"] = now
    return _fg_cache["df"]


def step(cfg: Config, market, account: PaperAccount, chart: CandleStore | None = None,
         fear_greed=fear_greed_now, notify_fn=None, allow_entries: bool = True) -> None:
    """Ein Durchlauf über alle Coins. Verarbeitet jede Kerze genau einmal.
    Mit chart werden Kerzen und aktueller Kurs fürs Dashboard gespeichert.
    fear_greed: Funktion, die den Fear & Greed Verlauf liefert (für Tests ersetzbar).
    notify_fn: notify.send oder None; bekommt (account, Titel, Text, Tags) bei jedem
    eröffneten und geschlossenen Trade.
    allow_entries=False: nur offene Positionen weiter betreuen, keine neuen eröffnen."""

    def tell(text: tuple[str, str, list[str]]) -> None:
        if notify_fn is not None:
            notify_fn(account, *text)

    fg = fear_greed() if uses_fear_greed(cfg.strategy) or chart is not None else None
    if fg is not None and len(fg):
        last_fg = fg.iloc[-1]
        account.set_state("fear_greed", f"{int(last_fg.value)}:{LABELS_DE.get(last_fg.label, last_fg.label)}:{int(last_fg.day_start)}")
    btc = None
    coin_cfgs = {coin: cfg.for_coin(coin) for coin in cfg.symbols}  # eigene Einstellung je Coin (Selbst-Lernen)
    if any(uses_btc(c.strategy) for c in coin_cfgs.values()) or cfg.risk.btc_er_min > 0:
        btc = market.closed_candles(cfg.symbols.get("BTC", "BTC/USD"), cfg.timeframe, limit=cfg.live_bars)
    base_cfg = cfg
    for coin, symbol in base_cfg.symbols.items():
        cfg = coin_cfgs[coin]
        df = market.closed_candles(symbol, cfg.timeframe, limit=cfg.live_bars)
        if df.empty:
            continue
        if btc is not None:
            df = with_btc(df, btc)
        if uses_fear_greed(cfg.strategy):
            df = with_fear_greed(df, fg if fg is not None else pd.DataFrame(columns=["day_start", "value", "label"]))
        if chart is not None:
            chart.upsert(coin, cfg.timeframe, df)
            account.set_state(f"price:{coin}", f"{market.last_price(symbol)}:{int(time.time())}")
        last = df.iloc[-1]
        key = f"last_candle:{coin}"
        if account.get_state(key) == str(int(last.time)):
            continue  # diese Kerze ist schon verarbeitet

        # 1) Offene Position gegen die neue Kerze prüfen (Stop / Nachziehen)
        pos = account.position(coin)
        if pos:
            hit = pos.on_candle(float(last.open), float(last.high), float(last.low), cfg.risk.trailing_stop_pct)
            if hit is not None:
                reason = pos.hit_reason(hit)
                pnl = account.close(coin, hit, reason)
                log.info("%s %s %s bei %.2f, Ergebnis %+.2f", coin, SIDE_NAME[pos.side],
                         "Gewinnziel" if reason == "target" else "Stop", hit, pnl)
                tell(notify.closed_text(coin, pos.side == LONG, hit, pnl, reason, account.balance))
                pos = None
            else:
                account.save_position(pos)
                log.info("%s Stop nachgezogen auf %.2f", coin, pos.stop)

        # 2) Signal der gerade geschlossenen Kerze umsetzen
        bp = cfg.backtest_params()
        now = time.time()
        # In der Pause nach einem Verlust-Stop gelten nur die Pausen-Strategien (kleinere Größe)
        cooling = pos is None and in_cooldown(bp, last_loss_stop(account, coin), now)
        sig, source = last_signal(df, cfg.strategy, cooldown=cooling)
        if cooling and sig == FLAT and last_signal(df, cfg.strategy)[0] != FLAT:
            log.info("%s Signal ignoriert: Pause nach Verlust-Stop (%g h)", coin, bp.cooldown_hours)
        if sig != FLAT:
            price = market.last_price(symbol)
            if pos and pos.side != sig:
                pnl = account.close(coin, price, "signal")
                log.info("%s %s geschlossen (Gegensignal) bei %.2f, Ergebnis %+.2f",
                         coin, SIDE_NAME[pos.side], price, pnl)
                tell(notify.closed_text(coin, pos.side == LONG, price, pnl, "signal", account.balance))
                pos = None
            peak, day_start = account_marks(account)
            risk = entry_risk(bp, account.balance, peak, day_start, now)
            if cooling:
                risk *= bp.cooldown_risk_factor
            chop = None if cooling else sideways_stop(bp, df)
            event = event_near(now, bp.event_pause_hours, bp.event_pause_hours) if bp.event_pause_hours > 0 else None
            if pos is None and event:
                log.info("%s Signal ignoriert: Pause wegen Termin „%s“", coin, event)
            elif pos is None and chop is not None and chop[-1]:
                log.info("%s Signal ignoriert: Seitwärtsphase (Bitcoin-Effizienz nicht über %g)", coin, bp.btc_er_min)
            elif pos is None and risk == 0:
                log.info("%s Signal ignoriert: Tagesverlust-Grenze erreicht, Pause bis Mitternacht (UTC)", coin)
            elif pos is None and not allow_entries:
                log.info("%s Signal ignoriert: keine neuen Trades (ausgeschaltet)", coin)
            elif pos is None and own_open(account, base_cfg) < cfg.risk.max_open_positions:
                stop_pct, trail_pct = atr_pcts(bp, float(atr(df).iloc[-1]), price)
                new = Position.open(coin, sig, price, account.balance, risk, stop_pct, int(time.time()),
                                    bp.take_profit_r, trail_pct, bp.max_position_pct, source)
                if new:
                    try:
                        account.open(new)
                    except Exception as exc:  # z. B. Börse lehnt ab: nächster Coin, Kerze gilt als erledigt
                        log.warning("%s Eröffnung fehlgeschlagen: %s", coin, exc)
                        tell((f"{coin}: Eröffnung fehlgeschlagen", str(exc)[:300], ["warning"]))
                        account.set_state(key, str(int(last.time)))
                        continue
                    log.info("%s %s eröffnet bei %.2f, Menge %.6f, Stop %.2f (%s)",
                             coin, SIDE_NAME[sig], price, new.qty, new.stop, source)
                    tell(notify.opened_text(coin, sig == LONG, price, new.stop, abs(price - new.stop) * new.qty, source))

        account.set_state(key, str(int(last.time)))


class LoopMarket:
    """Merkt sich Kerzen und Kurse für einen Durchlauf, damit Übungs- und Echtgeld-Konto
    nicht doppelt bei der Börse abfragen."""

    def __init__(self, market):
        self.market, self.id, self._cache = market, market.id, {}

    def closed_candles(self, symbol, timeframe, limit=400):
        key = ("c", symbol, timeframe, limit)
        if key not in self._cache:
            self._cache[key] = self.market.closed_candles(symbol, timeframe, limit=limit)
        return self._cache[key]

    def last_price(self, symbol):
        key = ("p", symbol)
        if key not in self._cache:
            self._cache[key] = self.market.last_price(symbol)
        return self._cache[key]


def live_round(cfg: Config, market, live, notify_fn=None, fear_greed=fear_greed_now) -> None:
    """Echtgeld-Durchlauf auf Hyperliquid, nach dem Übungskonto. Läuft nur, wenn im
    Dashboard eingeschaltet oder noch Echtgeld-Positionen offen sind."""
    from tradingbot import hyperliquid as hl

    def tell(title, text, tags):
        if notify_fn is not None:
            notify_fn(live, "Echtgeld · " + title, text, tags)

    if live.get_state("live:panic") == "1":
        live.set_state("live:enabled", "0")
        if not live.address:
            live.address = live.get_state("live:account")
        closed = live.close_all()
        live.set_state("live:panic", "0")
        log.warning("Echtgeld Not-Aus: %s", ", ".join(f"{c} {p:+.2f}" for c, p in closed) or "keine Positionen")
        tell("Not-Aus ausgeführt", "Alle Echtgeld-Positionen geschlossen, Handel ausgeschaltet. "
             + ", ".join(f"{c} {p:+.2f} $" for c, p in closed), ["rotating_light"])
        return
    mine = [c for c in live.positions() if c in cfg.symbols]
    enabled = hl.is_enabled(live)
    if not enabled and not mine:
        return
    live.address = live.get_state("live:account") or live.address
    if live.get_state("live:start_equity") is None:
        live.set_state("live:start_equity", f"{live.balance:.2f}")
    try:
        moved = live.book_transfers()
        if moved:
            log.info("Echtgeld: %+.2f $ ein-/ausgezahlt, Startkapital jetzt %s", moved, live.get_state("live:start_equity"))
            tell("Einzahlung erkannt" if moved > 0 else "Auszahlung erkannt",
                 f"{moved:+.2f} $, Gewinn wird jetzt auf {float(live.get_state('live:start_equity')):.2f} $ Eigenkapital gerechnet.",
                 ["moneybag"])
    except Exception:
        log.exception("Echtgeld: Ein-/Auszahlungen konnten nicht abgerufen werden")
    for coin, pos, price, pnl in live.sync(cfg.symbols):
        log.info("Echtgeld %s %s an der Börse gestoppt bei %.4f, Ergebnis %+.2f", coin, SIDE_NAME[pos.side], price, pnl)
        tell(*notify.closed_text(coin, pos.side == LONG, price, pnl, "stop", live.balance))

    def wrapped(acc, title, text, tags=None, *args, **kw):
        tell(title, text, tags)

    step(cfg, market, live, None, fear_greed=fear_greed, notify_fn=wrapped if notify_fn else None,
         allow_entries=enabled)
    live._state_cache = None
    live.set_state("live:balance", f"{live.balance:.2f}")  # fürs Dashboard (Echtgeld-Ansicht)


def run_forever(cfg: Config, market, account: PaperAccount, poll_seconds: int = 30,
                chart: CandleStore | None = None, live=None, learning: bool = False) -> None:
    """learning: Einstellungen aus dem Selbst-Lernen nutzen (tradingbot/learn.py), getrennt
    für Übungskonto und Echtgeld. Ohne gelernte Einstellung gilt config.yaml."""
    from tradingbot import learn

    log.info("%s gestartet: %s, %s, Coins: %s, Kontostand %.2f",
             cfg.name, market.id, cfg.timeframe, ", ".join(cfg.symbols), account.balance)
    last_news = 0.0
    if cfg.notify:
        log.info("Handy-Benachrichtigungen: ntfy-Kanal %s", notify.subscribe_url(account))
        notify.send(account, f"{cfg.name} gestartet",
                    f"{cfg.timeframe}, {len(cfg.symbols)} Coins, Kontostand {account.balance:.2f} $ (Übungskonto)", ["robot"], 2)
    if upcoming_gap(time.time()):
        log.warning("Die Liste der Wirtschaftstermine (tradingbot/events.py) endet bald und muss ergänzt werden.")
    while True:
        try:
            loop_market = LoopMarket(market)
            paper_cfg = learn.effective(cfg, account, "paper") if learning else cfg
            step(paper_cfg, loop_market, account, chart, notify_fn=notify.send if cfg.notify else None)
            anchor_due_days(account)
            if live is not None:
                try:
                    live_cfg = learn.effective(cfg, account, "live") if learning else cfg
                    live_round(live_cfg, loop_market, live, notify.send if cfg.notify else None)
                except Exception:  # Fehler beim Echtgeld dürfen das Übungskonto nicht stören
                    log.exception("Fehler im Echtgeld-Durchlauf, neuer Versuch in %s s", poll_seconds)
            if time.time() - last_news > 15 * 60:  # Schlagzeilen alle 15 Minuten, nur zum Beobachten
                last_news = time.time()
                n = news.save(account.conn, news.fetch_all(log=log))
                if n:
                    log.info("%d neue Schlagzeilen gespeichert", n)
        except Exception:  # Netzwerkfehler usw. dürfen den Dauerbetrieb nicht beenden
            log.exception("Fehler im Durchlauf, neuer Versuch in %s s", poll_seconds)
        time.sleep(poll_seconds)
