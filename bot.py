"""
SUPREME CRYPTO + GOLD SIGNAL BOT
Version: 6.0
Signal-only: sends alerts to Telegram. NEVER places trades or orders.

Required GitHub Secrets:
  TELEGRAM_BOT_TOKEN
  TELEGRAM_CHAT_ID
  TWELVEDATA_API_KEY

Optional:
  ENABLE_GOLD=true
  ENABLE_CRYPTO=true
  MIN_SIGNAL_SCORE=72
  TELEGRAM_TEST_MODE=false
"""

import os
import io
import json
import time
import logging
from datetime import datetime, timezone, timedelta
from decimal import Decimal, ROUND_HALF_UP

import requests
import numpy as np
import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.dates as mdates


# ----------------------------- SETTINGS -----------------------------

BOT_VERSION = "6.0"
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
TWELVEDATA_API_KEY = os.getenv("TWELVEDATA_API_KEY", "").strip()

SL_TZ = timezone(timedelta(hours=5, minutes=30))
STATE_FILE = "bot_state.json"

ENABLE_GOLD = os.getenv("ENABLE_GOLD", "true").lower() == "true"
ENABLE_CRYPTO = os.getenv("ENABLE_CRYPTO", "true").lower() == "true"
TELEGRAM_TEST_MODE = os.getenv("TELEGRAM_TEST_MODE", "false").lower() == "true"
MIN_SIGNAL_SCORE = int(os.getenv("MIN_SIGNAL_SCORE", "72"))

REQUEST_TIMEOUT = 20
MIN_CANDLES = 220
MAX_ENTRY_DRIFT_PCT = 0.0035  # Reject if live price is >0.35% away from trigger close.
RISK_ATR_MULTIPLIER = 1.5

CRYPTO_MARKETS = [
    {"symbol": "BTC-USDT-SWAP", "binance": "BTCUSDT", "label": "BTC/USDT"},
    {"symbol": "ETH-USDT-SWAP", "binance": "ETHUSDT", "label": "ETH/USDT"},
    {"symbol": "XRP-USDT-SWAP", "binance": "XRPUSDT", "label": "XRP/USDT"},
]
TIMEFRAMES = ["1d", "1h", "15m", "5m"]
BINANCE_INTERVALS = {"1d": "1d", "1h": "1h", "15m": "15m", "5m": "5m"}
OKX_INTERVALS = {"1d": "1D", "1h": "1H", "15m": "15m", "5m": "5m"}
BYBIT_INTERVALS = {"1d": "D", "1h": "60", "15m": "15", "5m": "5"}

BINANCE_URL = "https://fapi.binance.com"
OKX_URL = "https://www.okx.com"
BYBIT_URL = "https://api.bybit.com"
TWELVEDATA_URL = "https://api.twelvedata.com/time_series"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
log = logging.getLogger("supreme-signal-bot")

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": f"SupremeSignalBot/{BOT_VERSION}"})


# ----------------------------- COMMON HELPERS -----------------------------

def now_utc():
    return datetime.now(timezone.utc)


def now_slt():
    return datetime.now(SL_TZ)


def fmt_time(value=None):
    value = value or now_slt()
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(SL_TZ).strftime("%I:%M:%S %p")


def fmt_price(value, market):
    value = float(value)
    if market == "GOLD":
        return f"{value:,.2f}"
    if value >= 1000:
        return f"{value:,.2f}"
    if value >= 1:
        return f"{value:.4f}"
    return f"{value:.6f}"


def http_get(url, params=None):
    response = SESSION.get(url, params=params, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()
    return response.json()


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, sort_keys=True)


def send_telegram_message(text):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        log.error("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID.")
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "disable_web_page_preview": True,
    }
    try:
        r = SESSION.post(url, data=payload, timeout=REQUEST_TIMEOUT)
        r.raise_for_status()
        result = r.json()
        return bool(result.get("ok"))
    except Exception as exc:
        log.exception("Telegram message failed: %s", exc)
        return False


def send_telegram_photo(image_bytes, caption):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto"
    try:
        r = SESSION.post(
            url,
            data={"chat_id": TELEGRAM_CHAT_ID, "caption": caption},
            files={"photo": ("signal_chart.png", image_bytes, "image/png")},
            timeout=REQUEST_TIMEOUT,
        )
        r.raise_for_status()
        return bool(r.json().get("ok"))
    except Exception as exc:
        log.exception("Telegram photo failed: %s", exc)
        return False


# ----------------------------- CANDLE DATA -----------------------------

def frame_from_rows(rows):
    df = pd.DataFrame(rows, columns=["timestamp", "open", "high", "low", "close", "volume"])
    for col in ["open", "high", "low", "close", "volume"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True, errors="coerce")
    df = df.dropna().drop_duplicates(subset=["timestamp"]).sort_values("timestamp")
    return df.reset_index(drop=True)


def timeframe_delta(tf):
    return {
        "5m": timedelta(minutes=5),
        "15m": timedelta(minutes=15),
        "1h": timedelta(hours=1),
        "1d": timedelta(days=1),
    }[tf]


def keep_only_closed(df, tf):
    """Remove any candle whose expected close time has not passed yet."""
    if df.empty:
        return df
    cutoff = pd.Timestamp(now_utc())
    close_times = df["timestamp"] + pd.to_timedelta(timeframe_delta(tf))
    return df.loc[close_times <= cutoff].reset_index(drop=True)


def get_binance_frame(symbol, tf):
    data = http_get(
        f"{BINANCE_URL}/fapi/v1/klines",
        {"symbol": symbol, "interval": BINANCE_INTERVALS[tf], "limit": 500},
    )
    rows = []
    for k in data:
        rows.append([
            pd.to_datetime(int(k[0]), unit="ms", utc=True),
            k[1], k[2], k[3], k[4], k[5]
        ])
    return frame_from_rows(rows)


def get_okx_frame(inst_id, tf):
    data = http_get(
        f"{OKX_URL}/api/v5/market/history-candles",
        {"instId": inst_id, "bar": OKX_INTERVALS[tf], "limit": "300"},
    )
    if data.get("code") != "0":
        raise RuntimeError(f"OKX error: {data.get('msg')}")
    rows = []
    for k in data.get("data", []):
        # OKX: ts, o, h, l, c, vol, volCcy, volCcyQuote, confirm
        if len(k) > 8 and str(k[8]) != "1":
            continue
        rows.append([
            pd.to_datetime(int(k[0]), unit="ms", utc=True),
            k[1], k[2], k[3], k[4], k[5]
        ])
    return frame_from_rows(rows)


def get_bybit_frame(symbol, tf):
    data = http_get(
        f"{BYBIT_URL}/v5/market/kline",
        {
            "category": "linear",
            "symbol": symbol.replace("-", "").replace("-SWAP", ""),
            "interval": BYBIT_INTERVALS[tf],
            "limit": 300,
        },
    )
    if data.get("retCode") != 0:
        raise RuntimeError(f"Bybit error: {data.get('retMsg')}")
    rows = []
    # Bybit returns newest first: startTime, open, high, low, close, volume, turnover
    for k in data.get("result", {}).get("list", []):
        rows.append([
            pd.to_datetime(int(k[0]), unit="ms", utc=True),
            k[1], k[2], k[3], k[4], k[5]
        ])
    return frame_from_rows(rows)


def get_crypto_frames(market):
    providers = [
        ("BINANCE", lambda tf: get_binance_frame(market["binance"], tf)),
        ("OKX", lambda tf: get_okx_frame(market["symbol"], tf)),
        ("BYBIT", lambda tf: get_bybit_frame(market["binance"], tf)),
    ]
    errors = []
    for provider_name, fetcher in providers:
        try:
            frames = {}
            for tf in TIMEFRAMES:
                df = keep_only_closed(fetcher(tf), tf)
                if len(df) < MIN_CANDLES:
                    raise RuntimeError(f"{tf}: only {len(df)} closed candles")
                frames[tf] = add_indicators(df)
            log.info("%s data source: %s", market["label"], provider_name)
            return frames, provider_name
        except Exception as exc:
            errors.append(f"{provider_name}: {exc}")
            log.warning("%s failed for %s: %s", provider_name, market["label"], exc)
    raise RuntimeError("All crypto data providers failed: " + " | ".join(errors))


# ----------------------------- GOLD DATA -----------------------------

def get_gold_frame(interval, tf):
    if not TWELVEDATA_API_KEY:
        raise RuntimeError("Missing TWELVEDATA_API_KEY")
    data = http_get(
        TWELVEDATA_URL,
        {
            "symbol": "XAU/USD",
            "interval": interval,
            "outputsize": 500,
            "apikey": TWELVEDATA_API_KEY,
            "timezone": "UTC",
        },
    )
    if "values" not in data:
        raise RuntimeError(f"Twelve Data: {data.get('message', data)}")
    rows = []
    for item in data["values"]:
        stamp = pd.to_datetime(item["datetime"], utc=True)
        rows.append([
            stamp, item["open"], item["high"], item["low"], item["close"],
            item.get("volume", 0) or 0
        ])
    df = frame_from_rows(rows)
    return keep_only_closed(df, tf)


def get_gold_frames():
    specs = {
        "1d": "1day",
        "1h": "1h",
        "15m": "15min",
        "5m": "5min",
    }
    frames = {}
    for tf, interval in specs.items():
        df = get_gold_frame(interval, tf)
        if len(df) < MIN_CANDLES:
            raise RuntimeError(f"Gold {tf}: only {len(df)} closed candles")
        frames[tf] = add_indicators(df)
        time.sleep(0.25)
    return frames, "TWELVE DATA"


# ----------------------------- INDICATORS -----------------------------

def ema(series, period):
    return series.ewm(span=period, adjust=False).mean()


def rsi(series, period=14):
    delta = series.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / period, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / period, adjust=False).mean()
    rs = gain / loss.replace(0, np.nan)
    result = 100 - (100 / (1 + rs))
    return result.fillna(50)


def atr(df, period=14):
    previous_close = df["close"].shift(1)
    tr = pd.concat([
        df["high"] - df["low"],
        (df["high"] - previous_close).abs(),
        (df["low"] - previous_close).abs(),
    ], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / period, adjust=False).mean()


def adx(df, period=14):
    up = df["high"].diff()
    down = -df["low"].diff()
    plus_dm = pd.Series(np.where((up > down) & (up > 0), up, 0.0), index=df.index)
    minus_dm = pd.Series(np.where((down > up) & (down > 0), down, 0.0), index=df.index)
    a = atr(df, period).replace(0, np.nan)
    plus_di = 100 * plus_dm.ewm(alpha=1 / period, adjust=False).mean() / a
    minus_di = 100 * minus_dm.ewm(alpha=1 / period, adjust=False).mean() / a
    dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)
    return dx.ewm(alpha=1 / period, adjust=False).mean().fillna(0), plus_di.fillna(0), minus_di.fillna(0)


def add_indicators(df):
    out = df.copy()
    out["ema20"] = ema(out["close"], 20)
    out["ema50"] = ema(out["close"], 50)
    out["ema200"] = ema(out["close"], 200)
    out["rsi"] = rsi(out["close"])
    fast = ema(out["close"], 12)
    slow = ema(out["close"], 26)
    out["macd"] = fast - slow
    out["macd_signal"] = ema(out["macd"], 9)
    out["atr"] = atr(out)
    out["adx"], out["plus_di"], out["minus_di"] = adx(out)
    out["bb_mid"] = out["close"].rolling(20).mean()
    std = out["close"].rolling(20).std()
    out["bb_upper"] = out["bb_mid"] + 2 * std
    out["bb_lower"] = out["bb_mid"] - 2 * std
    out["volume_avg"] = out["volume"].rolling(20).mean()
    out["volume_ratio"] = out["volume"] / out["volume_avg"].replace(0, np.nan)
    return out.dropna().reset_index(drop=True)


# ----------------------------- SIGNAL ANALYSIS -----------------------------

def candle_direction(row):
    if row["close"] > row["open"]:
        return "BULLISH"
    if row["close"] < row["open"]:
        return "BEARISH"
    return "NEUTRAL"


def trend_bias(row):
    if row["close"] > row["ema200"] and row["ema20"] > row["ema50"]:
        return "BUY"
    if row["close"] < row["ema200"] and row["ema20"] < row["ema50"]:
        return "SELL"
    return "NEUTRAL"


def calculate_signal(frames, market_type):
    daily = frames["1d"].iloc[-1]
    hourly = frames["1h"].iloc[-1]
    m15 = frames["15m"].iloc[-1]
    m5 = frames["5m"].iloc[-1]
    prev5 = frames["5m"].iloc[-2]

    daily_bias = trend_bias(daily)
    hourly_bias = trend_bias(hourly)
    if daily_bias == "NEUTRAL" or hourly_bias == "NEUTRAL" or daily_bias != hourly_bias:
        return None, "Higher timeframe trend is not aligned"

    direction = daily_bias
    bullish = direction == "BUY"

    # 15-minute pullback / continuation context.
    setup_points = 0
    if bullish:
        if m15["close"] > m15["ema200"]:
            setup_points += 1
        if m15["ema20"] > m15["ema50"]:
            setup_points += 1
        if 42 <= m15["rsi"] <= 68:
            setup_points += 1
        if m15["macd"] > m15["macd_signal"]:
            setup_points += 1
        trigger = (
            m5["close"] > m5["open"]
            and m5["close"] > m5["ema20"]
            and m5["close"] > prev5["high"]
            and m5["rsi"] >= 50
            and m5["macd"] > m5["macd_signal"]
        )
        momentum_ok = m5["plus_di"] > m5["minus_di"]
    else:
        if m15["close"] < m15["ema200"]:
            setup_points += 1
        if m15["ema20"] < m15["ema50"]:
            setup_points += 1
        if 32 <= m15["rsi"] <= 58:
            setup_points += 1
        if m15["macd"] < m15["macd_signal"]:
            setup_points += 1
        trigger = (
            m5["close"] < m5["open"]
            and m5["close"] < m5["ema20"]
            and m5["close"] < prev5["low"]
            and m5["rsi"] <= 50
            and m5["macd"] < m5["macd_signal"]
        )
        momentum_ok = m5["minus_di"] > m5["plus_di"]

    if not trigger:
        return None, "5-minute entry trigger not confirmed"
    if setup_points < 3:
        return None, "15-minute setup confirmation is weak"
    if m5["adx"] < 12:
        return None, "5-minute trend strength is too weak"
    if not momentum_ok:
        return None, "Directional momentum confirmation is missing"

    # Weighted technical score: trend 30, setup 25, momentum 20,
    # strength 15, volume 10 (crypto only; Gold volume is not reliable).
    trend_score = 30
    setup_score = setup_points / 4 * 25
    momentum_score = 20
    strength_score = min(15, max(0, (float(m5["adx"]) - 10) / 2))
    if market_type == "CRYPTO":
        volume_ratio = float(m5["volume_ratio"]) if pd.notna(m5["volume_ratio"]) else 0
        volume_score = min(10, max(0, volume_ratio * 5))
        total = trend_score + setup_score + momentum_score + strength_score + volume_score
        score_max = 100
    else:
        # Gold volume is not used as a confirmation input.
        total = (trend_score + setup_score + momentum_score + strength_score) / 90 * 100
        score_max = 100

    score = int(round(min(100, total)))
    if score < MIN_SIGNAL_SCORE:
        return None, f"Technical score {score}/{score_max} is below threshold"

    entry = float(m5["close"])
    current_atr = float(m5["atr"])
    if not np.isfinite(current_atr) or current_atr <= 0:
        return None, "ATR data is invalid"

    # Use the latest 5m close as the confirmed trigger reference.
    if bullish:
        stop = entry - current_atr * RISK_ATR_MULTIPLIER
        risk = entry - stop
        targets = [entry + risk * r for r in (1.5, 2.0, 3.0)]
    else:
        stop = entry + current_atr * RISK_ATR_MULTIPLIER
        risk = stop - entry
        targets = [entry - risk * r for r in (1.5, 2.0, 3.0)]

    # Use nearest completed 5m candle timestamp as deduplication key.
    candle_id = m5["timestamp"].isoformat()
    signal = {
        "direction": direction,
        "entry": entry,
        "stop": stop,
        "targets": targets,
        "score": score,
        "rsi": float(m5["rsi"]),
        "adx": float(m5["adx"]),
        "atr": current_atr,
        "candle_id": candle_id,
        "trigger_time": m5["timestamp"],
        "daily_bias": daily_bias,
        "hourly_bias": hourly_bias,
        "setup_points": setup_points,
        "volume_ratio": (
            float(m5["volume_ratio"])
            if market_type == "CRYPTO" and pd.notna(m5["volume_ratio"])
            else None
        ),
    }
    return signal, "ENTRY CONFIRMED"


def get_live_crypto_price(market):
    # Binance Futures live price, then OKX and Bybit as fallbacks.
    errors = []
    try:
        data = http_get(
            f"{BINANCE_URL}/fapi/v1/ticker/price",
            {"symbol": market["binance"]},
        )
        return float(data["price"]), "BINANCE LIVE"
    except Exception as exc:
        errors.append(str(exc))
    try:
        data = http_get(
            f"{OKX_URL}/api/v5/market/ticker",
            {"instId": market["symbol"]},
        )
        return float(data["data"][0]["last"]), "OKX LIVE"
    except Exception as exc:
        errors.append(str(exc))
    try:
        data = http_get(
            f"{BYBIT_URL}/v5/market/tickers",
            {"category": "linear", "symbol": market["binance"]},
        )
        return float(data["result"]["list"][0]["lastPrice"]), "BYBIT LIVE"
    except Exception as exc:
        errors.append(str(exc))
    raise RuntimeError("Could not get live price: " + " | ".join(errors))


def apply_entry_drift(signal, live_price):
    reference = signal["entry"]
    drift = abs(live_price - reference) / reference
    if drift > MAX_ENTRY_DRIFT_PCT:
        return False, drift
    signal["entry"] = float(live_price)
    # Recalculate levels from the new live entry using the same ATR risk.
    risk = signal["atr"] * RISK_ATR_MULTIPLIER
    if signal["direction"] == "BUY":
        signal["stop"] = signal["entry"] - risk
        signal["targets"] = [
            signal["entry"] + risk * r for r in (1.5, 2.0, 3.0)
        ]
    else:
        signal["stop"] = signal["entry"] + risk
        signal["targets"] = [
            signal["entry"] - risk * r for r in (1.5, 2.0, 3.0)
        ]
    return True, drift


# ----------------------------- CHART -----------------------------

def create_chart(df, market_label, signal, market_type):
    view = df.tail(70).copy()
    fig, ax = plt.subplots(figsize=(13, 7))
    fig.subplots_adjust(bottom=0.18, top=0.88, left=0.09, right=0.96)

    x = mdates.date2num(view["timestamp"].dt.to_pydatetime())
    if len(x) > 1:
        width = (x[1] - x[0]) * 0.62
    else:
        width = 0.003

    for idx, (_, row) in enumerate(view.iterrows()):
        rising = row["close"] >= row["open"]
        candle_color = "#16a34a" if rising else "#dc2626"
        ax.vlines(x[idx], row["low"], row["high"], color=candle_color, linewidth=1)
        lower = min(row["open"], row["close"])
        height = max(abs(row["close"] - row["open"]), 1e-9)
        rect = plt.Rectangle(
            (x[idx] - width / 2, lower),
            width,
            height,
            facecolor=candle_color,
            edgecolor=candle_color,
            linewidth=0.7,
        )
        ax.add_patch(rect)

    ax.plot(x, view["ema20"], label="EMA 20", linewidth=1.2)
    ax.plot(x, view["ema50"], label="EMA 50", linewidth=1.2)
    ax.plot(x, view["ema200"], label="EMA 200", linewidth=1.2)

    levels = [
        ("ENTRY", signal["entry"], "#2563eb"),
        ("STOP LOSS", signal["stop"], "#dc2626"),
        ("TP1", signal["targets"][0], "#16a34a"),
        ("TP2", signal["targets"][1], "#16a34a"),
        ("TP3", signal["targets"][2], "#16a34a"),
    ]
    for label, price, color in levels:
        ax.axhline(price, color=color, linestyle="--", linewidth=1.1, label=f"{label}: {price:.5f}")

    ax.set_title(
        f"{market_label} | {signal['direction']} ENTRY CONFIRMED | "
        f"Score {signal['score']}/100",
        fontsize=14,
        fontweight="bold",
    )
    ax.set_ylabel("Price")
    ax.grid(True, alpha=0.22)
    ax.xaxis_date()
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%m-%d %H:%M", tz=timezone.utc))
    ax.tick_params(axis="x", rotation=25)
    ax.legend(loc="upper left", fontsize=8, ncol=2)
    ax.text(
        0.99, 0.02,
        "Illustrative technical levels — not a guaranteed outcome",
        transform=ax.transAxes, ha="right", va="bottom", fontsize=8,
    )

    buffer = io.BytesIO()
    fig.savefig(buffer, format="png", dpi=150, bbox_inches="tight")
    plt.close(fig)
    buffer.seek(0)
    return buffer.getvalue()


# ----------------------------- TELEGRAM ALERT -----------------------------

def build_alert(market_label, market_type, signal, source, live_price=None):
    direction_emoji = "🟢" if signal["direction"] == "BUY" else "🔴"
    entry_time = fmt_time(signal["trigger_time"].to_pydatetime())
    lines = [
        f"{direction_emoji} {market_label} — {signal['direction']} ENTRY CONFIRMED",
        "━━━━━━━━━━━━━━━━━━",
        f"Entry Zone: {fmt_price(signal['entry'], market_type)}",
        f"Stop Loss: {fmt_price(signal['stop'], market_type)}",
        f"TP1: {fmt_price(signal['targets'][0], market_type)}",
        f"TP2: {fmt_price(signal['targets'][1], market_type)}",
        f"TP3: {fmt_price(signal['targets'][2], market_type)}",
        "━━━━━━━━━━━━━━━━━━",
        f"Technical Score: {signal['score']}/100 (not a win probability)",
        f"RSI(5m): {signal['rsi']:.1f} | ADX(5m): {signal['adx']:.1f}",
        f"Trend: 1D {signal['daily_bias']} / 1H {signal['hourly_bias']}",
        f"5m trigger candle: {entry_time} SLT",
        f"Alert time: {fmt_time()} SLT",
        f"Data source: {source}",
    ]
    if signal.get("volume_ratio") is not None:
        lines.append(f"Volume ratio: {signal['volume_ratio']:.2f}x")
    if live_price is not None:
        lines.append(f"Live price at check: {fmt_price(live_price, market_type)}")
    lines.extend([
        "━━━━━━━━━━━━━━━━━━",
        "⚠️ SIGNAL ONLY — no trade is placed automatically.",
        "Check spread, fees, news and your own risk before entering.",
        "Levels are technical estimates, not guaranteed targets.",
    ])
    return "\n".join(lines)


def process_market(market_label, market_type, frames, source, state, live_price=None):
    signal, reason = calculate_signal(frames, market_type)
    if not signal:
        log.info("%s: WAIT — %s", market_label, reason)
        return

    if live_price is not None:
        accepted, drift = apply_entry_drift(signal, live_price)
        if not accepted:
            log.info(
                "%s: WAIT — price moved %.3f%% from trigger; avoiding late entry",
                market_label, drift * 100,
            )
            return

    state_key = market_label.replace("/", "_")
    fingerprint = f"{signal['direction']}|{signal['candle_id']}"
    if state.get(state_key) == fingerprint:
        log.info("%s: duplicate signal skipped", market_label)
        return

    chart = create_chart(frames["5m"], market_label, signal, market_type)
    message = build_alert(market_label, market_type, signal, source, live_price)

    caption = (
        f"{market_label} | {signal['direction']} ENTRY CONFIRMED | "
        f"Score {signal['score']}/100\n"
        f"Entry {fmt_price(signal['entry'], market_type)} | "
        f"SL {fmt_price(signal['stop'], market_type)}"
    )
    photo_sent = send_telegram_photo(chart, caption)
    message_sent = send_telegram_message(message)

    if message_sent:
        state[state_key] = fingerprint
        log.info("%s: alert sent (chart=%s)", market_label, photo_sent)
    else:
        log.error("%s: alert message failed; state not updated", market_label)


# ----------------------------- MAIN -----------------------------

def main():
    log.info("Starting Supreme Signal Bot v%s", BOT_VERSION)

    if TELEGRAM_TEST_MODE:
        ok = send_telegram_message(
            f"✅ SUPREME CRYPTO + GOLD SIGNAL BOT v{BOT_VERSION}\n"
            f"Telegram connection test successful.\n"
            f"Time: {fmt_time()} SLT\n"
            "Signal-only mode: automatic trading is disabled."
        )
        log.info("Test message result: %s", ok)
        return

    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        raise RuntimeError("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in GitHub Secrets.")

    state = load_state()

    if ENABLE_CRYPTO:
        for market in CRYPTO_MARKETS:
            try:
                frames, source = get_crypto_frames(market)
                live_price, live_source = get_live_crypto_price(market)
                process_market(
                    market["label"], "CRYPTO", frames,
                    f"{source} candles / {live_source}", state, live_price
                )
            except Exception as exc:
                log.exception("Crypto scan failed for %s: %s", market["label"], exc)
            time.sleep(1)

    if ENABLE_GOLD:
        try:
            frames, source = get_gold_frames()
            process_market("XAU/USD GOLD", "GOLD", frames, source, state)
        except Exception as exc:
            log.exception("Gold scan failed: %s", exc)

    save_state(state)
    log.info("Scan completed at %s SLT", fmt_time())


if __name__ == "__main__":
    main()
