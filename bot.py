#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Bot v2.4 – prioridad cruces EMA + enlaces a BINANCE:XXXUSDT.P sin preview
Requisitos: python-binance, pandas, python-dotenv, requests
"""

import time
import math
import pandas as pd
import requests
from os import getenv
from dotenv import load_dotenv
from binance.client import Client

load_dotenv()

API_KEY    = getenv("API_KEY")
API_SECRET = getenv("API_SECRET")
TOKEN      = getenv("TOKEN")
CHAT_ID    = getenv("CHAT_ID")

if not all([API_KEY, API_SECRET, TOKEN, CHAT_ID]):
    raise SystemExit("❌ Faltan variables en .env")

client = Client(API_KEY, API_SECRET)

SLEEP_SECONDS   = 150
MAX_VELAS_CRUCE = 20
CLEAR_OPS_EVERY = 6 * 60 * 60
LAST_CLEAR      = time.time()

# Parámetros
RSI_LEN  = 14
ADX_LEN  = 14
MACD_FAST   = 12
MACD_SLOW   = 26
MACD_SIGNAL = 9
EMA_200 = 200
CONFIRM_CANDLES = 3
MIN_ADX = 20
MIN_VOL_FACTOR = 1.5

pares = [
    p["symbol"] for p in client.futures_exchange_info()["symbols"]
    if p.get("quoteAsset") == "USDT" and p.get("status") == "TRADING"
]

operaciones_activas = set()
acumulacion_pairs   = {}

# ---------------- UTILIDADES ----------------

def enviar(texto):
    """Enviar mensaje a Telegram sin preview"""
    try:
        url = f"https://api.telegram.org/bot{TOKEN}/sendMessage"
        requests.post(
            url,
            data={
                "chat_id": CHAT_ID,
                "text": texto,
                "parse_mode": "Markdown",
                "disable_web_page_preview": True
            },
            timeout=5
        )
    except:
        pass

def fmt(n):
    n = float(n)
    if n >= 1_000_000_000: return f"{n/1_000_000_000:.1f}B"
    if n >= 1_000_000:     return f"{n/1_000_000:.1f}M"
    if n >= 1_000:         return f"{n/1_000:.1f}K"
    return f"{n:.0f}"

def rsi(series):
    delta = series.diff()
    up = delta.clip(lower=0)
    down = (-delta).clip(lower=0)
    rs = up.rolling(RSI_LEN).mean() / down.rolling(RSI_LEN).mean()
    return (100 - (100 / (1 + rs))).iloc[-1]

def rsi_estado(v):
    if v <= 30: return f"{v:.2f} ⚠️"
    if v < 40:  return f"{v:.2f} 🟡"
    if v <= 60: return f"{v:.2f} ✅"
    if v <= 70: return f"{v:.2f} 🟡"
    return f"{v:.2f} ⚠️"

def get_oi(symbol):
    try:
        r = requests.get(
            "https://fapi.binance.com/futures/data/openInterestHist",
            params={"symbol": symbol, "period": "5m", "limit": 1},
            timeout=5
        ).json()
        return float(r[0]["sumOpenInterest"]) if r else 0.0
    except:
        return 0.0

def compute_adx(df):
    h, l, c = df["h"], df["l"], df["c"]
    plus_dm = (h.diff()).where(lambda x: x > 0, 0)
    minus_dm = (l.diff().abs()).where(lambda x: x > 0, 0)

    tr = pd.concat([
        h - l,
        (h - c.shift()).abs(),
        (l - c.shift()).abs()
    ], axis=1).max(axis=1)

    atr = tr.rolling(ADX_LEN).mean()
    plus_di  = 100 * plus_dm.rolling(ADX_LEN).mean() / atr
    minus_di = 100 * minus_dm.rolling(ADX_LEN).mean() / atr

    dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di)
    adx = dx.rolling(ADX_LEN).mean()

    return adx.iloc[-1], plus_di.iloc[-1], minus_di.iloc[-1]

def compute_macd(series):
    ema_f = series.ewm(span=MACD_FAST, adjust=False).mean()
    ema_s = series.ewm(span=MACD_SLOW, adjust=False).mean()
    macd = ema_f - ema_s
    signal = macd.ewm(span=MACD_SIGNAL, adjust=False).mean()
    return macd, signal, macd - signal

def find_last_ema_cross(df):
    ema9  = df["c"].ewm(span=9,  adjust=False).mean()
    ema59 = df["c"].ewm(span=59, adjust=False).mean()
    golden = dead = None

    for i in range(1, len(df)):
        if ema9.iloc[i-1] < ema59.iloc[i-1] and ema9.iloc[i] > ema59.iloc[i]:
            golden = i
        if ema9.iloc[i-1] > ema59.iloc[i-1] and ema9.iloc[i] < ema59.iloc[i]:
            dead = i

    if golden and dead:
        return (golden, "golden") if golden > dead else (dead, "dead")
    if golden:
        return golden, "golden"
    if dead:
        return dead, "dead"
    return None, None

def candles_after_cross_show_strength(df, cross_idx, direction="long"):
    if cross_idx is None or (len(df) - cross_idx - 1) < CONFIRM_CANDLES:
        return False

    ema9  = df["c"].ewm(span=9,  adjust=False).mean()
    ema59 = df["c"].ewm(span=59, adjust=False).mean()

    for i in range(cross_idx + 1, cross_idx + 1 + CONFIRM_CANDLES):
        close = df["c"].iloc[i]
        if direction == "long":
            if close <= ema9.iloc[i] * 0.999 or close <= ema59.iloc[i]:
                return False
        else:
            if close >= ema9.iloc[i] * 1.001 or close >= ema59.iloc[i]:
                return False

    return True

# ---------------- ANALIZAR ----------------

def analizar(par):
    global operaciones_activas, LAST_CLEAR

    if par in operaciones_activas:
        return

    try:
        klines = client.futures_klines(symbol=par, interval="15m", limit=300)
    except:
        return

    df15 = pd.DataFrame(klines)[[1,2,3,4,5]].astype(float)
    df15.columns = ["o","h","l","c","v"]

    precio = df15["c"].iloc[-1]
    ema9  = df15["c"].ewm(span=9,  adjust=False).mean()
    ema59 = df15["c"].ewm(span=59, adjust=False).mean()
    ema200 = df15["c"].ewm(span=EMA_200, adjust=False).mean().iloc[-1]

    ema9_prev  = ema9.iloc[-2]
    ema59_prev = ema59.iloc[-2]
    ema9_now   = ema9.iloc[-1]
    ema59_now  = ema59.iloc[-1]

    # Tendencia 1h
    try:
        k1h = client.futures_klines(symbol=par, interval="1h", limit=200)
        df1h = pd.DataFrame(k1h)[[1,2,3,4,5]].astype(float)
        df1h.columns = ["o","h","l","c","v"]
        ema200_1h = df1h["c"].ewm(span=EMA_200, adjust=False).mean().iloc[-1]
        tend1h = "Alcista" if df1h["c"].iloc[-1] > ema200_1h else "Bajista"
    except:
        tend1h = "Alcista" if precio > ema200 else "Bajista"

    # Indicadores
    r = rsi(df15["c"])
    adx, plus_di, minus_di = compute_adx(df15)
    macd, signal, hist = compute_macd(df15["c"])
    hist_now = hist.iloc[-1]

    vol_media_20 = df15["v"].rolling(20).mean().iloc[-1]
    vol_ok = vol_media_20 > 0 and df15["v"].iloc[-1] >= MIN_VOL_FACTOR * vol_media_20

    # --- Cruce EMA ---
    cross_idx, cross_type = find_last_ema_cross(df15)

    if cross_idx and (len(df15) - cross_idx) > MAX_VELAS_CRUCE:
        cross_idx, cross_type = None, None

    long_basic = (
        ema9_prev < ema59_prev and
        ema9_now > ema59_now and
        precio > ema200 and
        tend1h == "Alcista"
    )

    short_basic = (
        ema9_prev > ema59_prev and
        ema9_now < ema59_now and
        precio < ema200 and
        tend1h == "Bajista"
    )

    can_long = False
    can_short = False

    if long_basic and cross_type == "golden":
        if candles_after_cross_show_strength(df15, cross_idx, "long"):
            if adx >= MIN_ADX and plus_di > minus_di and hist_now > 0 and vol_ok:
                can_long = True

    if short_basic and cross_type == "dead":
        if candles_after_cross_show_strength(df15, cross_idx, "short"):
            if adx >= MIN_ADX and minus_di > plus_di and hist_now < 0 and vol_ok:
                can_short = True

    # Señal LONG
    if can_long:
        sl = df15["l"].iloc[-15:].min() * 0.995
        tp = precio + (precio - sl) * 3
        operaciones_activas.add(par)

        tv_link = f"https://www.tradingview.com/chart/?symbol=BINANCE:{par}.P"

        enviar(
            "────────────────────\n"
            f"🟩 *SEÑAL LONG — {par}*\n\n"
            f"💰 Entrada: `{precio:.4f}`\n"
            f"🛑 SL: `{sl:.4f}`\n"
            f"🎯 TP: `{tp:.4f}` (1:3)\n\n"
            f"📈 RSI: {rsi_estado(r)}\n"
            f"📊 Volumen: {fmt(df15['v'].iloc[-1])}\n"
            f"📈 ADX: {adx:.1f} (+DI {plus_di:.1f}  -DI {minus_di:.1f})\n"
            f"📉 MACD hist: {hist_now:.6f}\n"
            f"Tendencia 15 m: {'Alcista' if precio > ema200 else 'Bajista'} | 1 h: {tend1h}\n"
            f"[grafico]({tv_link})\n"
            "────────────────────"
        )
        return

    # Señal SHORT
    if can_short:
        sl = df15["h"].iloc[-15:].max() * 1.005
        tp = precio - (sl - precio) * 3
        operaciones_activas.add(par)

        tv_link = f"https://www.tradingview.com/chart/?symbol=BINANCE:{par}.P"

        enviar(
            "────────────────────\n"
            f"🟥 *SEÑAL SHORT — {par}*\n\n"
            f"💰 Entrada: `{precio:.4f}`\n"
            f"🛑 SL: `{sl:.4f}`\n"
            f"🎯 TP: `{tp:.4f}` (1:3)\n\n"
            f"📈 RSI: {rsi_estado(r)}\n"
            f"📊 Volumen: {fmt(df15['v'].iloc[-1])}\n"
            f"📈 ADX: {adx:.1f} (+DI {plus_di:.1f}  -DI {minus_di:.1f})\n"
            f"📉 MACD hist: {hist_now:.6f}\n"
            f"Tendencia 15 m: {'Alcista' if precio > ema200 else 'Bajista'} | 1 h: {tend1h}\n"
            f"[grafico]({tv_link})\n"
            "────────────────────"
        )
        return

    # --- Acumulación / Ruptura ---
    try:
        df1h_full_raw = client.futures_klines(symbol=par, interval="1h", limit=100)
        df1h_full = pd.DataFrame(df1h_full_raw)[[2,3,4,5]].astype(float)
        df1h_full.columns = ["h","l","c","v"]
    except:
        df1h_full = None

    if df1h_full is not None:

        tr1 = df1h_full["h"] - df1h_full["l"]
        tr2 = (df1h_full["h"] - df1h_full["c"].shift(1)).abs()
        tr3 = (df1h_full["l"] - df1h_full["c"].shift(1)).abs()
        atr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1).rolling(20).mean()

        atr_now = atr.iloc[-1]
        atr_avg = atr.rolling(20).mean().iloc[-1] if len(atr) >= 20 else atr_now
        compresion = atr_now < atr_avg * 0.85 if atr_avg > 0 else False

        vol_now_1h = df1h_full["v"].iloc[-1]
        vol_avg_1h = df1h_full["v"].rolling(20).mean().iloc[-1]
        volumen_bajo = vol_now_1h < vol_avg_1h

        oi_list = []
        try:
            r = requests.get(
                "https://fapi.binance.com/futures/data/openInterestHist",
                params={"symbol": par, "period": "1h", "limit": 5},
                timeout=5
            ).json()
            oi_list = [float(x["sumOpenInterest"]) for x in r if "sumOpenInterest" in x]
        except:
            pass

        acumulacion_oi = False
        if len(oi_list) >= 2:
            acumulacion_oi = oi_list[-1] > (sum(oi_list[:-1]) / len(oi_list[:-1]))

        try:
            ema200_1h_full = df1h_full["c"].ewm(span=EMA_200, adjust=False).mean().iloc[-1]
            direction_possible = "Posible Long" if df1h_full["c"].iloc[-1] > ema200_1h_full else "Posible Short"
        except:
            direction_possible = "Posible Long"

        lookback = 5
        breakout_up   = df1h_full["h"].iloc[-lookback:].max()
        breakout_down = df1h_full["l"].iloc[-lookback:].min()

        # --- Si ya está en acumulación ---
        if par in acumulacion_pairs:
            info = acumulacion_pairs[par]
            close_1h = df1h_full["c"].iloc[-1]
            tv_link = f"https://www.tradingview.com/chart/?symbol=BINANCE:{par}.P"

            # RUPTURA ALCISTA
            if close_1h > info["breakout_up"]:
                enviar(
                    f"🔔 *RUPTURA ACUMULACIÓN — {par}*\n\n"
                    "El precio 1H cerró por encima de la resistencia.\n"
                    f"Ruptura confirmada → {info.get('direction', 'Long')}"
                )
                entrada = float(close_1h)
                sl = float(info["breakout_down"]) * 0.995
                tp = entrada + (entrada - sl) * 2
                enviar(
                    f"🟩 LONG {par}\nEntrada: {entrada:.4f}\nSL: {sl:.4f}\nTP: {tp:.4f}\n"
                    f"[grafico]({tv_link})"
                )
                operaciones_activas.add(par)
                del acumulacion_pairs[par]

            # RUPTURA BAJISTA
            elif close_1h < info["breakout_down"]:
                enviar(
                    f"🔔 *RUPTURA ACUMULACIÓN — {par}*\n\n"
                    "El precio 1H cerró por debajo del soporte.\n"
                    f"Ruptura confirmada → {info.get('direction', 'Short')}"
                )
                entrada = float(close_1h)
                sl = float(info["breakout_up"]) * 1.005
                tp = entrada - (sl - entrada) * 2
                enviar(
                    f"🟥 SHORT {par}\nEntrada: {entrada:.4f}\nSL: {sl:.4f}\nTP: {tp:.4f}\n"
                    f"[grafico]({tv_link})"
                )
                operaciones_activas.add(par)
                del acumulacion_pairs[par]

        else:
            # Nueva acumulación detectada
            if compresion and volumen_bajo and acumulacion_oi:
                acumulacion_pairs[par] = {
                    "breakout_up": breakout_up,
                    "breakout_down": breakout_down,
                    "direction": direction_possible
                }


# ---------------- LOOP ----------------

enviar("✅ Bot iniciado v2.4 – enlaces al perpetual de Binance sin preview")

while True:
    if time.time() - LAST_CLEAR > CLEAR_OPS_EVERY:
        operaciones_activas.clear()
        LAST_CLEAR = time.time()
        enviar("🧹 Reseteado lista de operaciones activas (6 h)")

    for par in pares:
        try:
            analizar(par)
        except:
            pass

    time.sleep(SLEEP_SECONDS)
