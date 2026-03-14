"""
Tiny Candle Trading App — Local Backend Server
Run: python server.py
Then open: http://localhost:5000 in your browser
"""

from flask import Flask, jsonify, request, send_from_directory
from flask_cors import CORS
import json, os, math, time, threading, schedule, logging
from datetime import datetime, timezone
from binance.client import Client
from binance.exceptions import BinanceAPIException

app = Flask(__name__, static_folder=".")
CORS(app)

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("app")

# ── State (in-memory, also persisted to state.json) ────────────────
STATE_FILE  = "state.json"
TRADES_FILE = "trades.json"

DEFAULT_CONFIG = {
    "api_key":              "",
    "api_secret":           "",
    "testnet":              True,
    "symbol":               "BTCUSDT",
    "interval":             "10m",
    "capital_usd":          20.0,
    "risk_pct":             5.0,
    "candle_threshold_pct": 0.05,
    "rr_target":            3.0,
    "tp_check_minutes":     10,
    "max_trades_per_day":   5,
    "direction":            "both",
    "bot_running":          False,
}

def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            s = json.load(f)
        for k, v in DEFAULT_CONFIG.items():
            s.setdefault(k, v)
        return s
    return dict(DEFAULT_CONFIG)

def save_state(s):
    with open(STATE_FILE, "w") as f:
        json.dump(s, f, indent=2, default=str)

def load_trades():
    if os.path.exists(TRADES_FILE):
        with open(TRADES_FILE) as f:
            return json.load(f)
    return []

def save_trades(trades):
    with open(TRADES_FILE, "w") as f:
        json.dump(trades, f, indent=2, default=str)

cfg        = load_state()
trades     = load_trades()
open_trade = None
client     = None
bot_thread = None
bot_stop   = threading.Event()

# ── Binance helpers ────────────────────────────────────────────────
def get_client():
    global client
    if not cfg["api_key"] or not cfg["api_secret"]:
        raise ValueError("API keys not set")
    c = Client(cfg["api_key"], cfg["api_secret"], testnet=cfg["testnet"])
    if cfg["testnet"]:
        c.API_URL = "https://testnet.binance.vision/api"
    c.ping()
    client = c
    return c

def get_price(symbol=None):
    c = get_client()
    sym = symbol or cfg["symbol"]
    t = c.get_symbol_ticker(symbol=sym.upper().strip())
    return float(t["price"])

def get_candles(limit=4):
    c = get_client()
    raw = c.get_klines(
        symbol=cfg["symbol"].upper().strip(),
        interval=cfg["interval"],
        limit=limit + 1
    )
    out = []
    for r in raw[:-1]:
        out.append({
            "open_time": datetime.fromtimestamp(r[0]/1000, tz=timezone.utc).isoformat(),
            "open":  float(r[1]),
            "high":  float(r[2]),
            "low":   float(r[3]),
            "close": float(r[4]),
            "volume":float(r[5]),
        })
    return out

def calc_qty(entry, sl):
    c = get_client()
    risk_usd   = cfg["capital_usd"] * (cfg["risk_pct"] / 100)
    price_risk = abs(entry - sl)
    if price_risk == 0: return 0
    qty = risk_usd / price_risk
    try:
        info = c.get_symbol_info(cfg["symbol"])
        for f in info["filters"]:
            if f["filterType"] == "LOT_SIZE":
                step = float(f["stepSize"])
                prec = int(round(-math.log(step, 10), 0))
                qty  = round(math.floor(qty / step) * step, prec)
    except Exception:
        qty = round(qty, 6)
    return qty

# ── Bot loop ───────────────────────────────────────────────────────
def bot_scan():
    global open_trade
    if not cfg.get("bot_running"):
        return
    try:
        candles = get_candles(limit=4)
        if len(candles) < 2:
            return
        prev = candles[-2]
        curr = candles[-1]
        range_pct = (prev["high"] - prev["low"]) / prev["high"] * 100

        if range_pct < cfg["candle_threshold_pct"]:
            log.info(f"TINY CANDLE | range={range_pct:.5f}% | H={prev['high']} L={prev['low']}")
            if open_trade:
                log.info("Already in position — skipping")
                return

            today_count = sum(
                1 for t in trades
                if t.get("status") == "CLOSED"
                and t.get("opened_at", "")[:10] == datetime.now().strftime("%Y-%m-%d")
            )
            if cfg["max_trades_per_day"] > 0 and today_count >= cfg["max_trades_per_day"]:
                log.info("Max trades/day reached")
                return

            entry = curr["open"]
            rng   = prev["high"] - prev["low"]
            sl    = prev["low"]
            tp    = entry + rng * cfg["rr_target"]
            qty   = calc_qty(entry, sl)

            if qty <= 0:
                log.warning("Qty too small — skipping")
                return

            order_id = f"SIM_{int(time.time())}"
            if not cfg["testnet"]:
                c = get_client()
                order = c.create_order(
                    symbol=cfg["symbol"], side="BUY",
                    type="MARKET", quantity=qty
                )
                order_id = order["orderId"]
                if order.get("fills"):
                    entry = float(order["fills"][0]["price"])

            open_trade = {
                "id":        order_id,
                "symbol":    cfg["symbol"],
                "direction": "LONG",
                "entry":     entry,
                "sl":        sl,
                "tp":        tp,
                "qty":       qty,
                "opened_at": datetime.now(tz=timezone.utc).isoformat(),
                "status":    "OPEN",
                "range_pct": round(range_pct, 6),
            }
            trades.append(open_trade)
            save_trades(trades)
            log.info(f"TRADE OPENED | entry={entry} sl={sl:.4f} tp={tp:.4f} qty={qty}")

    except Exception as e:
        log.error(f"Scan error: {e}")

def bot_check_tp():
    global open_trade
    if not open_trade:
        return
    try:
        price = get_price()
        t = open_trade
        hit_tp = (t["direction"] == "LONG" and price >= t["tp"])
        hit_sl = (t["direction"] == "LONG" and price <= t["sl"])
        if hit_tp or hit_sl:
            reason = "TP" if hit_tp else "SL"
            pnl    = (price - t["entry"]) * t["qty"] if t["direction"] == "LONG" else (t["entry"] - price) * t["qty"]
            cfg["capital_usd"] = round(cfg["capital_usd"] + pnl, 6)
            save_state(cfg)

            if not cfg["testnet"]:
                c = get_client()
                c.create_order(symbol=cfg["symbol"], side="SELL", type="MARKET", quantity=t["qty"])

            for i, tr in enumerate(trades):
                if tr.get("id") == t["id"]:
                    trades[i].update({
                        "exit":        price,
                        "exit_reason": reason,
                        "pnl":         round(pnl, 6),
                        "closed_at":   datetime.now(tz=timezone.utc).isoformat(),
                        "status":      "CLOSED",
                    })
                    break
            save_trades(trades)
            log.info(f"TRADE CLOSED | {reason} | price={price} pnl={pnl:.4f}")
            open_trade = None
    except Exception as e:
        log.error(f"TP check error: {e}")

def bot_loop():
    mins = cfg.get("tp_check_minutes", 10)
    schedule.every(mins).minutes.do(bot_scan)
    schedule.every(mins).minutes.do(bot_check_tp)
    bot_scan()
    while not bot_stop.is_set():
        schedule.run_pending()
        time.sleep(5)
    schedule.clear()

# ══════════════════════════════════════════════════════════════════
# API ROUTES
# ══════════════════════════════════════════════════════════════════

@app.route("/")
def index():
    return send_from_directory(".", "index.html")

# ── Config ────────────────────────────────────────────────────────
@app.route("/api/config", methods=["GET"])
def get_config():
    safe = {k: v for k, v in cfg.items() if k not in ("api_key", "api_secret")}
    safe["has_keys"] = bool(cfg.get("api_key") and cfg.get("api_secret"))
    return jsonify(safe)

@app.route("/api/config", methods=["POST"])
def set_config():
    data = request.json
    allowed = ["api_key","api_secret","testnet","symbol","interval","capital_usd",
               "risk_pct","candle_threshold_pct","rr_target","tp_check_minutes",
               "max_trades_per_day","direction"]
    for k in allowed:
        if k in data:
            cfg[k] = data[k]
    save_state(cfg)
    return jsonify({"ok": True})

# ── Connection test ───────────────────────────────────────────────
@app.route("/api/test-connection", methods=["POST"])
def test_connection():
    try:
        c = get_client()
        sym = cfg["symbol"].upper().strip()
        info = c.get_symbol_info(sym)
        if not info:
            tickers = c.get_all_tickers()
            avail = [t["symbol"] for t in tickers if t["symbol"].endswith("USDT")][:20]
            return jsonify({"ok": False, "error": f"Symbol '{sym}' not found", "available": avail})
        price = get_price(sym)
        bal   = c.get_asset_balance(asset="USDT")
        return jsonify({
            "ok":      True,
            "symbol":  sym,
            "price":   price,
            "balance": float(bal["free"]) if bal else 0,
            "mode":    "TESTNET" if cfg["testnet"] else "LIVE",
        })
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})

# ── Live price ────────────────────────────────────────────────────
@app.route("/api/price")
def price():
    try:
        c = get_client()
        sym = cfg["symbol"].upper().strip()
        t24 = c.get_ticker(symbol=sym)
        return jsonify({
            "ok":     True,
            "price":  float(t24["lastPrice"]),
            "change": float(t24["priceChangePercent"]),
            "high":   float(t24["highPrice"]),
            "low":    float(t24["lowPrice"]),
        })
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})

# ── Candles (for mini chart) ──────────────────────────────────────
@app.route("/api/candles")
def candles():
    try:
        c = get_client()
        raw = c.get_klines(
            symbol=cfg["symbol"].upper().strip(),
            interval=cfg["interval"],
            limit=50
        )
        out = []
        thr = cfg["candle_threshold_pct"]
        for r in raw[:-1]:
            h, l = float(r[2]), float(r[3])
            rng  = (h - l) / h * 100
            out.append({
                "t": r[0],
                "o": float(r[1]), "h": h, "l": l, "c": float(r[4]),
                "tiny": rng < thr,
                "range_pct": round(rng, 5),
            })
        return jsonify({"ok": True, "candles": out})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})

# ── Balance ───────────────────────────────────────────────────────
@app.route("/api/balance")
def balance():
    try:
        c = get_client()
        bal = c.get_asset_balance(asset="USDT")
        return jsonify({"ok": True, "usdt": float(bal["free"]) if bal else 0})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})

# ── Bot control ───────────────────────────────────────────────────
@app.route("/api/bot/start", methods=["POST"])
def bot_start():
    global bot_thread, bot_stop
    if cfg.get("bot_running"):
        return jsonify({"ok": False, "error": "Bot already running"})
    try:
        get_client()  # validate connection first
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})
    cfg["bot_running"] = True
    save_state(cfg)
    bot_stop.clear()
    bot_thread = threading.Thread(target=bot_loop, daemon=True)
    bot_thread.start()
    log.info("Bot started")
    return jsonify({"ok": True})

@app.route("/api/bot/stop", methods=["POST"])
def bot_stop_route():
    global bot_stop
    cfg["bot_running"] = False
    save_state(cfg)
    bot_stop.set()
    log.info("Bot stopped")
    return jsonify({"ok": True})

@app.route("/api/bot/status")
def bot_status():
    return jsonify({
        "running":    cfg.get("bot_running", False),
        "open_trade": open_trade,
    })

# ── Trades ────────────────────────────────────────────────────────
@app.route("/api/trades")
def get_trades():
    closed = [t for t in trades if t.get("status") == "CLOSED"]
    wins   = [t for t in closed if (t.get("pnl") or 0) > 0]
    total_pnl = sum(t.get("pnl", 0) for t in closed)
    today  = datetime.now().strftime("%Y-%m-%d")
    today_closed = [t for t in closed if (t.get("closed_at",""))[:10] == today]
    today_pnl    = sum(t.get("pnl", 0) for t in today_closed)
    return jsonify({
        "trades":     list(reversed(trades)),
        "stats": {
            "total":     len(trades),
            "wins":      len(wins),
            "losses":    len(closed) - len(wins),
            "win_rate":  round(len(wins) / len(closed) * 100, 1) if closed else 0,
            "total_pnl": round(total_pnl, 4),
            "today_pnl": round(today_pnl, 4),
            "capital":   round(cfg["capital_usd"], 4),
        }
    })

@app.route("/api/trades/clear", methods=["POST"])
def clear_trades():
    global trades, open_trade
    trades = []
    open_trade = None
    save_trades(trades)
    return jsonify({"ok": True})

# ── Manual trade ──────────────────────────────────────────────────
@app.route("/api/trade/manual", methods=["POST"])
def manual_trade():
    global open_trade
    data = request.json
    direction = data.get("direction", "LONG")
    try:
        candles_data = get_candles(limit=3)
        prev  = candles_data[-2]
        curr  = candles_data[-1]
        entry = curr["open"]
        rng   = prev["high"] - prev["low"]
        if direction == "LONG":
            sl = prev["low"]
            tp = entry + rng * cfg["rr_target"]
        else:
            sl = prev["high"]
            tp = entry - rng * cfg["rr_target"]
        qty = calc_qty(entry, sl)
        if qty <= 0:
            return jsonify({"ok": False, "error": "Position size too small for current risk settings"})

        order_id = f"MANUAL_{int(time.time())}"
        if not cfg["testnet"]:
            c = get_client()
            side = "BUY" if direction == "LONG" else "SELL"
            order = c.create_order(symbol=cfg["symbol"], side=side, type="MARKET", quantity=qty)
            order_id = order["orderId"]

        open_trade = {
            "id": order_id, "symbol": cfg["symbol"],
            "direction": direction, "entry": entry,
            "sl": sl, "tp": tp, "qty": qty,
            "opened_at": datetime.now(tz=timezone.utc).isoformat(),
            "status": "OPEN", "manual": True,
        }
        trades.append(open_trade)
        save_trades(trades)
        return jsonify({"ok": True, "trade": open_trade})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})

@app.route("/api/trade/close", methods=["POST"])
def close_trade():
    global open_trade
    if not open_trade:
        return jsonify({"ok": False, "error": "No open trade"})
    try:
        price = get_price()
        t     = open_trade
        pnl   = (price - t["entry"]) * t["qty"] if t["direction"] == "LONG" else (t["entry"] - price) * t["qty"]
        cfg["capital_usd"] = round(cfg["capital_usd"] + pnl, 6)
        save_state(cfg)
        if not cfg["testnet"]:
            c = get_client()
            side = "SELL" if t["direction"] == "LONG" else "BUY"
            c.create_order(symbol=cfg["symbol"], side=side, type="MARKET", quantity=t["qty"])
        for i, tr in enumerate(trades):
            if tr.get("id") == t["id"]:
                trades[i].update({
                    "exit": price, "exit_reason": "MANUAL",
                    "pnl": round(pnl, 6),
                    "closed_at": datetime.now(tz=timezone.utc).isoformat(),
                    "status": "CLOSED",
                })
                break
        save_trades(trades)
        open_trade = None
        return jsonify({"ok": True, "pnl": round(pnl, 6)})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})

if __name__ == "__main__":
    print("\n" + "="*50)
    print("  Tiny Candle Trading App")
    print("  Open in browser: http://localhost:5000")
    print("="*50 + "\n")
    # Resume bot if it was running before
    if cfg.get("bot_running"):
        cfg["bot_running"] = False  # reset cleanly on restart
        save_state(cfg)
    app.run(host="0.0.0.0", port=5000, debug=False)
