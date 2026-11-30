"""
SUPREME CRYPTO + GOLD SIGNAL BOT
Version 7.1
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

BOT_VERSION = "7.1"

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
        # Telegram photo captions have a 1024-character limit.
        short_caption = caption[:950]

        response = SESSION.post(
            f"https://api.telegram.org/bot{TOKEN}/sendPhoto",
            data={
                "chat_id": CHAT_ID,
                "caption": short_caption,
                "parse_mode": "HTML"
            },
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

        # Send the remaining signal details separately if needed.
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


def sinhala_reason(direction, score):
    if direction == "BUY":
        return (
            "4H සහ 1H ප්‍රධාන ප්‍රවණතාව ඉහළට ගැළපේ. "
            "15M සැකසුම සහ 5M ඇතුළුවීමේ තහවුරු කිරීම, "
            "EMA/RSI/MACD/ADX සහ වෙළුම් දත්ත එකට සලකා බැලූ විට "
            f"BUY පැත්තට සහාය ලැබේ. ලකුණු {score}/100."
        )

    return (
        "4H සහ 1H ප්‍රධාන ප්‍රවණතාව පහළට ගැළපේ. "
        "15M සැකසුම සහ 5M ඇතුළුවීමේ තහවුරු කිරීම, "
        "EMA/RSI/MACD/ADX සහ වෙළුම් දත්ත එකට සලකා බැලූ විට "
        f"SELL පැත්තට සහාය ලැබේ. ලකුණු {score}/100."
    )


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

        if df is None or len(df) < MIN_CANDLES:
            count = 0 if df is None else len(df)
            raise RuntimeError(
                f"Gold {tf}: insufficient candles ({count})"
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


def analyse_market(frames, market_type):
    h4 = frames["4h"].iloc[-1]
    h1 = frames["1h"].iloc[-1]
    m15 = frames["15m"].iloc[-1]
    m5 = frames["5m"].iloc[-1]
    prev5 = frames["5m"].iloc[-2]

    h4_bias = trend(h4)
    h1_bias = trend(h1)
    m15_bias = trend(m15)

    support = float(frames["15m"]["low"].tail(30).min())
    resistance = float(frames["15m"]["high"].tail(30).max())

    if h4_bias == "NEUTRAL" or h4_bias != h1_bias:
        return None, {
            "status": "WAIT",
            "reason": "4H and 1H trend not aligned",
            "bias": h4_bias,
            "support": support,
            "resistance": resistance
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

    score = 25
    score += setup / 4 * 25
    score += min(15, max(0, (float(m5["adx"]) - 10) / 2))
    score += 15 if bb_ok else 0
    score += 10 if volume_ok else 0
    score += 10 if m15_ok else 0
    score = int(round(min(100, score)))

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
        targets = [
            entry + risk * 1.5,
            entry + risk * 2.0,
            entry + risk * 3.0
        ]
    else:
        stop = entry + risk
        targets = [
            entry - risk * 1.5,
            entry - risk * 2.0,
            entry - risk * 3.0
        ]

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

def create_chart(df, label, market_type, analysis, signal=None, tick=None):
    view = df.tail(90).copy().reset_index(drop=True)

    fig, (ax, rax) = plt.subplots(
        2, 1,
        figsize=(15, 9),
        sharex=True,
        gridspec_kw={"height_ratios": [4, 1]},
        facecolor="#0b1220"
    )

    for axis in (ax, rax):
        axis.set_facecolor("#0b1220")
        axis.tick_params(colors="#dbe4f0")

        for spine in axis.spines.values():
            spine.set_color("#334155")

        axis.grid(True, color="#334155", alpha=0.35)

    x = mdates.date2num(view["timestamp"].dt.to_pydatetime())
    width = (x[1] - x[0]) * 0.62 if len(x) > 1 else 0.003

    for i, row in view.iterrows():
        up = row["close"] >= row["open"]
        color = "#22c55e" if up else "#ef4444"

        ax.vlines(
            x[i], row["low"], row["high"],
            color=color, linewidth=1.0
        )

        lower = min(row["open"], row["close"])
        height = max(abs(row["close"] - row["open"]), 1e-10)

        ax.add_patch(
            plt.Rectangle(
                (x[i] - width / 2, lower),
                width,
                height,
                facecolor=color,
                edgecolor=color,
                linewidth=.7
            )
        )

    ax.plot(x, view["ema20"], color="#38bdf8", linewidth=1.1, label="EMA 20")
    ax.plot(x, view["ema50"], color="#f59e0b", linewidth=1.1, label="EMA 50")
    ax.plot(x, view["ema200"], color="#a78bfa", linewidth=1.2, label="EMA 200")

    support = float(
        analysis.get("support", view["low"].tail(30).min())
    )

    resistance = float(
        analysis.get("resistance", view["high"].tail(30).max())
    )

    ax.axhline(
        support, color="#22c55e", linestyle=":",
        linewidth=1.2, label="SUPPORT"
    )

    ax.axhline(
        resistance, color="#fb7185", linestyle=":",
        linewidth=1.2, label="RESISTANCE"
    )

    n = min(45, len(view))
    recent = view.tail(n)
    xx = np.arange(n)

    coeff = np.polyfit(xx, recent["close"].to_numpy(), 1)
    mid = np.polyval(coeff, xx)

    residual = recent["close"].to_numpy() - mid
    band = float(np.nanstd(residual) * 1.5)

    ax.plot(
        x[-n:], mid + band,
        color="#64748b", linestyle="--",
        linewidth=.8, alpha=.8
    )

    ax.plot(
        x[-n:], mid - band,
        color="#64748b", linestyle="--",
        linewidth=.8, alpha=.8,
        label="TREND CHANNEL"
    )

    if signal:
        levels = [
            ("ENTRY", signal["entry"], "#38bdf8"),
            ("STOP LOSS", signal["stop"], "#ef4444"),
            ("TP1", signal["targets"][0], "#22c55e"),
            ("TP2", signal["targets"][1], "#16a34a"),
            ("TP3", signal["targets"][2], "#15803d")
        ]

        for name, value, color in levels:
            ax.axhline(
                value, color=color,
                linestyle="-.", linewidth=1.15
            )

            ax.text(
                1.005, value,
                f" {name}  {fmt_price(value, market_type, tick)}",
                transform=ax.get_yaxis_transform(),
                color=color,
                fontsize=8,
                va="center",
                clip_on=False,
                bbox=dict(
                    facecolor="#0b1220",
                    edgecolor=color,
                    alpha=.9,
                    pad=2
                )
            )

    direction = (
        (signal or {}).get(
            "direction",
            analysis.get("bias", "WAIT")
        )
    )

    arrow_color = (
        "#22c55e" if direction == "BUY"
        else "#ef4444" if direction == "SELL"
        else "#f59e0b"
    )

    ax.annotate(
        direction,
        xy=(0.04, 0.90),
        xycoords="axes fraction",
        color=arrow_color,
        fontsize=14,
        fontweight="bold",
        bbox=dict(
            boxstyle="round,pad=.35",
            fc="#111827",
            ec=arrow_color
        )
    )

    rax.plot(x, view["rsi"], color="#c084fc", linewidth=1.1, label="RSI 14")
    rax.axhline(70, color="#ef4444", linestyle=":", linewidth=.8)
    rax.axhline(50, color="#94a3b8", linestyle=":", linewidth=.8)
    rax.axhline(30, color="#22c55e", linestyle=":", linewidth=.8)

    rax.set_ylim(0, 100)
    rax.set_ylabel("RSI", color="#dbe4f0")

    title = (
        f"{label} | {direction} | "
        f"SCORE {analysis.get('score', 0)}/100"
    )

    ax.set_title(
        title,
        color="#f8fafc",
        fontsize=14,
        fontweight="bold",
        pad=12
    )

    ax.xaxis_date()
    ax.xaxis.set_major_formatter(
        mdates.DateFormatter("%m-%d %H:%M", tz=timezone.utc)
    )

    ax.tick_params(axis="x", rotation=20)

    ax.legend(
        loc="upper left",
        fontsize=7,
        ncol=3,
        facecolor="#111827",
        labelcolor="#e2e8f0"
    )

    fig.subplots_adjust(
        left=.07, right=.79,
        top=.91, bottom=.12,
        hspace=.08
    )

    fig.text(
        .80, .02,
        "UTC chart time | Technical analysis only",
        color="#94a3b8",
        fontsize=8
    )

    buffer = io.BytesIO()

    fig.savefig(
        buffer,
        format="png",
        dpi=150,
        facecolor=fig.get_facecolor()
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
    expected = start + timedelta(minutes=minutes)

    direction_emoji = (
        "🟢 BUY" if signal["direction"] == "BUY"
        else "🔴 SELL"
    )

    explanation = sinhala_reason(
        signal["direction"], signal["score"]
    )

    return (
        f"🚨 SUPREME {market_type} SIGNAL 🚨\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"📌 MARKET: {label}\n"
        f"🧭 DIRECTION: {direction_emoji}\n"
        f"⭐ STRENGTH SCORE: {signal['score']}/100\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"💰 ENTRY: {price_text(signal['entry'], market_type, tick)}\n"
        f"🛑 STOP LOSS: {price_text(signal['stop'], market_type, tick)}\n"
        f"🎯 TAKE PROFIT 1: {price_text(signal['targets'][0], market_type, tick)}\n"
        f"🎯 TAKE PROFIT 2: {price_text(signal['targets'][1], market_type, tick)}\n"
        f"🎯 TAKE PROFIT 3: {price_text(signal['targets'][2], market_type, tick)}\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"🕒 START TIME (Sri Lanka): {start.strftime('%Y-%m-%d %I:%M %p')}\n"
        f"⏳ TP1 ESTIMATE: about {minutes} minutes\n"
        f"🕘 ESTIMATED TIME: around {expected.strftime('%Y-%m-%d %I:%M %p')} SLT\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"📊 CONFIRMATION: 4H + 1H + 15M + 5M\n"
        f"📈 RSI: {signal['rsi']:.1f} | ADX: {signal['adx']:.1f}\n"
        f"📝 විශ්ලේෂණය: {explanation}\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        "⚠️ කාලය සහ ලාභය සහතික නොවේ. Score එක win probability එකක් නොවේ.\n"
        "Signal only — no automatic trading."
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

        elif h4_bias != "BUY" or h1_bias != "BUY":
            status = "INVALIDATED"
            reason = "4H හෝ 1H ප්‍රවණතාව වෙනස් වුණා"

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

        elif h4_bias != "SELL" or h1_bias != "SELL":
            status = "INVALIDATED"
            reason = "4H හෝ 1H ප්‍රවණතාව වෙනස් වුණා"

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
        return

    if not signal:
        log.info(
            "%s WAIT: %s",
            label,
            analysis.get("reason")
        )
        return

    if state.get(f"{key}_last_signal") == signal.get("candle_id"):
        log.info(
            "%s: this 5M candle has already generated a signal; skipping duplicate",
            label
        )
        return

    drift = abs(current_price - signal["entry"]) / max(
        signal["entry"], 1e-12
    )

    if drift > MAX_ENTRY_DRIFT_PCT:
        log.info(
            "%s: live price drift too large; no signal",
            label
        )
        return

    signal["entry"] = float(current_price)
    risk = float(signal["atr"]) * ATR_MULTIPLIER

    if signal["direction"] == "BUY":
        signal["stop"] = current_price - risk
        signal["targets"] = [
            current_price + risk * x for x in (1.5, 2.0, 3.0)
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
            current_price - risk * x for x in (1.5, 2.0, 3.0)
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
        return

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

    delivered = send_photo(chart, caption)

    if not delivered:
        log.warning(
            "%s: chart photo delivery failed; trying text-only signal",
            label
        )

        delivered = send_text(
            caption +
            "\n\n📷 Chart image could not be attached; signal details are above."
        )

    if delivered:
        signal["market_key"] = key
        signal["last_status"] = "ENTRY CONFIRMED"

        active_map[key] = signal
        state[f"{key}_last_signal"] = signal.get("candle_id")

        log.info("%s entry signal sent", label)

    else:
        log.error(
            "%s: Telegram could not deliver either chart or text signal",
            label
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

    return float(data["result"]["list"][0]["lastPrice"])


def get_gold_live_price(frames):
    return float(frames["5m"].iloc[-1]["close"])


# ========================= MAIN =========================

def main():
    log.info("Starting SUPREME BOT v%s", BOT_VERSION)

    if not TOKEN or not CHAT_ID:
        raise RuntimeError(
            "Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID"
        )

    state = load_state()
    state.setdefault("active_signals", {})

    if ENABLE_CRYPTO:
        for market in MARKETS:
            try:
                frames, source = get_crypto_frames(market)

                provider = source
                live_price = get_crypto_price(market, provider)
                tick = price_tick(market, provider)

                if not tick:
                    raise RuntimeError(
                        f"Cannot verify tick size for {market['label']}"
                    )

                process_market(
                    market["label"],
                    "CRYPTO",
                    frames,
                    source,
                    state,
                    live_price,
                    provider,
                    market,
                    tick
                )

            except Exception:
                log.exception(
                    "Crypto scan failed: %s",
                    market["label"]
                )

            time.sleep(1)

    if ENABLE_GOLD:
        try:
            frames, source = get_gold_frames()
            gold_price = get_gold_live_price(frames)

            process_market(
                "XAU/USD GOLD",
                "GOLD",
                frames,
                source,
                state,
                gold_price,
                tick="0.01"
            )

        except Exception:
            log.exception("Gold scan failed")

    save_state(state)

    log.info(
        "Scan completed at %s SLT",
        sl_time()
    )


if __name__ == "__main__":
    main()
