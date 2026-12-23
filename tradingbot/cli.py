"""Kommandozeile:  python -m tradingbot fetch | backtest | optimize | run | status | dashboard | verify | news | telegram | learn"""

from __future__ import annotations

import argparse
import urllib.error
import logging
import math
import os
import sys
import time
from pathlib import Path
from datetime import datetime, timezone

import pandas as pd

from tradingbot import sentiment
from tradingbot.backtest import run as run_backtest
from tradingbot.config import load_config
from tradingbot.storage import CandleStore
from tradingbot.strategy import StrategyParams, label as strategy_label, with_btc


def _market(exchange_id: str):
    from tradingbot.market import Market

    return Market(exchange_id)


def _fmt(ts: int) -> str:
    return datetime.fromtimestamp(int(ts), timezone.utc).strftime("%Y-%m-%d %H:%M")


def cmd_fetch(args) -> int:
    cfg = load_config(args.config)
    market = _market(cfg.history_exchange)
    store = CandleStore(cfg.database)
    since_ms = int((time.time() - cfg.history_days * 86400) * 1000)
    try:
        for coin, symbol in cfg.symbols.items():
            df = market.candles(symbol, cfg.timeframe, since_ms=since_ms)
            n = store.upsert(coin, cfg.timeframe, df)
            print(f"{coin} ({symbol} @ {market.id}, {cfg.timeframe}): {n} Kerzen, {_fmt(df.time.iloc[0])} bis {_fmt(df.time.iloc[-1])} UTC")
    finally:
        store.close()
    try:
        fg = sentiment.fetch_fear_greed(limit=0)
        sentiment.save(cfg.database, fg)
        print(f"Fear & Greed Index: {len(fg)} Tage, {_fmt(fg.day_start.iloc[0])} bis {_fmt(fg.day_start.iloc[-1])} UTC")
    except Exception as exc:
        print(f"Fear & Greed Index nicht geladen: {exc}")
    return 0


def cmd_backtest(args) -> int:
    cfg = load_config(args.config)
    bp = cfg.backtest_params()
    if args.csv:
        sources = {"CSV": pd.read_csv(args.csv)}
    else:
        store = CandleStore(cfg.database)
        sources = {coin: store.load(coin, cfg.timeframe) for coin in cfg.symbols}
        store.close()
        if "BTC" in sources and len(sources["BTC"]):  # für btc_filter
            sources = {coin: with_btc(df, sources["BTC"]) for coin, df in sources.items()}
        fg = sentiment.load(cfg.database)  # für fg_mode
        sources = {coin: sentiment.with_fear_greed(df, fg) for coin, df in sources.items()}

    print(f"Strategie {strategy_label(cfg.strategy)}, Risiko {bp.risk_pct} %/Trade, Stop {bp.stop_pct} %, Trailing {bp.trail_pct} %, Kosten {bp.fee_pct} %/Seite\n")
    print(f"{'Coin':<8}{'Trades':>8}{'Treffer %':>11}{'Rendite %':>11}{'Max DD %':>10}{'PF':>7}{'Kelly %':>9}")
    for name, df in sources.items():
        if len(df) < 250:
            print(f"{name:<8} zu wenige Kerzen ({len(df)}). Erst 'fetch' ausführen.")
            continue
        s = run_backtest(df, bp, cfg.strategy).summary()
        pf = "-" if s["profit_factor"] is None else s["profit_factor"]
        kelly = "-" if s["kelly_pct"] is None else s["kelly_pct"]
        print(f"{name:<8}{s['trades']:>8}{s['win_rate_pct']:>11}{s['return_pct']:>11}{s['max_drawdown_pct']:>10}{pf:>7}{kelly:>9}")
    print("\nKelly % = rechnerisch bester Einsatz pro Trade. Negativ: kein Vorteil, nicht handeln."
          "\nPositiv: Ein Viertel davon ist eine vorsichtige Obergrenze für risk_per_trade_pct.")
    return 0


def cmd_optimize(args) -> int:
    from tradingbot.optimize import EXIT_VARIANTS, GRID, best, evaluate

    cfg = load_config(args.config)
    store = CandleStore(cfg.database)
    data = {coin: store.load(coin, cfg.timeframe) for coin in cfg.symbols}
    store.close()
    if any(len(df) < 500 for df in data.values()):
        print("Zu wenige Kerzen. Erst 'fetch' ausführen.")
        return 1

    fee = cfg.fee_pct if args.fee is None else args.fee
    bp = cfg.backtest_params(fee)
    print(f"Kosten {fee} % pro Seite. Teste Kombinationen auf den ersten 2/3 der Daten, prüfe auf dem letzten 1/3 ...")
    print("(Rendite = Summe über alle Coins, dauert 1 bis 3 Minuten)\n")
    grid = GRID
    if args.kind:
        grid = {**GRID, "strategy": [s for s in GRID["strategy"] if s["kind"] == args.kind]}
        if not grid["strategy"]:
            print(f"Unbekannte Strategie '{args.kind}'.")
            return 1
    if args.exits:
        grid = {**grid, "exits": EXIT_VARIANTS}
    # Länge des Testteils (letztes Drittel) in Tagen, für "Trades pro Tag"
    test_days = max(min((df.time.iloc[-1] - df.time.iloc[0]) / 86400 for df in data.values()) * 0.33, 1.0)
    # Mit --kind alle Varianten zeigen, auch solche mit wenigen Trades
    min_trades = 0 if args.kind else 15
    if args.per_day:
        min_trades = max(min_trades, math.ceil(args.per_day * test_days))
        print(f"Nur Kombinationen mit mindestens {args.per_day:g} Trades pro Tag (alle Coins zusammen).\n")
    base_sp = cfg.strategy if isinstance(cfg.strategy, StrategyParams) else StrategyParams()
    fg = sentiment.load(cfg.database)
    ranking = best(evaluate(data, cfg.timeframe, bp, base_sp, grid=grid, fear_greed=fg if len(fg) else None),
                   min_trades=min_trades)
    if not ranking:
        print("Keine Kombination mit genug Trades gefunden.")
        return 0

    print(f"{'Kombination':<62}{'Training %':>11}{'Test %':>9}{'Test PF':>9}{'Trades':>8}{'pro Tag':>9}{'Coins +':>9}")
    for r in ranking:
        pf = "-" if r.test_pf is None else r.test_pf
        print(f"{r.combo.label():<62}{r.train_return:>11}{r.test_return:>9}{pf:>9}{r.test_trades:>8}"
              f"{r.test_trades / test_days:>9.1f}{r.coins_positive:>7}/{len(data)}")
    print("\nGut ist eine Kombination nur, wenn sie AUCH im Test im Plus ist (Test % > 0, PF > 1).")
    return 0


def log_file(config_path: str) -> str:
    """bot.log für config.yaml, sonst eigenes Protokoll je Bot (z. B. bot-gold.log)."""
    stem = Path(config_path).stem
    return "bot.log" if stem == "config" else f"bot-{stem}.log"


def cmd_run(args) -> int:
    from tradingbot.live import run_forever
    from tradingbot.paper import PaperAccount

    cfg = load_config(args.config)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(message)s",
        handlers=[logging.StreamHandler(), logging.FileHandler(log_file(args.config), encoding="utf-8")],
    )
    account = PaperAccount(cfg.paper_database, cfg.start_equity, cfg.fee_pct)
    from tradingbot.hyperliquid import LiveAccount
    live = LiveAccount(cfg.live_database)  # tut nichts, bis Echtgeld im Dashboard eingeschaltet ist
    run_forever(cfg, _market(cfg.exchange), account, chart=CandleStore(cfg.paper_database), live=live,
                learning=Path(args.config).stem == "config")  # Selbst-Lernen nur für den Krypto-Bot
    return 0


def cmd_learn(args) -> int:
    """Selbst lernen (täglich per Zeitplan): Echtgeld-Vorschlag prüfen, einmal pro Woche Varianten testen."""
    from tradingbot import learn, notify
    from tradingbot.paper import PaperAccount

    cfg = load_config(args.config)
    account = PaperAccount(cfg.paper_database, cfg.start_equity, cfg.fee_pct)

    def frames():
        print(f"Lade Kurse des letzten Jahres ({len(cfg.symbols)} Coins, {cfg.timeframe}) ...", flush=True)
        return learn.load_frames(cfg)

    try:
        out = learn.daily(cfg, account, frames, force=args.force, notify_fn=notify.send if cfg.notify else None)
        for line in out or ["Heute nichts zu tun (Wochen-Prüfung erst wieder in ein paar Tagen)."]:
            print(line)
        print("Übungskonto: " + learn.effective_label(cfg, account, "paper"))
        print("Echtgeld:    " + learn.effective_label(cfg, account, "live"))
    finally:
        account.close_db()
    return 0


def cmd_status(args) -> int:
    from tradingbot.paper import PaperAccount
    from tradingbot.strategy import LONG

    cfg = load_config(args.config)
    acc = PaperAccount(cfg.paper_database, cfg.start_equity, cfg.fee_pct)
    trades = acc.trades()
    change = 100 * (acc.balance / acc.start_equity - 1)
    print(f"Kontostand: {acc.balance:.2f} USD ({change:+.2f} %), {len(trades)} abgeschlossene Trades")
    for coin, p in acc.positions().items():
        side = "LONG" if p.side == LONG else "SHORT"
        print(f"  offen: {coin} {side} seit {_fmt(p.opened_at)}, Einstieg {p.entry:.2f}, Stop {p.stop:.2f}"
              + (f", {p.strategy}" if p.strategy else ""))
    for t in trades[-10:]:
        side = "LONG" if t["side"] == LONG else "SHORT"
        print(f"  {_fmt(t['closed_at'])} {t['coin']:<5}{side:<6} {t['entry']:.2f} → {t['exit']:.2f}  {t['pnl']:+.2f} ({t['reason']})"
              + (f", {t['strategy']}" if t.get("strategy") else ""))
    return 0


def cmd_dashboard(args) -> int:
    from tradingbot.dashboard import Bot, serve

    bots = []
    for i, path in enumerate([args.config] + (args.also or [])):
        if i and not Path(path).exists():
            print(f"{path} fehlt, wird im Dashboard weggelassen.")
            continue
        cfg = load_config(path)
        label = "Krypto" if cfg.name == "Trading-Bot" else cfg.name.removesuffix("-Bot")
        shared = next((b for b in bots if Path(b.db_path).resolve() == Path(cfg.paper_database).resolve()), None)
        if shared:  # gemeinsames Konto: ein Dashboard für alles, Coins mit eigenem Zeitrahmen
            shared.add_coins(Path(path).stem.lower(), list(cfg.symbols), cfg.timeframe, cfg)
            continue
        bots.append(Bot(Path(path).stem.lower(), label, cfg.name, cfg.paper_database, cfg.start_equity,
                        cfg.fee_pct, list(cfg.symbols), cfg.timeframe, configs={c: cfg for c in cfg.symbols},
                        learned=set(cfg.symbols) if Path(path).stem == "config" else set()))  # wie run: Lernen nur für config.yaml
    live_db = load_config(args.config).live_database
    if bots:  # Echtgeld-Ansicht: gleiche Coins, Trades aus data/live.db, Kerzen vom Übungskonto
        main = bots[0]
        main.label = "Übungskonto"
        bots.append(Bot("echtgeld", "Echtgeld", main.title, live_db, 0.0, 0.045, list(main.coins), main.timeframe,
                        dict(main.timeframes), live=True, candles_db=main.db_path,
                        configs=dict(main.configs), learned=set(main.learned)))
    serve(port=args.port, host=args.host, bots=bots, live_db=live_db)
    return 0


def cmd_verify(args) -> int:
    from tradingbot.anchor import verify
    from tradingbot.paper import PaperAccount

    cfg = load_config(args.config)
    acc = PaperAccount(cfg.paper_database, cfg.start_equity, cfg.fee_pct)
    anchors = acc.anchors()
    problems = verify(acc)
    if problems:
        print("ACHTUNG, das Trade-Protokoll stimmt nicht mit den Nachweisen überein:")
        for p in problems:
            print(f"  {p}")
        return 1
    print(f"Alles in Ordnung: {len(anchors)} Tagesnachweise, {len(acc.trades())} Trades unverändert.")
    for a in anchors[-5:]:
        print(f"  {a['day']}  {a['hash'][:16]}…  {a['tx_url'] or 'nur lokal'}")
    return 0


def cmd_merge_account(args) -> int:
    """Legt das Übungskonto dieses Bots (z. B. gold.yaml) mit dem von --into zusammen:
    offene Positionen wandern ins gemeinsame Konto, danach zeigt paper_database darauf."""
    import re

    from tradingbot.paper import PaperAccount, merge_into

    cfg, main_cfg = load_config(args.config), load_config(args.into)
    src, dest = Path(cfg.paper_database), Path(main_cfg.paper_database)
    if src.resolve() == dest.resolve():
        print(f"{cfg.name} nutzt schon das gemeinsame Konto ({dest}).")
        return 0
    acc = PaperAccount(dest, main_cfg.start_equity, main_cfg.fee_pct)
    try:
        moved = merge_into(src, acc) if src.exists() else []
    finally:
        acc.close_db()
    text = Path(args.config).read_text(encoding="utf-8")
    line = f"paper_database: {main_cfg.paper_database}"
    text, n = re.subn(r"(?m)^paper_database:.*$", line, text)
    Path(args.config).write_text(text if n else text.rstrip("\n") + "\n" + line + "\n", encoding="utf-8")
    print(f"{cfg.name} handelt jetzt mit dem gemeinsamen Konto ({dest})."
          + (f" Übernommene offene Positionen: {', '.join(moved)}." if moved else " Keine offenen Positionen zu übernehmen.")
          + f" Alte Trades bleiben als Archiv in {src}.")
    return 0


def cmd_news(args) -> int:
    from tradingbot import news
    from tradingbot.paper import PaperAccount

    results = news.fetch_each()
    items = []
    for source, got in results.items():
        if isinstance(got, Exception):
            print(f"  FEHLER  {source}: {got}")
        else:
            print(f"  OK      {source}: {len(got)} Schlagzeilen")
            items += got
    ok = sum(not isinstance(g, Exception) for g in results.values())
    print(f"{ok} von {len(results)} Quellen erreichbar.")
    if args.save:
        cfg = load_config(args.config)
        acc = PaperAccount(cfg.paper_database, cfg.start_equity, cfg.fee_pct)
        print(f"{news.save(acc.conn, items)} neue Schlagzeilen gespeichert.")
    m = news.mood(items)
    print("Stimmung: " + ("keine Wertung" if m is None else f"{m:+.2f} (−3 sehr negativ bis +3 sehr positiv)"))
    for i in sorted((i for i in items if i["score"]), key=lambda i: -i["published"])[:10]:
        print(f"  {i['score']:+d}  {_fmt(i['published'])}  {i['source']}: {i['title']}")
    return 0 if ok else 1


def cmd_telegram(args) -> int:
    """Sucht die Chat-ID, trägt sie in /etc/tradingbot.env ein und schickt eine Testnachricht."""


    from tradingbot import notify

    env_file = Path(notify.ENV_FILE)
    env = dict(os.environ)
    lines = env_file.read_text().splitlines() if env_file.exists() else []
    for line in lines:
        if "=" in line:
            k, v = line.split("=", 1)
            env.setdefault(k.strip(), v.strip())
    token, chat_id = notify.telegram_config(env)
    if not token:
        print(f"Kein TELEGRAM_TOKEN gefunden. Erst den Token aus @BotFather in {env_file} eintragen.")
        return 1
    if not chat_id:
        try:
            chats = notify.telegram_chats(token)
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 404):
                print("Telegram kennt diesen Token nicht. Bitte den Token aus @BotFather neu eintragen.")
                return 1
            raise
        if not chats:
            print("Noch keine Nachricht an den Bot gefunden. Schreib deinem Bot in Telegram „hallo“ und starte den Befehl nochmal.")
            return 1
        chat_id, name = chats[-1]
        print(f"Chat gefunden: {name or chat_id}")
        try:
            with env_file.open("a") as f:
                f.write(f"TELEGRAM_CHAT_ID={chat_id}\n")
            print(f"Chat-ID in {env_file} eingetragen.")
        except OSError:
            print(f"Konnte {env_file} nicht schreiben. Bitte als root starten.")
            return 1
    if not notify.send_telegram(token, chat_id, "Test vom Trading-Bot\nAb jetzt kommt hier jeder Trade an."):
        print("Testnachricht fehlgeschlagen. Stimmt der Token?")
        return 1
    print("Testnachricht gesendet. Jetzt den Bot neu starten: systemctl restart tradingbot")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tradingbot")
    parser.add_argument("--config", default="config.yaml")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("fetch", help="Kursverlauf für den Backtest laden")
    bt = sub.add_parser("backtest", help="Strategie an gespeicherten Kursdaten testen")
    bt.add_argument("--csv", help="statt der Datenbank eine CSV mit time,open,high,low,close,volume nutzen")
    opt = sub.add_parser("optimize", help="Strategien, Zeitrahmen, Stops und Trailing automatisch durchtesten")
    opt.add_argument("--fee", type=float, help="Kosten pro Seite in %% statt fee_pct aus config.yaml")
    opt.add_argument("--kind", help="nur eine Strategie testen: ema, breakout, meanrev, wedge, fvg, supertrend, fib oder sweep")
    opt.add_argument("--exits", action="store_true", help="zusätzlich Gewinnziele und ATR-Stops ausprobieren")
    opt.add_argument("--per-day", type=float, help="nur Kombinationen mit mindestens so vielen Trades pro Tag zeigen")
    sub.add_parser("run", help="Bot dauerhaft auf dem Übungskonto laufen lassen")
    sub.add_parser("status", help="Kontostand, offene Positionen und letzte Trades anzeigen")
    db = sub.add_parser("dashboard", help="Dashboard als Webseite starten")
    db.add_argument("--port", type=int, default=8080)
    db.add_argument("--also", action="append", help="weiteres Konto zeigen, z. B. --also gold.yaml (mehrfach möglich)")
    db.add_argument("--host", default="127.0.0.1", help="0.0.0.0 = auch aus dem Netzwerk erreichbar")
    sub.add_parser("verify", help="Trade-Protokoll gegen die Tagesnachweise prüfen")
    sub.add_parser("telegram", help="Telegram-Benachrichtigungen einrichten und testen (als root auf dem Server)")
    mg = sub.add_parser("merge-account", help="Übungskonto mit einem anderen zusammenlegen, z. B. Gold ins Krypto-Konto")
    mg.add_argument("--into", default="config.yaml", help="Konfiguration mit dem gemeinsamen Konto")
    ln = sub.add_parser("learn", help="Selbst lernen: Varianten testen, Übungskonto anpassen, Echtgeld vorschlagen")
    ln.add_argument("--force", action="store_true", help="Wochen-Prüfung sofort machen")
    nw = sub.add_parser("news", help="Nachrichtenquellen abrufen und prüfen, welche erreichbar sind")
    nw.add_argument("--save", action="store_true", help="Schlagzeilen auch fürs Dashboard speichern")
    args = parser.parse_args(argv)

    commands = {"fetch": cmd_fetch, "backtest": cmd_backtest, "optimize": cmd_optimize, "run": cmd_run, "status": cmd_status,
                "dashboard": cmd_dashboard, "verify": cmd_verify, "news": cmd_news,
                "telegram": cmd_telegram, "merge-account": cmd_merge_account, "learn": cmd_learn}
    try:
        return commands[args.command](args)
    except (FileNotFoundError, ValueError) as exc:
        print(f"Fehler: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        if type(exc).__module__.startswith("ccxt"):
            print(f"Fehler bei der Börse: {exc}", file=sys.stderr)
            return 1
        raise
    except KeyboardInterrupt:
        print("Beendet.")
        return 0
