"""
SUPREME CRYPTO SIGNAL BOT v7.6
Signal-only bot. Does NOT place trades.
Markets: BTC/USDT, ETH/USDT, XRP/USDT
"""

import os
import io
import json
import time
import logging
from datetime import datetime, timezone, timedelta
from decimal import Decimal, ROUND_HALF_UP, ROUND_FLOOR, ROUND_CEILING

import requests
import numpy as np
import pandas as pd
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.dates as mdates


# ================= SETTINGS =================

VERSION = "7.6"

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

MIN_SCORE = int(os.getenv("MIN_SIGNAL_SCORE", "68"))
MIN_CANDLES = 220
MAX_ENTRY_DRIFT = 0.0045
ATR_MULTIPLIER = 1.5

TIMEFRAMES = ["4h", "1h", "15m", "5m"]
NO_SIGNAL_INTERVAL = 3 * 60 * 60

STATE_FILE = "bot_state.json"
SL_TZ = timezone(timedelta(hours=5, minutes=30))

BINANCE = "https://fapi.binance.com"
OKX = "https://www.okx.com"
BYBIT = "https://api.bybit.com"

MARKETS = [
    {"label": "BTC/USDT", "symbol": "BTCUSDT", "okx": "BTC-USDT-SWAP"},
    {"label": "ETH/USDT", "symbol": "ETHUSDT", "okx": "ETH-USDT-SWAP"},
    {"label": "XRP/USDT", "symbol": "XRPUSDT", "okx": "XRP-USDT-SWAP"},
]

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": f"SupremeCryptoBot/{VERSION}"})

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
log = logging.getLogger("SUPREME")


# ================= COMMON =================

def utc_now():
    return datetime.now(timezone.utc)


def sl_now():
    return datetime.now(SL_TZ).strftime("%Y-%m-%d %I:%M %p")


def api_get(url, params=None):
    response = SESSION.get(url, params=params, timeout=25)
    response.raise_for_status()
    data = response.json()

    if isinstance(data, dict):
        if data.get("code") not in (None, "0", 0):
            raise RuntimeError(data.get("msg", "API error"))
        if data.get("retCode") not in (None, 0):
            raise RuntimeError(data.get("retMsg", "API error"))

    return data


def telegram_call(method, data=None, files=None):
    if not TOKEN or not CHAT_ID:
        raise RuntimeError("Telegram token or chat ID missing")

    url = f"https://api.telegram.org/bot{TOKEN}/{method}"

    response = SESSION.post(
        url,
        data=data,
        files=files,
        timeout=40
    )
    response.raise_for_status()

    result = response.json()
    if not result.get("ok"):
        raise RuntimeError(
            f"Telegram {method} rejected request: "
            f"{result.get('description', 'unknown error')}"
        )

    return result


def send_text(message):
    try:
        telegram_call(
            "sendMessage",
            {
                "chat_id": CHAT_ID,
                "text": message,
                "parse_mode": "HTML",
                "disable_web_page_preview": True
            }
        )
        return True
    except Exception:
        log.exception("Telegram sendMessage failed")
        return False


def send_photo(image_bytes, caption=""):
    try:
        data = {"chat_id": CHAT_ID}

        if caption:
            data["caption"] = caption[:950]
            data["parse_mode"] = "HTML"

        telegram_call(
            "sendPhoto",
            data,
            {"photo": ("analysis.png", image_bytes, "image/png")}
        )
        return True
    except Exception:
        log.exception("Telegram sendPhoto failed")
        return False


def verify_telegram():
    if not TOKEN or not CHAT_ID:
        raise RuntimeError("Telegram secrets are missing")

    result = SESSION.get(
        f"https://api.telegram.org/bot{TOKEN}/getMe",
        timeout=20
    ).json()

    if not result.get("ok"):
        raise RuntimeError("Telegram bot token verification failed")

    chat = SESSION.get(
        f"https://api.telegram.org/bot{TOKEN}/getChat",
        params={"chat_id": CHAT_ID},
        timeout=20
    ).json()

    if not chat.get("ok"):
        raise RuntimeError(
            "Telegram chat verification failed: "
            + str(chat.get("description", "unknown error"))
        )

    log.info("Telegram bot and chat verification passed")


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as file:
            state = json.load(file)
            return state if isinstance(state, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as file:
        json.dump(state, file, indent=2, default=str)


def tf_minutes(tf):
    return {"5m": 5, "15m": 15, "1h": 60, "4h": 240}[tf]


def to_dataframe(rows):
    df = pd.DataFrame(
        rows,
        columns=["timestamp", "open", "high", "low", "close", "volume"]
    )

    for col in ["open", "high", "low", "close", "volume"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")

    df["timestamp"] = pd.to_datetime(
        df["timestamp"], utc=True, errors="coerce"
    )

    df = df.dropna().drop_duplicates("timestamp")
    df = df.sort_values("timestamp").reset_index(drop=True)

    # Exclude currently forming candles.
    candle_end = df["timestamp"] + pd.to_timedelta(
        tf_minutes("5m"), unit="m"
    )
    return df


def remove_open_candles(df, tf):
    if df.empty:
        return df

    end_time = df["timestamp"] + pd.to_timedelta(
        tf_minutes(tf), unit="m"
    )

    return df.loc[end_time <= pd.Timestamp(utc_now())].reset_index(drop=True)


# ================= MARKET DATA =================

def get_binance(symbol, tf):
    data = api_get(
        f"{BINANCE}/fapi/v1/klines",
        {"symbol": symbol, "interval": tf, "limit": 500}
    )

    rows = [
        [
            pd.to_datetime(int(k[0]), unit="ms", utc=True),
            k[1], k[2], k[3], k[4], k[5]
        ]
        for k in data
    ]

    return remove_open_candles(to_dataframe(rows), tf)


def get_okx(symbol, tf):
    bars = {"4h": "4H", "1h": "1H", "15m": "15m", "5m": "5m"}

    data = api_get(
        f"{OKX}/api/v5/market/history-candles",
        {"instId": symbol, "bar": bars[tf], "limit": "300"}
    )

    rows = []
    for k in data.get("data", []):
        if len(k) > 8 and str(k[8]) != "1":
            continue

        rows.append([
            pd.to_datetime(int(k[0]), unit="ms", utc=True),
            k[1], k[2], k[3], k[4], k[5]
        ])

    return remove_open_candles(to_dataframe(rows), tf)


def get_bybit(symbol, tf):
    intervals = {"4h": "240", "1h": "60", "15m": "15", "5m": "5"}

    data = api_get(
        f"{BYBIT}/v5/market/kline",
        {
            "category": "linear",
            "symbol": symbol,
            "interval": intervals[tf],
            "limit": 300
        }
    )

    rows = [
        [
            pd.to_datetime(int(k[0]), unit="ms", utc=True),
            k[1], k[2], k[3], k[4], k[5]
        ]
        for k in data.get("result", {}).get("list", [])
    ]

    return remove_open_candles(to_dataframe(rows), tf)


def fetch_frames(market):
    providers = [
        ("BINANCE", lambda tf: get_binance(market["symbol"], tf)),
        ("OKX", lambda tf: get_okx(market["okx"], tf)),
        ("BYBIT", lambda tf: get_bybit(market["symbol"], tf))
    ]

    errors = []

    for name, fetcher in providers:
        try:
            frames = {}

            for tf in TIMEFRAMES:
                df = fetcher(tf)

                if df is None or len(df) < MIN_CANDLES:
                    raise RuntimeError(
                        f"{tf} has insufficient closed candles"
                    )

                frames[tf] = add_indicators(df)

            log.info("Using %s data for %s", name, market["label"])
            return frames, name

        except Exception as exc:
            errors.append(f"{name}: {exc}")
            log.warning("%s failed: %s", name, exc)

    raise RuntimeError("All providers failed: " + " | ".join(errors))


def get_live_price(market, provider):
    if provider == "BINANCE":
        data = api_get(
            f"{BINANCE}/fapi/v1/ticker/price",
            {"symbol": market["symbol"]}
        )
        return float(data["price"])

    if provider == "OKX":
        data = api_get(
            f"{OKX}/api/v5/market/ticker",
            {"instId": market["okx"]}
        )
        return float(data["data"][0]["last"])

    data = api_get(
        f"{BYBIT}/v5/market/tickers",
        {"category": "linear", "symbol": market["symbol"]}
    )
    return float(data["result"]["list"][0]["lastPrice"])


def get_tick(market, provider):
    if provider == "BINANCE":
        data = api_get(f"{BINANCE}/fapi/v1/exchangeInfo")

        for item in data.get("symbols", []):
            if item.get("symbol") == market["symbol"]:
                for filt in item.get("filters", []):
                    if filt.get("filterType") == "PRICE_FILTER":
                        return filt["tickSize"]

    elif provider == "OKX":
        data = api_get(
            f"{OKX}/api/v5/public/instruments",
            {"instType": "SWAP", "instId": market["okx"]}
        )
        if data.get("data"):
            return data["data"][0]["tickSz"]

    elif provider == "BYBIT":
        data = api_get(
            f"{BYBIT}/v5/market/instruments-info",
            {"category": "linear", "symbol": market["symbol"]}
        )
        items = data.get("result", {}).get("list", [])
        if items:
            return items[0]["priceFilter"]["tickSize"]

    raise RuntimeError("Exchange tick size unavailable")


def round_tick(value, tick, rounding=ROUND_HALF_UP):
    step = Decimal(str(tick))
    if step <= 0:
        raise ValueError("Invalid tick size")

    return float(
        (Decimal(str(value)) / step).to_integral_value(
            rounding=rounding
        ) * step
    )


def format_price(value, tick):
    decimals = max(
        0,
        -Decimal(str(tick)).normalize().as_tuple().exponent
    )
    rounded = round_tick(value, tick)
    return f"{rounded:,.{decimals}f}"


# ================= INDICATORS =================

def ema(series, period):
    return series.ewm(span=period, adjust=False).mean()


def calculate_atr(df, period=14):
    previous = df["close"].shift(1)

    true_range = pd.concat([
        df["high"] - df["low"],
        (df["high"] - previous).abs(),
        (df["low"] - previous).abs()
    ], axis=1).max(axis=1)

    return true_range.ewm(
        alpha=1 / period, adjust=False
    ).mean()


def calculate_rsi(series, period=14):
    delta = series.diff()

    gain = delta.clip(lower=0).ewm(
        alpha=1 / period, adjust=False
    ).mean()

    loss = (-delta.clip(upper=0)).ewm(
        alpha=1 / period, adjust=False
    ).mean()

    rs = gain / loss.replace(0, np.nan)
    return (100 - 100 / (1 + rs)).fillna(50)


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

    atr = calculate_atr(df, period).replace(0, np.nan)

    plus_di = 100 * plus_dm.ewm(
        alpha=1 / period, adjust=False
    ).mean() / atr

    minus_di = 100 * minus_dm.ewm(
        alpha=1 / period, adjust=False
    ).mean() / atr

    dx = 100 * (plus_di - minus_di).abs() / (
        plus_di + minus_di
    ).replace(0, np.nan)

    adx = dx.ewm(alpha=1 / period, adjust=False).mean()

    return adx.fillna(0), plus_di.fillna(0), minus_di.fillna(0)


def add_indicators(df):
    out = df.copy()

    out["ema20"] = ema(out["close"], 20)
    out["ema50"] = ema(out["close"], 50)
    out["ema200"] = ema(out["close"], 200)
    out["rsi"] = calculate_rsi(out["close"])

    macd = ema(out["close"], 12) - ema(out["close"], 26)
    out["macd"] = macd
    out["macd_signal"] = ema(macd, 9)

    out["atr"] = calculate_atr(out)
    out["adx"], out["plus_di"], out["minus_di"] = calculate_adx(out)

    out["bb_mid"] = out["close"].rolling(20).mean()
    deviation = out["close"].rolling(20).std()
    out["bb_upper"] = out["bb_mid"] + 2 * deviation
    out["bb_lower"] = out["bb_mid"] - 2 * deviation

    out["volume_avg"] = out["volume"].rolling(20).mean()
    out["volume_ratio"] = (
        out["volume"] / out["volume_avg"].replace(0, np.nan)
    ).fillna(1.0)

    return (
        out.replace([np.inf, -np.inf], np.nan)
        .dropna()
        .reset_index(drop=True)
    )


# ================= SIGNAL ANALYSIS =================

def get_trend(row):
    if row["close"] > row["ema200"] and row["ema20"] > row["ema50"]:
        return "BUY"

    if row["close"] < row["ema200"] and row["ema20"] < row["ema50"]:
        return "SELL"

    return "NEUTRAL"


def analyse(frames):
    """Find a tradable setup using 4H context, 1H direction, 15M setup and 5M trigger.

    The 4H trend is context, not a mandatory alignment gate. This avoids
    discarding every 1H/15M opportunity during normal higher-timeframe
    pullbacks, while still rewarding aligned trends in the score.
    """
    h4 = frames["4h"].iloc[-1]
    h1 = frames["1h"].iloc[-1]
    m15 = frames["15m"].iloc[-1]
    m5 = frames["5m"].iloc[-1]
    previous = frames["5m"].iloc[-2]

    h4_trend = get_trend(h4)
    h1_trend = get_trend(h1)
    m15_trend = get_trend(m15)

    # 1H is the primary directional timeframe. If neutral, use 15M only
    # when it has a clear trend. Do not force the 4H to match.
    if h1_trend != "NEUTRAL":
        direction = h1_trend
    elif m15_trend != "NEUTRAL":
        direction = m15_trend
    else:
        return None, "1H and 15M direction are unclear"

    bullish = direction == "BUY"

    # Avoid taking a setup directly against a clear 15M trend. A neutral
    # 15M trend is allowed if its momentum/structure supports the trade.
    if m15_trend not in ("NEUTRAL", direction):
        return None, "15M trend is opposing the setup"

    if bullish:
        h1_momentum = (
            h1["rsi"] >= 48
            and h1["macd"] >= h1["macd_signal"]
        )
        m15_momentum = (
            m15["rsi"] >= 48
            and m15["macd"] >= m15["macd_signal"]
            and m15["plus_di"] >= m15["minus_di"]
        )
        m5_momentum = (
            m5["rsi"] >= 50
            and m5["macd"] > m5["macd_signal"]
        )
        candle_direction = m5["close"] > m5["open"]
        breakout = m5["close"] > previous["high"]
        reclaim = m5["close"] > m5["ema20"] and previous["close"] <= previous["ema20"]
        rejection = (
            m5["low"] < previous["low"]
            and m5["close"] > previous["low"]
            and m5["close"] > m5["open"]
        )
        di_ok = m5["plus_di"] > m5["minus_di"]
        bb_ok = m5["close"] >= m5["bb_mid"]
    else:
        h1_momentum = (
            h1["rsi"] <= 52
            and h1["macd"] <= h1["macd_signal"]
        )
        m15_momentum = (
            m15["rsi"] <= 52
            and m15["macd"] <= m15["macd_signal"]
            and m15["minus_di"] >= m15["plus_di"]
        )
        m5_momentum = (
            m5["rsi"] <= 50
            and m5["macd"] < m5["macd_signal"]
        )
        candle_direction = m5["close"] < m5["open"]
        breakout = m5["close"] < previous["low"]
        reclaim = m5["close"] < m5["ema20"] and previous["close"] >= previous["ema20"]
        rejection = (
            m5["high"] > previous["high"]
            and m5["close"] < previous["high"]
            and m5["close"] < m5["open"]
        )
        di_ok = m5["minus_di"] > m5["plus_di"]
        bb_ok = m5["close"] <= m5["bb_mid"]

    # Trigger can be a breakout, EMA reclaim, or a rejection/pullback candle.
    # Closed candles only; no need for every signal to break the previous
    # candle's extreme, which was a major source of missed setups.
    trigger = candle_direction and (breakout or reclaim or rejection) and m5_momentum

    adx_value = float(m5["adx"])
    adx_ok = adx_value >= 15
    volume_value = float(m5["volume_ratio"])
    volume_ok = volume_value >= 0.75

    # Weighted score, max 100. 4H opposition reduces confidence but does
    # not automatically cancel a valid 1H/15M/5M setup.
    score = 25
    score += 12 if h1_trend == direction else 6
    score += 12 if h1_momentum else 0
    score += 15 if m15_trend == direction else (7 if m15_trend == "NEUTRAL" else 0)
    score += 10 if m15_momentum else 0
    score += 18 if trigger else 0
    score += 5 if adx_ok else 0
    score += 4 if volume_ok else 0
    score += 4 if bb_ok else 0
    score += 4 if di_ok else 0
    score += 8 if h4_trend == direction else (4 if h4_trend == "NEUTRAL" else 0)
    score = min(100, int(score))

    if not h1_momentum and h1_trend != direction:
        return None, "1H direction/momentum is not supportive"

    if not m15_momentum and m15_trend == "NEUTRAL":
        return None, "15M setup lacks directional momentum"

    if not trigger:
        return None, "5M closed-candle trigger not confirmed"

    if score < MIN_SCORE:
        return None, f"Score below threshold ({score}/{MIN_SCORE})"

    entry = float(m5["close"])
    atr = float(m5["atr"])
    atr15 = float(m15["atr"])

    if not np.isfinite(atr) or atr <= 0:
        return None, "Invalid 5M ATR"

    # Use the greater of 5M ATR and a modest fraction of 15M ATR to avoid
    # stops becoming unrealistically tight during quiet 5M candles.
    risk_atr = max(atr, atr15 * 0.30 if np.isfinite(atr15) else atr)
    risk = risk_atr * ATR_MULTIPLIER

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
        "atr": risk_atr,
        "rsi": float(m5["rsi"]),
        "adx": adx_value,
        "candle_id": m5["timestamp"].isoformat(),
        "created_at": utc_now().isoformat(),
        "tp1_hit": False,
        "tp2_hit": False,
        "last_status": "ENTRY CONFIRMED"
    }

    return signal, "4H context + 1H direction + 15M setup + 5M trigger passed"


# ================= CHART =================

def create_chart(df, label, signal, tick):
    view = df.tail(80).copy().reset_index(drop=True)

    fig, ax = plt.subplots(figsize=(15, 8))
    fig.patch.set_facecolor("#07111f")
    ax.set_facecolor("#07111f")
    ax.grid(True, color="#334155", alpha=0.35)

    x = mdates.date2num(view["timestamp"].dt.to_pydatetime())
    width = (x[1] - x[0]) * 0.6 if len(x) > 1 else 0.003

    for i, row in view.iterrows():
        up = row["close"] >= row["open"]
        color = "#18c784" if up else "#ef5350"

        ax.vlines(x[i], row["low"], row["high"], color=color)

        lower = min(row["open"], row["close"])
        height = max(abs(row["close"] - row["open"]), 1e-10)

        ax.add_patch(
            plt.Rectangle(
                (x[i] - width / 2, lower),
                width,
                height,
                facecolor=color,
                edgecolor=color
            )
        )

    levels = [
        ("ENTRY", signal["entry"], "#38bdf8", "-"),
        ("STOP LOSS", signal["stop"], "#ef4444", "--"),
        ("TP1", signal["targets"][0], "#22c55e", "-"),
        ("TP2", signal["targets"][1], "#16a34a", "-"),
        ("TP3", signal["targets"][2], "#15803d", "-")
    ]

    for name, value, color, style in levels:
        ax.axhline(value, color=color, linestyle=style, linewidth=1.7)
        ax.text(
            1.01, value,
            f"{name} {format_price(value, tick)}",
            transform=ax.get_yaxis_transform(),
            color=color,
            fontsize=9,
            va="center"
        )

    direction = signal["direction"]
    ax.set_title(
        f"{label.replace('/', '')}  |  {direction} SIGNAL",
        color="white",
        fontsize=16,
        fontweight="bold"
    )

    ax.xaxis_date()
    ax.xaxis.set_major_formatter(
        mdates.DateFormatter("%m-%d %I:%M %p", tz=SL_TZ)
    )

    ax.tick_params(colors="#dbe4f0", axis="both")
    ax.set_ylabel("Market Price", color="#dbe4f0")
    ax.margins(x=0.08)

    fig.subplots_adjust(left=0.08, right=0.80, top=0.90, bottom=0.12)

    buffer = io.BytesIO()
    fig.savefig(
        buffer,
        format="png",
        dpi=150,
        facecolor=fig.get_facecolor(),
        bbox_inches="tight"
    )
    plt.close(fig)

    buffer.seek(0)
    return buffer.getvalue()


# ================= MESSAGE =================

def signal_message(label, signal, tick):
    start = datetime.now(SL_TZ)

    duration = "Flexible — follow price action and SL/TP levels"

    side = "🟢 BUY" if signal["direction"] == "BUY" else "🔴 SELL"

    return (
        f"<b>{label.replace('/', '')}</b>\n"
        f"{side} SIGNAL\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"📍 <b>ENTRY:</b> {format_price(signal['entry'], tick)}\n"
        f"🛑 <b>STOP LOSS:</b> {format_price(signal['stop'], tick)}\n"
        "🎯 <b>TAKE PROFIT</b>\n"
        f"TP1: {format_price(signal['targets'][0], tick)}\n"
        f"TP2: {format_price(signal['targets'][1], tick)}\n"
        f"TP3: {format_price(signal['targets'][2], tick)}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"📊 <b>SCORE:</b> {signal['score']}/100\n"
        f"📈 <b>RSI:</b> {signal['rsi']:.1f} | "
        f"<b>ADX:</b> {signal['adx']:.1f}\n"
        "🧭 <b>TIMEFRAMES:</b> 4H / 1H / 15M / 5M\n"
        f"⏱ <b>TRADE DURATION:</b> {duration}\n"
        f"🕘 <b>SIGNAL TIME (SLT):</b> {start.strftime('%I:%M %p')}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "⚠️ <i>Duration is not fixed. Manage the setup by price action and\n"
        "SL/TP levels. Signal only; no automatic trading.</i>"
    )


# ================= SIGNAL MONITOR =================

def monitor_active(label, state, price, frames, tick):
    active = state.setdefault("active_signals", {})
    key = label.replace("/", "_")

    signal = active.get(key)
    if not isinstance(signal, dict):
        return

    direction = signal["direction"]
    stop = float(signal["stop"])
    targets = [float(x) for x in signal["targets"]]

    if direction == "BUY":
        if price <= stop:
            status = "STOP LOSS HIT"
        elif price >= targets[2]:
            status = "TP3 HIT"
        elif price >= targets[1]:
            status = "TP2 HIT"
            signal["tp2_hit"] = True
            signal["tp1_hit"] = True
        elif price >= targets[0]:
            status = "TP1 HIT"
            signal["tp1_hit"] = True
        else:
            status = "ACTIVE"
    else:
        if price >= stop:
            status = "STOP LOSS HIT"
        elif price <= targets[2]:
            status = "TP3 HIT"
        elif price <= targets[1]:
            status = "TP2 HIT"
            signal["tp2_hit"] = True
            signal["tp1_hit"] = True
        elif price <= targets[0]:
            status = "TP1 HIT"
            signal["tp1_hit"] = True
        else:
            status = "ACTIVE"

    old_status = signal.get("last_status", "ENTRY CONFIRMED")

    if status != old_status and status != "ACTIVE":
        message = (
            "📊 <b>SIGNAL UPDATE</b>\n"
            f"{label} — {direction}\n"
            f"<b>Status:</b> {status}\n"
            f"<b>Current price:</b> {format_price(price, tick)}\n"
            f"<b>Time (SLT):</b> {sl_now()}"
        )

        if send_text(message):
            signal["last_status"] = status

    if status in ("STOP LOSS HIT", "TP3 HIT"):
        active.pop(key, None)


# ================= NO SIGNAL STATUS =================

def send_no_signal_status(state, results, signal_sent):
    if signal_sent:
        return

    if not results or all(
        str(value).startswith("DATA ERROR")
        for value in results.values()
    ):
        log.warning("All scans failed; status message suppressed")
        return

    now = utc_now()
    previous = state.get("last_no_signal_update")

    if previous:
        try:
            last = datetime.fromisoformat(previous)
            if last.tzinfo is None:
                last = last.replace(tzinfo=timezone.utc)

            if (now - last.astimezone(timezone.utc)).total_seconds() < NO_SIGNAL_INTERVAL:
                log.info("Three-hour NO SIGNAL cooldown active")
                return
        except Exception:
            pass

    lines = [
        "ℹ️ <b>SUPREME CRYPTO BOT — NO NEW SIGNAL</b>",
        "━━━━━━━━━━━━━━━━━━",
        "මෙම scan එකේ අලුත් BUY හෝ SELL signal එකක් තහවුරු වී නැහැ.",
        "",
        "<b>MARKET SCAN RESULTS</b>"
    ]

    for label, result in results.items():
        lines.append(f"• <b>{label}:</b> {result}")

    lines.extend([
        "",
        "🔄 Scan interval: 5 minutes",
        "🔔 No-signal status: up to once every 3 hours",
        f"🕘 <b>SCAN TIME (SLT):</b> {sl_now()}",
        "⚠️ <i>Signal only. No automatic trading.</i>"
    ])

    if send_text("\n".join(lines)):
        state["last_no_signal_update"] = now.isoformat()


# ================= MAIN =================

def main():
    log.info("Starting Supreme Crypto Signal Bot v%s", VERSION)

    verify_telegram()

    state = load_state()
    state.setdefault("active_signals", {})

    results = {}
    signal_sent = False

    for market in MARKETS:
        label = market["label"]

        try:
            frames, provider = fetch_frames(market)
            price = get_live_price(market, provider)
            tick = get_tick(market, provider)

            monitor_active(label, state, price, frames, tick)

            key = label.replace("/", "_")
            active = state.setdefault("active_signals", {})

            if key in active:
                results[label] = "ACTIVE SIGNAL MONITORED"
                continue

            signal, reason = analyse(frames)

            if not signal:
                results[label] = f"WAIT — {reason}"
                log.info("%s WAIT: %s", label, reason)
                continue

            last_candle = state.get(f"{key}_last_signal")
            if last_candle == signal["candle_id"]:
                results[label] = "DUPLICATE CANDLE — SKIPPED"
                continue

            drift = abs(price - signal["entry"]) / max(signal["entry"], 1e-12)
            if drift > MAX_ENTRY_DRIFT:
                results[label] = "WAIT — live price drift too large"
                continue

            # Use current price as the displayed entry.
            signal["entry"] = price
            risk = signal["atr"] * ATR_MULTIPLIER

            if signal["direction"] == "BUY":
                signal["stop"] = round_tick(
                    price - risk, tick, ROUND_FLOOR
                )
                signal["targets"] = [
                    round_tick(price + risk * r, tick, ROUND_CEILING)
                    for r in (1.5, 2.0, 3.0)
                ]
            else:
                signal["stop"] = round_tick(
                    price + risk, tick, ROUND_CEILING
                )
                signal["targets"] = [
                    round_tick(price - risk * r, tick, ROUND_FLOOR)
                    for r in (1.5, 2.0, 3.0)
                ]

            signal["entry"] = round_tick(price, tick, ROUND_HALF_UP)

            signal["rsi"] = float(frames["5m"].iloc[-1]["rsi"])
            signal["adx"] = float(frames["5m"].iloc[-1]["adx"])

            if signal["direction"] == "BUY":
                valid = (
                    signal["stop"] < signal["entry"]
                    < signal["targets"][0]
                    < signal["targets"][1]
                    < signal["targets"][2]
                )
            else:
                valid = (
                    signal["stop"] > signal["entry"]
                    > signal["targets"][0]
                    > signal["targets"][1]
                    > signal["targets"][2]
                )

            if not valid:
                results[label] = "WAIT — invalid calculated levels"
                continue

            message = signal_message(label, signal, tick)

            if not send_text(message):
                results[label] = "DATA ERROR — Telegram signal delivery failed"
                continue

            try:
                chart = create_chart(frames["5m"], label, signal, tick)
                if not send_photo(chart):
                    log.error("%s: text sent, chart image failed", label)
            except Exception:
                log.exception("%s chart generation failed", label)

            active[key] = signal
            state[f"{key}_last_signal"] = signal["candle_id"]

            results[label] = f"{signal['direction']} SIGNAL SENT"
            signal_sent = True

            log.info("%s %s signal delivered", label, signal["direction"])

        except Exception as exc:
            results[label] = f"DATA ERROR — {str(exc)[:120]}"
            log.exception("Scan failed for %s", label)

        time.sleep(1)

    send_no_signal_status(state, results, signal_sent)
    save_state(state)

    log.info("Scan finished at %s", sl_now())


if __name__ == "__main__":
    main()
