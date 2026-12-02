"""
SUPREME CRYPTO SIGNAL BOT
Version 7.4
Signal-only bot. Does NOT place trades.
"""

import os
import io
import json
import time
import logging
from decimal import Decimal, ROUND_HALF_UP, ROUND_FLOOR, ROUND_CEILING
from datetime import datetime, timezone, timedelta

import requests
import numpy as np
import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.dates as mdates


# ========================= SETTINGS =========================

BOT_VERSION = "7.4"

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
ENABLE_CRYPTO = os.getenv("ENABLE_CRYPTO", "true").lower() == "true"

MIN_SIGNAL_SCORE = int(os.getenv("MIN_SIGNAL_SCORE", "78"))
MIN_CANDLES = 220
MAX_ENTRY_DRIFT_PCT = 0.0035
ATR_MULTIPLIER = 1.5

STATE_FILE = "bot_state.json"
TZ = timezone(timedelta(hours=5, minutes=30))

TIMEFRAMES = ["4h", "1h", "15m", "5m"]
NO_SIGNAL_INTERVAL_SECONDS = 3 * 60 * 60

BINANCE_URL = "https://fapi.binance.com"
OKX_URL = "https://www.okx.com"
BYBIT_URL = "https://api.bybit.com"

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
                "parse_mode": "HTML",
                "disable_web_page_preview": True
            },
            timeout=25
        )
        response.raise_for_status()
        result = response.json()

        if not result.get("ok"):
            log.error("Telegram rejected message: %s", result)
            return False

        return True

    except Exception:
        log.exception("Telegram message failed")
        return False


def send_photo(image_bytes, caption):
    if not TOKEN or not CHAT_ID:
        log.error("Telegram credentials missing")
        return False

    try:
        short_caption = caption[:950] if caption else ""

        photo_data = {"chat_id": CHAT_ID}
        if short_caption:
            photo_data["caption"] = short_caption
            photo_data["parse_mode"] = "HTML"

        response = SESSION.post(
            f"https://api.telegram.org/bot{TOKEN}/sendPhoto",
            data=photo_data,
            files={
                "photo": ("analysis.png", image_bytes, "image/png")
            },
            timeout=40
        )
        response.raise_for_status()
        result = response.json()

        if not result.get("ok"):
            log.error("Telegram rejected photo: %s", result)
            return False

        if len(caption) > 950:
            send_text(caption[950:])

        return True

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


def price_tick(market, provider):
    if provider == "BINANCE":
        data = http_get(f"{BINANCE_URL}/fapi/v1/exchangeInfo")

        for item in data.get("symbols", []):
            if item.get("symbol") == market["binance"]:
                for filt in item.get("filters", []):
                    if filt.get("filterType") == "PRICE_FILTER":
                        return filt.get("tickSize")

    elif provider == "OKX":
        data = http_get(
            f"{OKX_URL}/api/v5/public/instruments",
            {"instType": "SWAP", "instId": market["okx"]}
        )

        if data.get("code") == "0" and data.get("data"):
            return data["data"][0].get("tickSz")

    elif provider == "BYBIT":
        data = http_get(
            f"{BYBIT_URL}/v5/market/instruments-info",
            {"category": "linear", "symbol": market["binance"]}
        )

        if data.get("retCode") == 0:
            items = data.get("result", {}).get("list", [])
            if items:
                return items[0].get("priceFilter", {}).get("tickSize")

    return None


def round_tick(value, tick, rounding=ROUND_HALF_UP):
    step = Decimal(str(tick))

    if step <= 0:
        raise ValueError("Invalid tick size")

    return float(
        (Decimal(str(value)) / step).to_integral_value(rounding=rounding)
        * step
    )


def fmt_price(value, market_type, tick=None):
    if market_type == "CRYPTO" and tick:
        step = Decimal(str(tick))
        decimals = max(0, -step.normalize().as_tuple().exponent)
        rounded = round_tick(value, tick)
        return f"{rounded:,.{decimals}f}"

    return f"{value:,.2f}"


def expected_tp1_minutes(signal):
    atr = max(float(signal.get("atr", 0)), 1e-12)
    distance = abs(
        float(signal["targets"][0]) - float(signal["entry"])
    )
    estimate = (distance / atr) * 5.0

    return int(max(15, min(2880, round(estimate))))


def closed_candles(df, tf):
    if df.empty:
        return df

    end_times = df["timestamp"] + timeframe_duration(tf)

    return df.loc[
        end_times <= pd.Timestamp(now())
    ].reset_index(drop=True)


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

                if df is None or len(df) < MIN_CANDLES:
                    count = 0 if df is None else len(df)
                    raise RuntimeError(
                        f"{tf}: insufficient closed candles ({count})"
                    )

                frames[tf] = add_indicators(df)

            log.info("Using %s data for %s", name, market["label"])
            return frames, name

        except Exception as exc:
            errors.append(f"{name}: {exc}")
            log.warning("%s failed: %s", name, exc)

    raise RuntimeError(
        "All crypto sources failed: " + " | ".join(errors)
    )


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
    ).fillna(1.0)

    return (
        out.replace([np.inf, -np.inf], np.nan)
        .dropna()
        .reset_index(drop=True)
    )


# ========================= MARKET ANALYSIS =========================

def trend(row):
    if row["close"] > row["ema200"] and row["ema20"] > row["ema50"]:
        return "BUY"

    if row["close"] < row["ema200"] and row["ema20"] < row["ema50"]:
        return "SELL"

    return "NEUTRAL"


def _pivot_points(df, kind, radius=4):
    values = df["high" if kind == "high" else "low"].to_numpy(dtype=float)
    points = []

    for i in range(radius, len(values) - radius):
        window = values[i-radius:i+radius+1]

        if kind == "high" and values[i] == np.max(window):
            points.append((i, float(values[i])))

        elif kind == "low" and values[i] == np.min(window):
            points.append((i, float(values[i])))

    cleaned = []

    for point in points:
        if cleaned and point[0] - cleaned[-1][0] <= radius:
            old = cleaned[-1]
            better = (
                point[1] > old[1]
                if kind == "high"
                else point[1] < old[1]
            )

            if better:
                cleaned[-1] = point
        else:
            cleaned.append(point)

    return cleaned


def detect_confirmed_pattern(df, direction):
    view = df.tail(90).reset_index(drop=True)
    highs = _pivot_points(view, "high")
    lows = _pivot_points(view, "low")
    last_close = float(view.iloc[-1]["close"])
    tolerance = 0.018
    candidates = []

    if direction == "BUY":

        for i in range(max(0, len(lows)-7), len(lows)):
            for j in range(i+1, len(lows)):
                a, b = lows[i], lows[j]

                if b[0]-a[0] < 8 or b[0] >= len(view)-2:
                    continue

                between = [
                    x for x in highs if a[0] < x[0] < b[0]
                ]

                if not between:
                    continue

                neck = max(between, key=lambda x: x[1])

                similar = (
                    abs(a[1]-b[1]) / max(a[1], b[1])
                    <= tolerance
                )

                no_deeper_head = not any(
                    x[1] < min(a[1], b[1]) * (1 - 0.005)
                    for x in lows
                    if a[0] < x[0] < b[0]
                )

                if similar and no_deeper_head and last_close > neck[1]:
                    candidates.append((
                        b[0],
                        {
                            "name": "Double Bottom",
                            "bias": "BUY",
                            "points": [a, neck, b],
                            "neckline": neck[1],
                            "breakout_index": len(view)-1
                        }
                    ))

        if candidates:
            return max(candidates, key=lambda item: item[0])[1]

        recent_lows = lows[-8:]

        for i in range(len(recent_lows)):
            for j in range(i+1, len(recent_lows)):
                for k in range(j+1, len(recent_lows)):
                    a, head, b = (
                        recent_lows[i],
                        recent_lows[j],
                        recent_lows[k]
                    )

                    left_highs = [
                        x for x in highs if a[0] < x[0] < head[0]
                    ]

                    right_highs = [
                        x for x in highs if head[0] < x[0] < b[0]
                    ]

                    shoulders_close = (
                        abs(a[1]-b[1]) / max(a[1], b[1])
                        <= tolerance
                    )

                    if (
                        left_highs
                        and right_highs
                        and head[1] < min(a[1], b[1])
                        and shoulders_close
                        and b[0] < len(view)-2
                    ):
                        neckline = (
                            left_highs[-1][1] + right_highs[0][1]
                        ) / 2

                        if last_close > neckline:
                            candidates.append((
                                b[0],
                                {
                                    "name": "Inverse Head & Shoulders",
                                    "bias": "BUY",
                                    "points": [
                                        a, left_highs[-1], head,
                                        right_highs[0], b
                                    ],
                                    "neckline": neckline,
                                    "breakout_index": len(view)-1
                                }
                            ))

        if candidates:
            return max(candidates, key=lambda item: item[0])[1]

    else:

        for i in range(max(0, len(highs)-7), len(highs)):
            for j in range(i+1, len(highs)):
                a, b = highs[i], highs[j]

                if b[0]-a[0] < 8 or b[0] >= len(view)-2:
                    continue

                between = [
                    x for x in lows if a[0] < x[0] < b[0]
                ]

                if not between:
                    continue

                neck = min(between, key=lambda x: x[1])

                similar = (
                    abs(a[1]-b[1]) / max(a[1], b[1])
                    <= tolerance
                )

                no_higher_head = not any(
                    x[1] > max(a[1], b[1]) * (1 + 0.005)
                    for x in highs
                    if a[0] < x[0] < b[0]
                )

                if similar and no_higher_head and last_close < neck[1]:
                    candidates.append((
                        b[0],
                        {
                            "name": "Double Top",
                            "bias": "SELL",
                            "points": [a, neck, b],
                            "neckline": neck[1],
                            "breakout_index": len(view)-1
                        }
                    ))

        if candidates:
            return max(candidates, key=lambda item: item[0])[1]

        recent_highs = highs[-8:]

        for i in range(len(recent_highs)):
            for j in range(i+1, len(recent_highs)):
                for k in range(j+1, len(recent_highs)):
                    a, head, b = (
                        recent_highs[i],
                        recent_highs[j],
                        recent_highs[k]
                    )

                    left_lows = [
                        x for x in lows if a[0] < x[0] < head[0]
                    ]

                    right_lows = [
                        x for x in lows if head[0] < x[0] < b[0]
                    ]

                    shoulders_close = (
                        abs(a[1]-b[1]) / max(a[1], b[1])
                        <= tolerance
                    )

                    if (
                        left_lows
                        and right_lows
                        and head[1] > max(a[1], b[1])
                        and shoulders_close
                        and b[0] < len(view)-2
                    ):
                        neckline = (
                            left_lows[-1][1] + right_lows[0][1]
                        ) / 2

                        if last_close < neckline:
                            candidates.append((
                                b[0],
                                {
                                    "name": "Head & Shoulders",
                                    "bias": "SELL",
                                    "points": [
                                        a, left_lows[-1], head,
                                        right_lows[0], b
                                    ],
                                    "neckline": neckline,
                                    "breakout_index": len(view)-1
                                }
                            ))

        if candidates:
            return max(candidates, key=lambda item: item[0])[1]

    return None


def analyse_market(frames, market_type):
    h4 = frames["4h"].iloc[-1]
    h1 = frames["1h"].iloc[-1]
    m15 = frames["15m"].iloc[-1]
    m5 = frames["5m"].iloc[-1]
    prev5 = frames["5m"].iloc[-2]

    h4_bias = trend(h4)
    h1_bias = trend(h1)
    m15_bias = trend(m15)

    support = float(frames["5m"]["low"].tail(60).min())
    resistance = float(frames["5m"]["high"].tail(60).max())

    common = {
        "bias": h4_bias,
        "h4_bias": h4_bias,
        "h1_bias": h1_bias,
        "m15_bias": m15_bias,
        "support": support,
        "resistance": resistance
    }

    if h4_bias == "NEUTRAL" or h4_bias != h1_bias:
        return None, {
            "status": "WAIT",
            "reason": "4H and 1H trend not aligned",
            **common
        }

    direction = h4_bias

    if m15_bias != direction:
        return None, {
            "status": "WAIT",
            "reason": "15M setup trend is not aligned with 4H and 1H",
            **common
        }

    bullish = direction == "BUY"
    pattern = detect_confirmed_pattern(frames["5m"], direction)

    # Classical 5M chart pattern is optional. The trend, momentum,
    # closed-candle trigger and score rules below remain the confirmation.

    if bullish:
        trigger = (
            m5["close"] > m5["open"]
            and m5["close"] > prev5["high"]
            and m5["rsi"] >= 50
            and m5["macd"] > m5["macd_signal"]
        )

        h1_momentum_ok = (
            h1["rsi"] >= 45
            and h1["macd"] > h1["macd_signal"]
        )

        m15_momentum_ok = (
            m15["rsi"] >= 50
            and m15["macd"] > m15["macd_signal"]
            and m15["plus_di"] > m15["minus_di"]
        )

        direction_strength = m5["plus_di"] > m5["minus_di"]

    else:
        trigger = (
            m5["close"] < m5["open"]
            and m5["close"] < prev5["low"]
            and m5["rsi"] <= 50
            and m5["macd"] < m5["macd_signal"]
        )

        h1_momentum_ok = (
            h1["rsi"] <= 55
            and h1["macd"] < h1["macd_signal"]
        )

        m15_momentum_ok = (
            m15["rsi"] <= 50
            and m15["macd"] < m15["macd_signal"]
            and m15["minus_di"] > m15["plus_di"]
        )

        direction_strength = m5["minus_di"] > m5["plus_di"]

    strength_ok = float(m5["adx"]) >= 15
    volume_ok = float(m5["volume_ratio"]) >= 0.8

    bb_ok = (
        m5["close"] > m5["bb_mid"]
        if bullish
        else m5["close"] < m5["bb_mid"]
    )

    score = (
        30
        + (10 if h1_momentum_ok else 0)
        + (15 if m15_momentum_ok else 0)
        + (20 if trigger else 0)
        + (10 if strength_ok else 0)
        + (5 if volume_ok else 0)
        + (5 if bb_ok else 0)
        + (5 if direction_strength else 0)
    )

    score = int(min(100, score))

    analysis = {
        "status": "WAIT",
        "reason": "Entry confirmation incomplete",
        **common,
        "score": score,
        "pattern": pattern,
        "h1_momentum_ok": bool(h1_momentum_ok),
        "m15_momentum_ok": bool(m15_momentum_ok)
    }

    if not h1_momentum_ok:
        analysis["reason"] = "1H momentum confirmation missing"

    elif not m15_momentum_ok:
        analysis["reason"] = "15M momentum / setup confirmation missing"

    elif not trigger:
        analysis["reason"] = "5M candle entry confirmation missing"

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
        targets = [
            entry + risk * x for x in (1.5, 2.0, 3.0)
        ]
    else:
        stop = entry + risk
        targets = [
            entry - risk * x for x in (1.5, 2.0, 3.0)
        ]

    signal = {
        "direction": direction,
        "pattern": pattern,
        "entry": entry,
        "stop": stop,
        "targets": targets,
        "score": score,
        "atr": atr_value,
        "rsi": float(m5["rsi"]),
        "adx": float(m5["adx"]),
        "candle_id": m5["timestamp"].isoformat(),
        "created_at": now().isoformat(),
        "status": "ACTIVE",
        "last_update": now().isoformat(),
        "tp1_hit": False,
        "tp2_hit": False,
        "h4_bias": h4_bias,
        "h1_bias": h1_bias,
        "m15_bias": m15_bias
    }

    analysis["status"] = "ENTRY CONFIRMED"
    analysis["reason"] = (
        "4H + 1H trend, 15M setup and 5M entry trigger confirmed"
    )

    return signal, analysis


# ========================= CHART IMAGE =========================

def create_chart(df, label, market_type, analysis, signal=None, tick=None):
    view = df.tail(90).copy().reset_index(drop=True)

    fig = plt.figure(figsize=(16, 10), facecolor="#07111f")
    grid = fig.add_gridspec(
        2, 1, height_ratios=[5.8, 1.65], hspace=0.08
    )

    ax = fig.add_subplot(grid[0])
    info = fig.add_subplot(grid[1])

    ax.set_facecolor("#07111f")
    ax.tick_params(colors="#dbe4f0")

    for spine in ax.spines.values():
        spine.set_color("#334155")

    ax.grid(True, color="#334155", alpha=0.28)

    x = mdates.date2num(
        np.array(view["timestamp"].dt.to_pydatetime())
    )

    width = (x[1]-x[0])*0.62 if len(x)>1 else 0.003

    for i, row in view.iterrows():
        up = row["close"] >= row["open"]
        color = "#18c784" if up else "#ef5350"

        ax.vlines(
            x[i], row["low"], row["high"],
            color=color, linewidth=1.1, zorder=2
        )

        lower = min(row["open"], row["close"])
        height = max(abs(row["close"]-row["open"]), 1e-10)

        ax.add_patch(
            plt.Rectangle(
                (x[i]-width/2, lower),
                width,
                height,
                facecolor=color,
                edgecolor=color,
                linewidth=.7,
                zorder=3
            )
        )

    direction = (
        signal or {}
    ).get("direction", analysis.get("bias", "WAIT"))

    pattern = (
        signal or {}
    ).get("pattern") or analysis.get("pattern") or {}

    pattern_name = pattern.get("name", "Pattern not confirmed")

    support = float(
        analysis.get("support", view["low"].tail(40).min())
    )

    resistance = float(
        analysis.get("resistance", view["high"].tail(40).max())
    )

    ax.axhline(
        support, color="#34d399",
        linestyle="--", linewidth=1.25, alpha=.9
    )

    ax.text(
        1.005, support,
        f" SUPPORT  {fmt_price(support, market_type, tick)}",
        transform=ax.get_yaxis_transform(),
        color="#34d399", va="center", fontsize=9
    )

    ax.axhline(
        resistance, color="#f59e0b",
        linestyle="--", linewidth=1.25, alpha=.9
    )

    ax.text(
        1.005, resistance,
        f" RESISTANCE  {fmt_price(resistance, market_type, tick)}",
        transform=ax.get_yaxis_transform(),
        color="#f59e0b", va="center", fontsize=9
    )

    points = pattern.get("points", [])

    if points:
        px = [
            x[int(i)] for i, _ in points
            if 0 <= int(i) < len(x)
        ]

        py = [
            float(v) for i, v in points
            if 0 <= int(i) < len(x)
        ]

        if len(px) >= 3:
            ax.plot(
                px, py,
                color="#facc15",
                linewidth=2.6,
                marker="o",
                markersize=7,
                markerfacecolor="#facc15",
                markeredgecolor="#111827",
                zorder=5
            )

            if len(px) == 3 and "Bottom" in pattern_name:
                point_labels = [
                    "BOTTOM 1", "NECKLINE", "BOTTOM 2"
                ]

            elif len(px) == 3 and "Top" in pattern_name:
                point_labels = [
                    "TOP 1", "NECKLINE", "TOP 2"
                ]

            elif len(px) == 5:
                point_labels = [
                    "LEFT SHOULDER",
                    "NECKLINE",
                    "HEAD",
                    "NECKLINE",
                    "RIGHT SHOULDER"
                ]

            else:
                point_labels = ["PATTERN"] * len(px)

            for j, (xx, yy) in enumerate(zip(px, py)):
                offset = 13 if direction == "SELL" else -20

                ax.annotate(
                    point_labels[j],
                    (xx, yy),
                    xytext=(0, offset),
                    textcoords="offset points",
                    color="#fde68a",
                    fontsize=8,
                    fontweight="bold",
                    ha="center"
                )

        neckline = pattern.get("neckline")

        if neckline is not None:
            ax.axhline(
                float(neckline),
                color="#e879f9",
                linestyle="-.",
                linewidth=1.6
            )

            ax.text(
                0.01, float(neckline),
                f"NECKLINE / BREAKOUT  {fmt_price(neckline, market_type, tick)}",
                transform=ax.get_yaxis_transform(),
                color="#e879f9",
                fontsize=9,
                va="bottom"
            )

    recent_n = min(35, len(view))
    recent = view.tail(recent_n)

    slope, intercept = np.polyfit(
        np.arange(recent_n),
        recent["close"].to_numpy(),
        1
    )

    trend_y = slope*np.arange(recent_n) + intercept
    trend_color = "#fb7185" if direction == "SELL" else "#2dd4bf"

    ax.plot(
        x[-recent_n:], trend_y,
        color=trend_color,
        linestyle=":",
        linewidth=1.8,
        alpha=.95
    )

    if signal:
        levels = [
            ("ENTRY / START", signal["entry"], "#38bdf8", "-"),
            ("STOP LOSS", signal["stop"], "#ef4444", "--"),
            ("TP1", signal["targets"][0], "#22c55e", "-"),
            ("TP2", signal["targets"][1], "#16a34a", "-"),
            ("TP3", signal["targets"][2], "#15803d", "-")
        ]

        for name, value, color, style in levels:
            ax.axhline(
                value,
                color=color,
                linestyle=style,
                linewidth=1.9,
                zorder=4
            )

            ax.text(
                1.005, value,
                f" {name}  {fmt_price(value, market_type, tick)}",
                transform=ax.get_yaxis_transform(),
                color=color,
                fontsize=9,
                fontweight="bold",
                va="center",
                clip_on=False,
                bbox=dict(
                    facecolor="#07111f",
                    edgecolor=color,
                    alpha=.96,
                    pad=3
                )
            )

        last_x = x[-1]

        ax.annotate(
            "EXPECTED PRICE PATH",
            xy=(last_x, float(signal["targets"][0])),
            xytext=(last_x, float(signal["entry"])),
            color="#cbd5e1",
            fontsize=9,
            fontweight="bold",
            arrowprops=dict(
                arrowstyle="->",
                color=trend_color,
                lw=2.2
            ),
            ha="left"
        )

    badge_color = (
        "#16a34a" if direction == "BUY"
        else "#dc2626" if direction == "SELL"
        else "#d97706"
    )

    ax.set_title(
        f"{label.replace('/', '')}   |   {direction} SIGNAL   |   {pattern_name.upper()}",
        color="#f8fafc",
        fontsize=16,
        fontweight="bold",
        pad=15,
        loc="left"
    )

    ax.text(
        0.995, 1.035, direction,
        transform=ax.transAxes,
        ha="right",
        va="bottom",
        color="white",
        fontsize=12,
        fontweight="bold",
        bbox=dict(
            boxstyle="round,pad=.45",
            facecolor=badge_color,
            edgecolor=badge_color
        )
    )

    ax.xaxis_date()
    ax.xaxis.set_major_formatter(
        mdates.DateFormatter("%m-%d %H:%M", tz=TZ)
    )

    ax.tick_params(axis="x", rotation=18)
    ax.set_ylabel("Market Price", color="#dbe4f0")
    ax.margins(x=0.08)

    info.set_facecolor("#07111f")
    info.set_axis_off()

    if signal:
        entry_txt = fmt_price(
            signal["entry"], market_type, tick
        )

        stop_txt = fmt_price(
            signal["stop"], market_type, tick
        )

        tp_txt = " / ".join(
            fmt_price(v, market_type, tick)
            for v in signal["targets"]
        )

        plan_txt = (
            f"ENTRY  {entry_txt}\n"
            f"STOP LOSS  {stop_txt}\n"
            f"TAKE PROFIT  {tp_txt}"
        )

    else:
        plan_txt = "Waiting for confirmed entry"

    if pattern.get("name"):
        pattern_txt = (
            f"{pattern_name}\n"
            f"{direction} price pattern\n"
            "Pattern detected (extra confirmation)"
        )
    else:
        pattern_txt = (
            "Classical pattern not required\n"
            "Trend + momentum + candle trigger\n"
            "Confirmation-based entry"
        )

    m15_direction = analysis.get("m15_bias", direction)

    market_txt = (
        f"4H  {direction} MAIN TREND\n"
        f"1H  {direction} CONFIRMATION\n"
        f"15M  {m15_direction} SETUP\n"
        "5M  ENTRY TRIGGER"
    )

    cards = [
        (
            0.015, 0.31, 0.30, 0.58,
            "PRICE STRUCTURE / CONFIRMATION",
            pattern_txt,
            "#facc15"
        ),
        (
            0.345, 0.31, 0.43, 0.58,
            "TRADE LEVELS",
            plan_txt,
            "#38bdf8"
        ),
        (
            0.805, 0.31, 0.18, 0.58,
            "MARKET DIRECTION",
            market_txt,
            "#34d399"
        )
    ]

    for x0, y0, w, h, heading, body, color in cards:
        info.text(
            x0, y0+h, heading,
            transform=info.transAxes,
            color=color,
            fontsize=9,
            fontweight="bold",
            va="top",
            bbox=dict(
                boxstyle="round,pad=.5",
                facecolor="#101d2d",
                edgecolor=color,
                linewidth=1.2
            )
        )

        info.text(
            x0, y0+h-0.18, body,
            transform=info.transAxes,
            color="#f1f5f9",
            fontsize=9,
            va="top",
            linespacing=1.55
        )

    fig.subplots_adjust(
        left=.07, right=.79, top=.88, bottom=.07
    )

    buffer = io.BytesIO()

    fig.savefig(
        buffer,
        format="png",
        dpi=160,
        facecolor=fig.get_facecolor(),
        bbox_inches="tight"
    )

    plt.close(fig)
    buffer.seek(0)

    return buffer.getvalue()


# ========================= SIGNAL MESSAGES =========================

def price_text(value, market_type, tick=None):
    return fmt_price(value, market_type, tick)


def entry_message(label, market_type, signal, tick=None):
    start = datetime.now(TZ)
    minutes = expected_tp1_minutes(signal)

    rounded_minutes = max(
        30,
        min(180, int(round(minutes / 30.0) * 30))
    )

    expected = start + timedelta(minutes=rounded_minutes)
    hours, remainder = divmod(rounded_minutes, 60)

    if hours == 0:
        duration_text = "පැය බාගය"

    elif remainder == 0:
        duration_text = f"පැය {hours}යි"

    else:
        duration_text = f"පැය {hours}යි විනාඩි 30යි"

    direction_text = (
        "🟢 BUY"
        if signal["direction"] == "BUY"
        else "🔴 SELL"
    )

    pattern_data = signal.get("pattern") or {}
    pattern_name = pattern_data.get(
        "name", "No classical pattern (optional)"
    )

    return (
        f"📌 <b>{label.replace('/', '')}</b>\n"
        f"{direction_text} SIGNAL\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"💰 <b>ENTRY PRICE:</b> {price_text(signal['entry'], market_type, tick)}\n"
        f"🛑 <b>STOP LOSS:</b> {price_text(signal['stop'], market_type, tick)}\n"
        f"🎯 <b>TAKE PROFIT</b>\n"
        f"🥇 TP1: {price_text(signal['targets'][0], market_type, tick)}\n"
        f"🥈 TP2: {price_text(signal['targets'][1], market_type, tick)}\n"
        f"🥉 TP3: {price_text(signal['targets'][2], market_type, tick)}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"📐 <b>PATTERN:</b> {pattern_name}\n"
        f"📊 <b>SIGNAL SCORE:</b> {int(signal.get('score', 0))}/100\n"
        f"🧭 <b>TIMEFRAMES:</b> 4H → 1H → 15M → 5M\n"
        f"⏱ <b>TRADE DURATION:</b> {duration_text}\n"
        f"🟢 <b>START TIME:</b> {start.strftime('%I:%M %p')}\n"
        f"🏁 <b>EXPECTED TARGET TIME:</b> {expected.strftime('%I:%M %p')}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "✅ <b>SIGNAL CONFIRMED</b>\n"
        "<i>Target time is an estimate, not a guarantee. Signal only; no automatic trading.</i>"
    )


# ========================= FOLLOW-UP MONITOR =========================

def monitor_signal(
    label, market_type, frames, state, current_price, tick=None
):
    active_map = state.setdefault("active_signals", {})
    key = label.replace("/", "_")
    active = active_map.get(key)

    if not isinstance(active, dict):
        return

    direction = active["direction"]
    stop = float(active["stop"])
    targets = [float(x) for x in active["targets"]]

    h4_bias = trend(frames["4h"].iloc[-1])
    h1_bias = trend(frames["1h"].iloc[-1])
    m15_bias = trend(frames["15m"].iloc[-1])

    if direction == "BUY":

        if current_price <= stop:
            status = "SL HIT"
            reason = "මිල Stop Loss මට්ටමට ළඟා වුණා"

        elif current_price >= targets[2]:
            status = "TP3 HIT"
            reason = "මිල තුන්වන ලාභ ඉලක්කයට ළඟා වුණා"

        elif current_price >= targets[1]:
            active["tp2_hit"] = True
            active["tp1_hit"] = True
            status = "TP2 HIT"
            reason = "මිල දෙවන ලාභ ඉලක්කයට ළඟා වුණා"

        elif current_price >= targets[0]:
            active["tp1_hit"] = True
            status = "TP1 HIT"
            reason = "මිල පළමු ලාභ ඉලක්කයට ළඟා වුණා"

        elif active.get("tp2_hit"):
            status = "TP2 HIT"
            reason = "දෙවන ලාභ ඉලක්කය කලින් සම්පූර්ණ වුණා"

        elif active.get("tp1_hit"):
            status = "TP1 HIT"
            reason = "පළමු ලාභ ඉලක්කය කලින් සම්පූර්ණ වුණා"

        elif (
            h4_bias != "BUY"
            or h1_bias != "BUY"
            or m15_bias != "BUY"
        ):
            status = "INVALIDATED"
            reason = "4H, 1H හෝ 15M ප්‍රවණතාව වෙනස් වුණා"

        else:
            status = "STILL VALID"
            reason = "දැනට සංඥාවේ ප්‍රධාන කොන්දේසි තවමත් පවතී"

    else:

        if current_price >= stop:
            status = "SL HIT"
            reason = "මිල Stop Loss මට්ටමට ළඟා වුණා"

        elif current_price <= targets[2]:
            status = "TP3 HIT"
            reason = "මිල තුන්වන ලාභ ඉලක්කයට ළඟා වුණා"

        elif current_price <= targets[1]:
            active["tp2_hit"] = True
            active["tp1_hit"] = True
            status = "TP2 HIT"
            reason = "මිල දෙවන ලාභ ඉලක්කයට ළඟා වුණා"

        elif current_price <= targets[0]:
            active["tp1_hit"] = True
            status = "TP1 HIT"
            reason = "මිල පළමු ලාභ ඉලක්කයට ළඟා වුණා"

        elif active.get("tp2_hit"):
            status = "TP2 HIT"
            reason = "දෙවන ලාභ ඉලක්කය කලින් සම්පූර්ණ වුණා"

        elif active.get("tp1_hit"):
            status = "TP1 HIT"
            reason = "පළමු ලාභ ඉලක්කය කලින් සම්පූර්ණ වුණා"

        elif (
            h4_bias != "SELL"
            or h1_bias != "SELL"
            or m15_bias != "SELL"
        ):
            status = "INVALIDATED"
            reason = "4H, 1H හෝ 15M ප්‍රවණතාව වෙනස් වුණා"

        else:
            status = "STILL VALID"
            reason = "දැනට සංඥාවේ ප්‍රධාන කොන්දේසි තවමත් පවතී"

    old = active.get("last_status", "ENTRY CONFIRMED")

    if status != old and status != "STILL VALID":
        msg = (
            f"📊 SIGNAL UPDATE\n"
            f"{label} — {direction}\n"
            f"Status: {status}\n"
            f"Current Price: {price_text(current_price, market_type, tick)}\n"
            f"Reason: {reason}\n"
            f"Time: {sl_time()} SLT"
        )

        if send_text(msg):
            active["last_status"] = status

    elif status == "STILL VALID":
        active["last_status"] = status

    active["last_update"] = now().isoformat()

    if status in ("SL HIT", "TP3 HIT", "INVALIDATED"):
        active_map.pop(key, None)


# ========================= MARKET PROCESSING =========================

def process_market(
    label,
    market_type,
    frames,
    source,
    state,
    current_price,
    provider=None,
    market=None,
    tick=None
):
    key = label.replace("/", "_")

    monitor_signal(
        label, market_type, frames, state, current_price, tick
    )

    signal, analysis = analyse_market(frames, market_type)

    active_map = state.setdefault("active_signals", {})

    if key in active_map:
        log.info(
            "%s: active signal is still being monitored",
            label
        )
        return "ACTIVE SIGNAL MONITORED"

    if not signal:
        reason = analysis.get(
            "reason", "No qualifying setup"
        )

        log.info("%s WAIT: %s", label, reason)
        return f"WAIT — {reason}"

    if state.get(f"{key}_last_signal") == signal.get("candle_id"):
        log.info(
            "%s: this 5M candle has already generated a signal; skipping duplicate",
            label
        )
        return "DUPLICATE SIGNAL SKIPPED"

    drift = abs(current_price - signal["entry"]) / max(
        signal["entry"], 1e-12
    )

    if drift > MAX_ENTRY_DRIFT_PCT:
        log.info(
            "%s: live price drift too large; no signal",
            label
        )
        return "WAIT — live price moved too far from the entry candle"

    signal["entry"] = float(current_price)
    risk = float(signal["atr"]) * ATR_MULTIPLIER

    if signal["direction"] == "BUY":
        signal["stop"] = current_price - risk

        signal["targets"] = [
            current_price + risk * x
            for x in (1.5, 2.0, 3.0)
        ]

        if tick:
            signal["stop"] = round_tick(
                signal["stop"], tick, ROUND_FLOOR
            )

            signal["targets"] = [
                round_tick(x, tick, ROUND_CEILING)
                for x in signal["targets"]
            ]

    else:
        signal["stop"] = current_price + risk

        signal["targets"] = [
            current_price - risk * x
            for x in (1.5, 2.0, 3.0)
        ]

        if tick:
            signal["stop"] = round_tick(
                signal["stop"], tick, ROUND_CEILING
            )

            signal["targets"] = [
                round_tick(x, tick, ROUND_FLOOR)
                for x in signal["targets"]
            ]

    if tick:
        signal["entry"] = round_tick(
            signal["entry"], tick, ROUND_HALF_UP
        )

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
        log.warning(
            "%s skipped: rounded levels are invalid",
            label
        )
        return "WAIT — calculated price levels failed validation"

    signal["rsi"] = float(
        frames["5m"].iloc[-1]["rsi"]
    )

    signal["adx"] = float(
        frames["5m"].iloc[-1]["adx"]
    )

    signal["last_status"] = "ENTRY CONFIRMED"

    chart = create_chart(
        frames["5m"],
        label,
        market_type,
        analysis,
        signal,
        tick
    )

    caption = entry_message(
        label,
        market_type,
        signal,
        tick
    )

    message_sent = send_text(caption)
    image_sent = send_photo(chart, "") if message_sent else False
    delivered = message_sent

    if message_sent and not image_sent:
        log.error(
            "%s: signal text sent but chart image delivery failed",
            label
        )

    if delivered:
        signal["market_key"] = key
        signal["last_status"] = "ENTRY CONFIRMED"

        active_map[key] = signal
        state[f"{key}_last_signal"] = signal.get("candle_id")

        log.info("%s entry signal sent", label)

        return (
            "BUY SIGNAL SENT"
            if signal["direction"] == "BUY"
            else "SELL SIGNAL SENT"
        )

    else:
        log.error(
            "%s: Telegram could not deliver either chart or text signal",
            label
        )

        return "SIGNAL DELIVERY FAILED"


# ========================= PERIODIC NO-SIGNAL STATUS =========================

def send_no_signal_status_if_due(state, scan_results, signal_detected):
    if signal_detected:
        log.info(
            "A signal setup was detected; suppressing NO SIGNAL status"
        )
        return

    successful_scans = [
        (label, result)
        for label, result in scan_results.items()
        if not str(result).startswith("DATA ERROR")
    ]

    if not successful_scans:
        log.warning(
            "All market scans failed; NO SIGNAL status suppressed"
        )
        return

    current = now()
    previous_value = state.get("last_no_signal_update")

    if previous_value:
        try:
            previous = datetime.fromisoformat(
                str(previous_value)
            )

            if previous.tzinfo is None:
                previous = previous.replace(
                    tzinfo=timezone.utc
                )

            elapsed = (
                current - previous.astimezone(timezone.utc)
            ).total_seconds()

            if elapsed < NO_SIGNAL_INTERVAL_SECONDS:
                remaining = int(
                    NO_SIGNAL_INTERVAL_SECONDS - elapsed
                )

                log.info(
                    "NO SIGNAL status cooldown: %s minutes remaining",
                    max(1, (remaining + 59) // 60)
                )

                return

        except (TypeError, ValueError):
            log.warning(
                "Invalid last_no_signal_update value; resetting status timer"
            )

    lines = [
        "ℹ️ <b>SUPREME CRYPTO BOT — NO NEW SIGNAL</b>",
        "━━━━━━━━━━━━━━━━━━",
        "මෙම scan එකේ අලුත් BUY හෝ SELL signal එකක් තහවුරු වී නැහැ.",
        "",
        "<b>MARKET SCAN RESULTS</b>"
    ]

    for label, result in scan_results.items():
        lines.append(f"• <b>{label}:</b> {result}")

    lines.extend([
        "",
        "🔄 Analysis continues every 5 minutes.",
        "🔔 This status message is sent at most once every 3 hours.",
        f"🕘 <b>SCAN TIME (SLT):</b> {sl_time()}",
        "⚠️ <i>Signal only. No automatic trading. No guaranteed profit.</i>"
    ])

    if send_text("\n".join(lines)):
        state["last_no_signal_update"] = current.isoformat()
        log.info("Three-hour NO SIGNAL status sent")

    else:
        log.error(
            "NO SIGNAL status could not be delivered; timer not advanced"
        )


# ========================= LIVE PRICES =========================

def get_crypto_price(market, provider):
    if provider == "BINANCE":
        data = http_get(
            f"{BINANCE_URL}/fapi/v1/ticker/price",
            {"symbol": market["binance"]}
        )

        return float(data["price"])

    if provider == "OKX":
        data = http_get(
            f"{OKX_URL}/api/v5/market/ticker",
            {"instId": market["okx"]}
        )

        return float(data["data"][0]["last"])

    data = http_get(
        f"{BYBIT_URL}/v5/market/tickers",
        {
            "category": "linear",
            "symbol": market["binance"]
        }
    )

    return float(
        data["result"]["list"][0]["lastPrice"]
    )


# ========================= MAIN =========================

def main():
    log.info(
        "Starting SUPREME CRYPTO BOT v%s",
        BOT_VERSION
    )

    if not TOKEN or not CHAT_ID:
        raise RuntimeError(
            "Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID"
        )

    state = load_state()
    state.setdefault("active_signals", {})

    scan_results = {}
    signals_sent = 0
    signal_detected = False

    if ENABLE_CRYPTO:

        for market in MARKETS:
            label = market["label"]

            try:
                frames, source = get_crypto_frames(market)
                live_price = get_crypto_price(market, source)
                tick = price_tick(market, source)

                if not tick:
                    raise RuntimeError(
                        f"Cannot verify tick size for {label}"
                    )

                result = process_market(
                    label,
                    "CRYPTO",
                    frames,
                    source,
                    state,
                    live_price,
                    source,
                    market,
                    tick
                )

                result = result or "NO QUALIFYING SIGNAL"
                scan_results[label] = result

                if result in (
                    "BUY SIGNAL SENT",
                    "SELL SIGNAL SENT"
                ):
                    signals_sent += 1
                    signal_detected = True

                elif result == "SIGNAL DELIVERY FAILED":
                    signal_detected = True

            except Exception as exc:
                scan_results[label] = (
                    f"DATA ERROR — {str(exc)[:140]}"
                )

                log.exception(
                    "Crypto scan failed: %s",
                    label
                )

            time.sleep(1)

    else:
        log.warning("Crypto scanning is disabled")

    send_no_signal_status_if_due(
        state,
        scan_results,
        signal_detected
    )

    save_state(state)

    log.info(
        "Crypto scan completed at %s | signals sent: %s",
        sl_time(),
        signals_sent
    )


if __name__ == "__main__":
    main()
