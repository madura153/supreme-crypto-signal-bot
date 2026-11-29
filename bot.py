
"""
SUPREME CRYPTO + GOLD SIGNAL BOT
Version 7.0
Multi-timeframe analysis + chart images + signal monitoring.
Signal-only: does not place trades.
"""

import os
import io
import json
import time
import logging
from datetime import datetime, timezone, timedelta

import requests
import numpy as np
import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.dates as mdates


# ========================= SETTINGS =========================

BOT_VERSION = "7.0"

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
TWELVEDATA_KEY = os.getenv("TWELVEDATA_API_KEY", "").strip()

ENABLE_CRYPTO = os.getenv("ENABLE_CRYPTO", "true").lower() == "true"
ENABLE_GOLD = os.getenv("ENABLE_GOLD", "true").lower() == "true"

MIN_SIGNAL_SCORE = int(os.getenv("MIN_SIGNAL_SCORE", "78"))
MIN_CANDLES = 220
MAX_ENTRY_DRIFT_PCT = 0.0035
ATR_MULTIPLIER = 1.5

STATE_FILE = "bot_state.json"
TZ = timezone(timedelta(hours=5, minutes=30))

TIMEFRAMES = ["4h", "1h", "15m", "5m"]

BINANCE_URL = "https://fapi.binance.com"
OKX_URL = "https://www.okx.com"
BYBIT_URL = "https://api.bybit.com"
TWELVEDATA_URL = "https://api.twelvedata.com/time_series"

MARKETS = [
    {"label": "BTC/USDT", "binance": "BTCUSDT", "okx": "BTC-USDT-SWAP"},
    {"label": "ETH/USDT", "binance": "ETHUSDT", "okx": "ETH-USDT-SWAP"},
    {"label": "XRP/USDT", "binance": "XRPUSDT", "okx": "XRP-USDT-SWAP"},
]

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": f"SupremeBot/{BOT_VERSION}"})

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
log = logging.getLogger("SUPREME")


# ========================= COMMON =========================

def now():
    return datetime.now(timezone.utc)


def sl_time():
    return datetime.now(TZ).strftime("%Y-%m-%d %I:%M:%S %p")


def http_get(url, params=None):
    response = SESSION.get(url, params=params, timeout=25)
    response.raise_for_status()
    data = response.json()

    if isinstance(data, dict):
        if data.get("status") == "error":
            raise RuntimeError(str(data.get("message", "API error")))
    return data


def send_text(message):
    if not TOKEN or not CHAT_ID:
        log.error("Telegram credentials missing")
        return False

    try:
        response = SESSION.post(
            f"https://api.telegram.org/bot{TOKEN}/sendMessage",
            data={
                "chat_id": CHAT_ID,
                "text": message,
                "disable_web_page_preview": True
            },
            timeout=25
        )
        response.raise_for_status()
        return bool(response.json().get("ok"))
    except Exception:
        log.exception("Telegram message failed")
        return False


def send_photo(image_bytes, caption):
    if not TOKEN or not CHAT_ID:
        return False

    try:
        response = SESSION.post(
            f"https://api.telegram.org/bot{TOKEN}/sendPhoto",
            data={"chat_id": CHAT_ID, "caption": caption},
            files={
                "photo": ("analysis.png", image_bytes, "image/png")
            },
            timeout=40
        )
        response.raise_for_status()
        return bool(response.json().get("ok"))
    except Exception:
        log.exception("Telegram photo failed")
        return False


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            result = json.load(f)
            return result if isinstance(result, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, default=str)


def to_frame(rows):
    df = pd.DataFrame(
        rows,
        columns=["timestamp", "open", "high", "low", "close", "volume"]
    )
    for col in ["open", "high", "low", "close", "volume"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")

    df["timestamp"] = pd.to_datetime(
        df["timestamp"], utc=True, errors="coerce"
    )
    df = df.dropna()
    df = df.drop_duplicates(subset=["timestamp"])
    return df.sort_values("timestamp").reset_index(drop=True)


def timeframe_duration(tf):
    return {
        "5m": timedelta(minutes=5),
        "15m": timedelta(minutes=15),
        "1h": timedelta(hours=1),
        "4h": timedelta(hours=4)
    }[tf]


def closed_candles(df, tf):
    if df.empty:
        return df
    end_times = df["timestamp"] + timeframe_duration(tf)
    return df.loc[end_times <= pd.Timestamp(now())].reset_index(drop=True)


# ========================= DATA SOURCES =========================

def get_binance(symbol, tf):
    data = http_get(
        f"{BINANCE_URL}/fapi/v1/klines",
        {"symbol": symbol, "interval": tf, "limit": 500}
    )
    rows = [
        [
            pd.to_datetime(int(k[0]), unit="ms", utc=True),
            k[1], k[2], k[3], k[4], k[5]
        ]
        for k in data
    ]
    return closed_candles(to_frame(rows), tf)


def get_okx(symbol, tf):
    interval = {
        "4h": "4H",
        "1h": "1H",
        "15m": "15m",
        "5m": "5m"
    }[tf]

    data = http_get(
        f"{OKX_URL}/api/v5/market/history-candles",
        {"instId": symbol, "bar": interval, "limit": "300"}
    )

    if data.get("code") != "0":
        raise RuntimeError(data.get("msg", "OKX error"))

    rows = []
    for k in data.get("data", []):
        if len(k) > 8 and str(k[8]) != "1":
            continue
        rows.append([
            pd.to_datetime(int(k[0]), unit="ms", utc=True),
            k[1], k[2], k[3], k[4], k[5]
        ])

    return closed_candles(to_frame(rows), tf)


def get_bybit(symbol, tf):
    interval = {
        "4h": "240",
        "1h": "60",
        "15m": "15",
        "5m": "5"
    }[tf]

    data = http_get(
        f"{BYBIT_URL}/v5/market/kline",
        {
            "category": "linear",
            "symbol": symbol,
            "interval": interval,
            "limit": 300
        }
    )

    if data.get("retCode") != 0:
        raise RuntimeError(data.get("retMsg", "Bybit error"))

    rows = []
    for k in data.get("result", {}).get("list", []):
        rows.append([
            pd.to_datetime(int(k[0]), unit="ms", utc=True),
            k[1], k[2], k[3], k[4], k[5]
        ])

    return closed_candles(to_frame(rows), tf)


def get_crypto_frames(market):
    providers = [
        ("BINANCE", lambda tf: get_binance(market["binance"], tf)),
        ("OKX", lambda tf: get_okx(market["okx"], tf)),
        ("BYBIT", lambda tf: get_bybit(market["binance"], tf))
    ]

    errors = []
    for name, fetcher in providers:
        try:
            frames = {}
            for tf in TIMEFRAMES:
                df = fetcher(tf)
                if len(df) < MIN_CANDLES:
                    raise RuntimeError(
                        f"{tf}: insufficient closed candles ({len(df)})"
                    )
                frames[tf] = add_indicators(df)

            return frames, name

        except Exception as exc:
            errors.append(f"{name}: {exc}")
            log.warning("%s failed: %s", name, exc)

    raise RuntimeError("All crypto sources failed: " + " | ".join(errors))


def get_gold_frames():
    if not TWELVEDATA_KEY:
        raise RuntimeError("TWELVEDATA_API_KEY missing")

    intervals = {
        "4h": "4h",
        "1h": "1h",
        "15m": "15min",
        "5m": "5min"
    }

    frames = {}
    for tf, interval in intervals.items():
        data = http_get(
            TWELVEDATA_URL,
            {
                "symbol": "XAU/USD",
                "interval": interval,
                "outputsize": 500,
                "apikey": TWELVEDATA_KEY,
                "timezone": "UTC"
            }
        )

        if "values" not in data:
            raise RuntimeError(
                f"Twelve Data error: {data.get('message', data)}"
            )

        rows = []
        for item in data["values"]:
            rows.append([
                pd.to_datetime(item["datetime"], utc=True),
                item["open"],
                item["high"],
                item["low"],
                item["close"],
                item.get("volume", 0) or 0
            ])

        df = closed_candles(to_frame(rows), tf)

        if len(df) < MIN_CANDLES:
            raise RuntimeError(
                f"Gold {tf}: insufficient candles ({len(df)})"
            )

        frames[tf] = add_indicators(df)
        time.sleep(0.3)

    return frames, "TWELVE DATA"


# ========================= INDICATORS =========================

def ema(series, period):
    return series.ewm(span=period, adjust=False).mean()


def calculate_atr(df, period=14):
    prev = df["close"].shift(1)
    tr = pd.concat([
        df["high"] - df["low"],
        (df["high"] - prev).abs(),
        (df["low"] - prev).abs()
    ], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / period, adjust=False).mean()


def calculate_rsi(series, period=14):
    delta = series.diff()
    gain = delta.clip(lower=0).ewm(
        alpha=1 / period, adjust=False
    ).mean()
    loss = (-delta.clip(upper=0)).ewm(
        alpha=1 / period, adjust=False
    ).mean()
    rs = gain / loss.replace(0, np.nan)
    return (100 - (100 / (1 + rs))).fillna(50)


def calculate_adx(df, period=14):
    up = df["high"].diff()
    down = -df["low"].diff()

    plus_dm = pd.Series(
        np.where((up > down) & (up > 0), up, 0.0),
        index=df.index
    )
    minus_dm = pd.Series(
        np.where((down > up) & (down > 0), down, 0.0),
        index=df.index
    )

    atr_value = calculate_atr(df, period).replace(0, np.nan)
    plus_di = 100 * plus_dm.ewm(
        alpha=1 / period, adjust=False
    ).mean() / atr_value
    minus_di = 100 * minus_dm.ewm(
        alpha=1 / period, adjust=False
    ).mean() / atr_value

    dx = 100 * (plus_di - minus_di).abs() / (
        plus_di + minus_di
    ).replace(0, np.nan)

    return (
        dx.ewm(alpha=1 / period, adjust=False).mean().fillna(0),
        plus_di.fillna(0),
        minus_di.fillna(0)
    )


def add_indicators(df):
    out = df.copy()

    out["ema20"] = ema(out["close"], 20)
    out["ema50"] = ema(out["close"], 50)
    out["ema200"] = ema(out["close"], 200)
    out["rsi"] = calculate_rsi(out["close"])

    macd_fast = ema(out["close"], 12)
    macd_slow = ema(out["close"], 26)
    out["macd"] = macd_fast - macd_slow
    out["macd_signal"] = ema(out["macd"], 9)

    out["atr"] = calculate_atr(out)
    out["adx"], out["plus_di"], out["minus_di"] = calculate_adx(out)

    out["bb_mid"] = out["close"].rolling(20).mean()
    deviation = out["close"].rolling(20).std()
    out["bb_upper"] = out["bb_mid"] + 2 * deviation
    out["bb_lower"] = out["bb_mid"] - 2 * deviation

    out["volume_avg"] = out["volume"].rolling(20).mean()
    out["volume_ratio"] = (
        out["volume"] / out["volume_avg"].replace(0, np.nan)
    )

    return out.replace([np.inf, -np.inf], np.nan).dropna().reset_index(drop=True)


# ========================= MARKET ANALYSIS =========================

def trend(row):
    if row["close"] > row["ema200"] and row["ema20"] > row["ema50"]:
        return "BUY"
    if row["close"] < row["ema200"] and row["ema20"] < row["ema50"]:
        return "SELL"
    return "NEUTRAL"


def analyse_market(frames, market_type):
    h4 = frames["4h"].iloc[-1]
    h1 = frames["1h"].iloc[-1]
    m15 = frames["15m"].iloc[-1]
    m5 = frames["5m"].iloc[-1]
    prev5 = frames["5m"].iloc[-2]

    h4_bias = trend(h4)
    h1_bias = trend(h1)
    m15_bias = trend(m15)

    if h4_bias == "NEUTRAL" or h4_bias != h1_bias:
        return None, {
            "status": "WAIT",
            "reason": "4H and 1H trend not aligned",
            "bias": h4_bias,
            "support": float(frames["15m"]["low"].tail(30).min()),
            "resistance": float(frames["15m"]["high"].tail(30).max())
        }

    direction = h4_bias
    bullish = direction == "BUY"

    setup = 0
    if bullish:
        setup += int(m15["close"] > m15["ema200"])
        setup += int(m15["ema20"] > m15["ema50"])
        setup += int(42 <= m15["rsi"] <= 68)
        setup += int(m15["macd"] > m15["macd_signal"])

        trigger = (
            m5["close"] > m5["open"]
            and m5["close"] > m5["ema20"]
            and m5["close"] > prev5["high"]
            and m5["rsi"] >= 50
            and m5["macd"] > m5["macd_signal"]
            and m5["plus_di"] > m5["minus_di"]
        )
    else:
        setup += int(m15["close"] < m15["ema200"])
        setup += int(m15["ema20"] < m15["ema50"])
        setup += int(32 <= m15["rsi"] <= 58)
        setup += int(m15["macd"] < m15["macd_signal"])

        trigger = (
            m5["close"] < m5["open"]
            and m5["close"] < m5["ema20"]
            and m5["close"] < prev5["low"]
            and m5["rsi"] <= 50
            and m5["macd"] < m5["macd_signal"]
            and m5["minus_di"] > m5["plus_di"]
        )

    strength_ok = m5["adx"] >= 15
    m15_ok = m15_bias == direction
    bb_ok = (
        m5["close"] > m5["bb_mid"]
        if bullish else m5["close"] < m5["bb_mid"]
    )

    volume_ok = True
    if market_type == "CRYPTO":
        volume_ok = (
            pd.notna(m5["volume_ratio"])
            and float(m5["volume_ratio"]) >= 0.8
        )

    score = 0
    score += 25
    score += setup / 4 * 25
    score += min(15, max(0, (float(m5["adx"]) - 10) / 2))
    score += 15 if bb_ok else 0
    score += 10 if volume_ok else 0
    score += 10 if m15_ok else 0
    score = int(round(min(100, score)))

    support = float(frames["15m"]["low"].tail(30).min())
    resistance = float(frames["15m"]["high"].tail(30).max())

    analysis = {
        "status": "WAIT",
        "reason": "Entry confirmation incomplete",
        "bias": direction,
        "score": score,
        "support": support,
        "resistance": resistance
    }

    if not m15_ok:
        analysis["reason"] = "15M setup not aligned"
    elif setup < 3:
        analysis["reason"] = "15M setup is weak"
    elif not strength_ok:
        analysis["reason"] = "ADX trend strength is weak"
    elif not trigger:
        analysis["reason"] = "5M entry trigger not confirmed"
    elif not volume_ok:
        analysis["reason"] = "Volume confirmation is weak"
    elif score < MIN_SIGNAL_SCORE:
        analysis["reason"] = "Technical score below threshold"

    if analysis["reason"] != "Entry confirmation incomplete":
        return None, analysis

    entry = float(m5["close"])
    atr_value = float(m5["atr"])

    if not np.isfinite(atr_value) or atr_value <= 0:
        analysis["reason"] = "Invalid ATR"
        return None, analysis

    risk = atr_value * ATR_MULTIPLIER

    if bullish:
        stop = entry - risk
        targets = [entry + risk * x for x in (1.5, 2.0, 3.0)]
    else:
        stop = entry + risk
        targets = [entry - risk * x for x in (1.5, 2.0, 3.0)]

    signal = {
        "direction": direction,
        "entry": entry,
        "stop": stop,
        "targets": targets,
        "score": score,
        "atr": atr_value,
        "candle_id": m5["timestamp"].isoformat(),
        "created_at": now().isoformat(),
        "status": "ACTIVE",
        "last_update": now().isoformat(),
        "tp1_hit": False,
        "tp2_hit": False
    }

    analysis["status"] = "ENTRY CONFIRMED"
    analysis["reason"] = "All required confirmations passed"

    return signal, analysis


# ========================= CHART IMAGE =========================

def create_chart(df, label, market_type, analysis, signal=None):
    view = df.tail(70).copy()

    fig, ax = plt.subplots(figsize=(13, 7))
    fig.subplots_adjust(bottom=0.18, top=0.86)

    x = mdates.date2num(view["timestamp"].dt.to_pydatetime())
    width = (x[1] - x[0]) * 0.6 if len(x) > 1 else 0.003

    for i, (_, row) in enumerate(view.iterrows()):
        rising = row["close"] >= row["open"]
        color = "#16a34a" if rising else "#dc2626"

        ax.vlines(x[i], row["low"], row["high"], color=color, linewidth=1)
        lower = min(row["open"], row["close"])
        height = max(abs(row["close"] - row["open"]), 1e-9)

        ax.add_patch(
            plt.Rectangle(
                (x[i] - width / 2, lower),
                width,
                height,
                facecolor=color,
                edgecolor=color
            )
        )

    ax.plot(x, view["ema20"], label="EMA 20")
    ax.plot(x, view["ema50"], label="EMA 50")
    ax.plot(x, view["ema200"], label="EMA 200")

    support = analysis.get("support")
    resistance = analysis.get("resistance")

    ax.axhline(
        support, color="#16a34a", linestyle=":",
        label=f"Support {support:.4f}"
    )
    ax.axhline(
        resistance, color="#dc2626", linestyle=":",
        label=f"Resistance {resistance:.4f}"
    )

    if signal:
        ax.axhline(
            signal["entry"], color="#2563eb", linestyle="--",
            label=f"ENTRY {signal['entry']:.5f}"
        )
        ax.axhline(
            signal["stop"], color="#dc2626", linestyle="--",
            label=f"STOP {signal['stop']:.5f}"
        )
        for i, target in enumerate(signal["targets"], 1):
            ax.axhline(
                target, color="#16a34a", linestyle="--",
                label=f"TP{i} {target:.5f}"
            )

    bias = analysis.get("bias", "NEUTRAL")
    status = analysis.get("status", "WAIT")

    title_color = "#d4a017" if market_type == "GOLD" else "#2563eb"

    ax.set_title(
        f"{label} | {status} | Trend: {bias} | "
        f"Score: {analysis.get('score', 0)}/100",
        color=title_color,
        fontsize=13,
        fontweight="bold"
    )

    ax.grid(True, alpha=0.2)
    ax.xaxis_date()
    ax.xaxis.set_major_formatter(
        mdates.DateFormatter("%m-%d %H:%M", tz=timezone.utc)
    )
    ax.tick_params(axis="x", rotation=25)
    ax.legend(loc="upper left", fontsize=7, ncol=2)

    ax.text(
        0.99, 0.02,
        "Technical analysis only - not guaranteed",
        transform=ax.transAxes,
        ha="right",
        fontsize=8
    )

    buffer = io.BytesIO()
    fig.savefig(buffer, format="png", dpi=140, bbox_inches="tight")
    plt.close(fig)
    buffer.seek(0)
    return buffer.getvalue()


# ========================= SIGNAL MESSAGES =========================

def price_text(value, market_type):
    if market_type == "GOLD":
        return f"{value:,.2f}"
    if value >= 1000:
        return f"{value:,.2f}"
    if value >= 1:
        return f"{value:.4f}"
    return f"{value:.6f}"


def analysis_message(label, market_type, analysis, source):
    if market_type == "GOLD":
        heading = "🟡 GOLD MARKET ANALYSIS"
    else:
        heading = "🔵 CRYPTO MARKET ANALYSIS"

    return (
        f"{heading}\n"
        f"{label}\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"Market Direction: {analysis.get('bias')}\n"
        f"Analysis Status: {analysis.get('status')}\n"
        f"Technical Score: {analysis.get('score', 0)}/100\n"
        f"Support: {price_text(analysis['support'], market_type)}\n"
        f"Resistance: {price_text(analysis['resistance'], market_type)}\n"
        f"Reason: {analysis.get('reason')}\n"
        f"Data Source: {source}\n"
        f"Time: {sl_time()} SLT\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        "WAIT if entry confirmation is incomplete."
    )


def entry_message(label, market_type, signal):
    heading = (
        "🟡 GOLD SIGNAL"
        if market_type == "GOLD"
        else "🔵 CRYPTO SIGNAL"
    )

    return (
        f"{heading}\n"
        f"{label} — {signal['direction']}\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"ENTRY: {price_text(signal['entry'], market_type)}\n"
        f"STOP LOSS: {price_text(signal['stop'], market_type)}\n"
        f"TP1: {price_text(signal['targets'][0], market_type)}\n"
        f"TP2: {price_text(signal['targets'][1], market_type)}\n"
        f"TP3: {price_text(signal['targets'][2], market_type)}\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"Technical Score: {signal['score']}/100\n"
        "Score is not a win probability.\n"
        "Confirmation: 4H + 1H + 15M + 5M\n"
        f"Time: {sl_time()} SLT\n"
        "Signal only — no automatic trade execution."
    )


# ========================= FOLLOW-UP MONITOR =========================

def monitor_signal(label, market_type, frames, state, current_price):
    active = state.get("active")
    if not isinstance(active, dict):
        return

    direction = active["direction"]
    stop = float(active["stop"])
    targets = [float(x) for x in active["targets"]]

    h4_bias = trend(frames["4h"].iloc[-1])
    h1_bias = trend(frames["1h"].iloc[-1])

    status = "STILL VALID"
    reason = "Original trend and entry conditions remain valid"

    if direction == "BUY":
        if current_price <= stop:
            status = "SL HIT"
            reason = "Price reached Stop Loss"
        elif current_price >= targets[2]:
            status = "TP3 HIT"
            reason = "Final target reached"
        elif current_price >= targets[1]:
            status = "TP2 HIT"
            reason = "Second target reached"
            active["tp2_hit"] = True
        elif current_price >= targets[0]:
            status = "TP1 HIT"
            reason = "First target reached"
            active["tp1_hit"] = True
        elif h4_bias != "BUY" or h1_bias != "BUY":
            status = "INVALIDATED"
            reason = "Higher timeframe trend changed"

    else:
        if current_price >= stop:
            status = "SL HIT"
            reason = "Price reached Stop Loss"
        elif current_price <= targets[2]:
            status = "TP3 HIT"
            reason = "Final target reached"
        elif current_price <= targets[1]:
            status = "TP2 HIT"
            reason = "Second target reached"
            active["tp2_hit"] = True
        elif current_price <= targets[0]:
            status = "TP1 HIT"
            reason = "First target reached"
            active["tp1_hit"] = True
        elif h4_bias != "SELL" or h1_bias != "SELL":
            status = "INVALIDATED"
            reason = "Higher timeframe trend changed"

    old_status = active.get("last_status", "ENTRY CONFIRMED")

    # Send only on a status change to avoid Telegram spam.
    if status != old_status:
        message = (
            f"📊 SIGNAL FOLLOW-UP\n"
            f"{label} — {direction}\n"
            f"Status: {status}\n"
            f"Current Price: {price_text(current_price, market_type)}\n"
            f"Reason: {reason}\n"
            f"Time: {sl_time()} SLT\n"
            "This is a monitoring update, not a new entry."
        )

        if send_text(message):
            active["last_status"] = status

    active["last_update"] = now().isoformat()

    if status in ("SL HIT", "TP3 HIT", "INVALIDATED"):
        state.pop("active", None)


# ========================= MARKET PROCESSING =========================

def process_market(label, market_type, frames, source, state, current_price):
    key = label.replace("/", "_")

    # Monitor an existing signal before searching for another.
    monitor_signal(label, market_type, frames, state, current_price)

    signal, analysis = analyse_market(frames, market_type)

    # Analysis image: send only when the 15m candle or analysis status changes.
    candle_id = frames["15m"].iloc[-1]["timestamp"].isoformat()
    analysis_key = (
        f"{analysis.get('status')}|{analysis.get('bias')}|"
        f"{analysis.get('reason')}|{candle_id}"
    )

    if state.get(f"{key}_analysis") != analysis_key:
        chart = create_chart(
            frames["5m"], label, market_type, analysis, signal
        )
        caption = (
            f"{label} | {analysis.get('status')} | "
            f"Trend: {analysis.get('bias')}"
        )

        if send_photo(chart, caption):
            send_text(
                analysis_message(label, market_type, analysis, source)
            )
            state[f"{key}_analysis"] = analysis_key

    if not signal:
        log.info("%s WAIT: %s", label, analysis.get("reason"))
        return

    if state.get("active"):
        log.info("%s: active signal already being monitored", label)
        return

    reference = signal["entry"]
    drift = abs(current_price - reference) / reference

    if drift > MAX_ENTRY_DRIFT_PCT:
        log.info("%s: entry too far from trigger; skipped", label)
        return

    # Use current price as the reference entry and recalculate risk levels.
    signal["entry"] = current_price
    risk = signal["atr"] * ATR_MULTIPLIER

    if signal["direction"] == "BUY":
        signal["stop"] = current_price - risk
        signal["targets"] = [
            current_price + risk * x for x in (1.5, 2.0, 3.0)
        ]
    else:
        signal["stop"] = current_price + risk
        signal["targets"] = [
            current_price - risk * x for x in (1.5, 2.0, 3.0)
        ]

    chart = create_chart(
        frames["5m"], label, market_type, analysis, signal
    )

    if send_photo(chart, f"{label} — {signal['direction']} ENTRY CONFIRMED"):
        if send_text(entry_message(label, market_type, signal)):
            signal["last_status"] = "ENTRY CONFIRMED"
            state["active"] = signal
            log.info("%s entry signal sent", label)


# ========================= LIVE PRICES =========================

def get_crypto_price(market):
    errors = []

    try:
        data = http_get(
            f"{BINANCE_URL}/fapi/v1/ticker/price",
            {"symbol": market["binance"]}
        )
        return float(data["price"])
    except Exception as exc:
        errors.append(str(exc))

    try:
        data = http_get(
            f"{OKX_URL}/api/v5/market/ticker",
            {"instId": market["okx"]}
        )
        return float(data["data"][0]["last"])
    except Exception as exc:
        errors.append(str(exc))

    try:
        data = http_get(
            f"{BYBIT_URL}/v5/market/tickers",
            {"category": "linear", "symbol": market["binance"]}
        )
        return float(data["result"]["list"][0]["lastPrice"])
    except Exception as exc:
        errors.append(str(exc))

    raise RuntimeError("Live price unavailable: " + " | ".join(errors))


# ========================= MAIN =========================

def main():
    log.info("Starting SUPREME BOT v%s", BOT_VERSION)

    if not TOKEN or not CHAT_ID:
        raise RuntimeError("Telegram secrets are missing")

    state = load_state()

    if ENABLE_CRYPTO:
        for market in MARKETS:
            try:
                frames, source = get_crypto_frames(market)
                live_price = get_crypto_price(market)

                process_market(
                    market["label"],
                    "CRYPTO",
                    frames,
                    source,
                    state,
                    live_price
                )
            except Exception:
                log.exception("Crypto scan failed: %s", market["label"])

            time.sleep(1)

    if ENABLE_GOLD:
        try:
            frames, source = get_gold_frames()
            # Gold price uses latest completed 5m candle.
            gold_price = float(frames["5m"].iloc[-1]["close"])

            process_market(
                "XAU/USD GOLD",
                "GOLD",
                frames,
                source,
                state,
                gold_price
            )
        except Exception:
            log.exception("Gold scan failed")

    save_state(state)
    log.info("Scan completed at %s", sl_time())


if __name__ == "__main__":
    main()
