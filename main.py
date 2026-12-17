import os
import time
import random
import threading
import requests
import pandas as pd
import numpy as np
import telebot
import telebot.types
import schedule
from http.server import HTTPServer, BaseHTTPRequestHandler

# ==========================================
# ۱. تنظیمات
# ==========================================
TOKEN = os.getenv("TELEGRAM_TOKEN")
bot = telebot.TeleBot(TOKEN)

MY_CHAT_ID = os.getenv("MY_CHAT_ID", "7232581146")

# آدرس عمومی سرویس در Render (خود Render به صورت خودکار این متغیر را تنظیم می‌کند)
PUBLIC_URL = os.getenv("RENDER_EXTERNAL_URL", "https://my-crypto-bot-XXXX.onrender.com")

SYMBOLS = ["BTCUSDT", "ETHUSDT"]
TIMEFRAME = "5"  # 5 دقیقه در Bybit
CHECK_INTERVAL_MINUTES = 5
SIGNAL_COOLDOWN_SECONDS = 900
OPPOSITE_COOLDOWN_SECONDS = 3600

# سطوح ثابت دلاری برای هر نماد (ریسک = SL، TP1=1R، TP2=2R، TP3=3R)
LEVELS = {
    "BTCUSDT": {"sl": 150, "tp1": 150, "tp2": 300, "tp3": 450},
    "ETHUSDT": {"sl": 5, "tp1": 5, "tp2": 10, "tp3": 15},
}

# پارامترهای استراتژی (درصدی برای سازگاری با هر قیمت)
BAND_PROXIMITY_PCT = 0.0015   # ۰.۱۵٪ نزدیکی به باند
MIN_BODY_PCT = 0.0005         # ۰.۰۵٪ حداقل بدنه کندل HA
MOMENTUM_PCT = 0.0002         # ۰.۰۲٪ مومنتوم

# پارامترهای RSI
RSI_PERIOD = 14
RSI_BUY_MAX = 65
RSI_SELL_MIN = 35

# مانیتور زنده
MONITOR_INTERVAL_SECONDS = 5

# ==========================================
# ۲. دریافت داده و اندیکاتورها
# ==========================================
def get_ohlc(symbol, interval=TIMEFRAME, limit=200):
    url = "https://api.bybit.com/v5/market/kline"
    params = {
        "category": "linear",
        "symbol": symbol,
        "interval": interval,
        "limit": limit,
    }
    r = requests.get(url, params=params, timeout=15)
    r.raise_for_status()
    data = r.json()
    if data.get("retCode") != 0:
        raise ValueError(f"Bybit error: {data}")

    rows = data["result"]["list"][::-1]
    df = pd.DataFrame(rows, columns=[
        "openTime", "open", "high", "low", "close", "volume", "turnover"
    ])
    df["openTime"] = pd.to_datetime(df["openTime"].astype(float), unit="ms", utc=True)
    df["openTime"] = df["openTime"].dt.tz_convert("Asia/Tehran")
    for col in ["open", "high", "low", "close"]:
        df[col] = df[col].astype(float)
    df = df.set_index("openTime").sort_index()
    if len(df) > 1:
        df = df.iloc[:-1]  # حذف آخرین کندل بسته‌نشده
    return df

def get_live_price(symbol):
    try:
        url = "https://api.bybit.com/v5/market/tickers"
        params = {"category": "linear", "symbol": symbol}
        r = requests.get(url, params=params, timeout=5)
        if r.status_code == 200:
            data = r.json()
            if data.get("retCode") == 0:
                ticker = data["result"]["list"][0]
                return float(ticker["lastPrice"])
    except Exception:
        pass
    return None

def calculate_heikin_ashi(df):
    ha_close = (df["open"] + df["high"] + df["low"] + df["close"]) / 4
    ha_open = np.zeros(len(df))
    ha_open[0] = (df["open"].iloc[0] + df["close"].iloc[0]) / 2
    for i in range(1, len(df)):
        ha_open[i] = (ha_open[i-1] + ha_close.iloc[i-1]) / 2
    ha_open = pd.Series(ha_open, index=df.index)
    ha_high = pd.concat([df["high"], ha_open, ha_close], axis=1).max(axis=1)
    ha_low = pd.concat([df["low"], ha_open, ha_close], axis=1).min(axis=1)
    return pd.DataFrame({
        "HA_Open": ha_open, "HA_High": ha_high,
        "HA_Low": ha_low, "HA_Close": ha_close
    })

def calculate_bollinger(df, period=20, std=2.0):
    sma = df["close"].rolling(window=period).mean()
    rolling_std = df["close"].rolling(window=period).std()
    upper = sma + (rolling_std * std)
    lower = sma - (rolling_std * std)
    return pd.DataFrame({"BB_Upper": upper, "BB_Lower": lower, "BB_Mid": sma})

def calculate_rsi(df, period=RSI_PERIOD):
    delta = df["close"].diff()
    gain = (delta.where(delta > 0, 0)).rolling(window=period).mean()
    loss = (-delta.where(delta < 0, 0)).rolling(window=period).mean()
    rs = gain / loss
    return 100 - (100 / (1 + rs))

# ==========================================
# ۳. وضعیت‌ها و پیام‌ها
# ==========================================
active_signals = {}
last_direction = {}
last_signal_time = {}
analyze_lock = threading.Lock()
signal_lock = threading.Lock()

SL_MESSAGES = [
    "ضرر بخشی از بازاره، مهم مدیریت سرمایه‌ست. نفس عمیق بکش، دفعه بعد بهتره 💪",
    "این معامله نشد، ولی سیستم و انضباطت عالیه. بازار همیشه فرصت جدید میده 🌱",
    "یه استاپ خوردن دلیل شکست نیست، نشانه‌ی حرفه‌ای بودنته که ریسک رو محدود کردی. ادامه بده 🚀",
    "امروز شاید نه، ولی فردا روز جدیدیه. مهم اینه که حسابت امن مونده و تجربه‌ات بیشتر شده 📈",
    "خونسرد باش رفیق، تریدرهای موفق هم ضرر میکنن. مهم اینه که هر بار قوی‌تر برگردی 💎",
    "استاپ خوردی؟ اشکال نداره. تو ریسکت رو کنترل کردی و این خودش یه برد بزرگه. به مسیرت ادامه بده 🌟",
    "بازار همیشه حق با ما نیست، ولی ما همیشه می‌تونیم یاد بگیریم. این یه درس کوچیک بود، نه پایان راه 📚",
]

TP3_MESSAGES = [
    "🎉🎊 آفرین رفیق! TP3 هم زده شد! 🚀💰 عجب تریدی بود! به خودت افتخار کن، مدیریت و صبرت جواب داد. حالا سودت رو جشن بگیر 🥳🔥",
    "💎🏆 تبریک! TP3 فتح شد! 🎯🚀 این یعنی استراتژی و مدیریتت عالی کار کرده. یه استراحت کن و از سودت لذت ببر ☕️😎",
    "🥳🎈 بوووم! TP3 هم زده شد! 🎊💰 ربات و مدیریت تو یه تیم عالی ساختن. به خودت افتخار کن و آماده باش برای ترید بعدی 🚀✨",
    "🔥🚀 آفرین! TP3 رو هم زدی! 🎯💵 این سود نتیجه‌ی صبر و دیسیپلینه. حالا یه قدم برقص و انرژی بگیر 🕺💃",
]

def send_sl_message(sig):
    text = f"❌ {sig['symbol']} - حد ضرر فعال شد (SL: {sig['sl']:.2f})\n\n" + random.choice(SL_MESSAGES)
    try:
        bot.send_message(MY_CHAT_ID, text)
    except Exception as e:
        print(f"خطا SL: {e}")

def send_tp1_message(sig):
    text = (
        f"🎯 {sig['symbol']} - قیمت به TP1 برخورد کرد (TP1: {sig['tp1']:.2f})!\n\n"
        "پله اول زده شد؛ بخشی از سودت رو ببند و پوزیشن رو سبک کن. ادامه مسیر تا TP2 هم جذابه 😉"
    )
    try:
        bot.send_message(MY_CHAT_ID, text)
    except Exception as e:
        print(f"خطا TP1: {e}")

def send_tp2_message(sig):
    text = (
        f"🔒 {sig['symbol']} - قیمت به TP2 رسید (TP2: {sig['tp2']:.2f})!\n\n"
        "عالی بود! حالا حتماً بخش دیگه‌ای از سودت رو نقد کن و **حد ضرر باقی‌مونده رو بیار روی نقطه ورود (ریسک‌فری کامل)** تا خیالت راحت بشه."
    )
    try:
        bot.send_message(MY_CHAT_ID, text)
    except Exception as e:
        print(f"خطا TP2: {e}")

def send_tp3_message(sig):
    text = f"🏁 {sig['symbol']} - حد سود سوم فعال شد (TP3: {sig['tp3']:.2f})\n\n" + random.choice(TP3_MESSAGES)
    try:
        bot.send_message(MY_CHAT_ID, text)
    except Exception as e:
        print(f"خطا TP3: {e}")

def send_signal_message(symbol, direction, entry, sl, tp1, tp2, tp3, last_bb, last_ha, last_rsi, now):
    direction_fa = "خرید (Long/Buy)" if direction == "BUY" else "فروش (Short/Sell)"
    emoji = "🟢" if direction == "BUY" else "🔴"
    ha_status = "صعودی" if direction == "BUY" else "نزولی"
    text = (
        f"{emoji} سیگنال {direction_fa}\n\n"
        f"نماد: {symbol} (فیوچرز)\n"
        f"تایم‌فریم: {TIMEFRAME}m\n"
        f"قیمت ورود: {entry:.2f}\n"
        f"حد ضرر (SL): {sl:.2f}\n"
        f"حد سود ۱ (TP1): {tp1:.2f}\n"
        f"حد سود ۲ (TP2): {tp2:.2f} (ریسک‌فری)\n"
        f"حد سود ۳ (TP3): {tp3:.2f}\n"
        f"HA: {ha_status}\n"
        f"RSI: {last_rsi:.1f}\n"
        f"BB Upper: {last_bb['BB_Upper']:.2f}\n"
        f"BB Lower: {last_bb['BB_Lower']:.2f}\n"
        f"زمان: {now.strftime('%Y-%m-%d %H:%M')} (ایران)"
    )
    try:
        bot.send_message(MY_CHAT_ID, text)
    except Exception as e:
        print(f"خطا سیگنال: {e}")

# ==========================================
# ۴. مانیتور زنده TP/SL
# ==========================================
def live_monitor_loop():
    while True:
        try:
            with signal_lock:
                signals_copy = dict(active_signals)
            for symbol, sig in signals_copy.items():
                price = get_live_price(symbol)
                if price is None:
                    continue
                direction = sig["direction"]
                sl, tp1, tp2, tp3 = sig["sl"], sig["tp1"], sig["tp2"], sig["tp3"]
                hit = None

                if direction == "BUY":
                    if price <= sl:
                        hit = "SL"
                    elif price >= tp3:
                        hit = "TP3"
                    elif price >= tp2 and not sig["tp2_sent"]:
                        hit = "TP2"
                    elif price >= tp1 and not sig["tp1_sent"]:
                        hit = "TP1"
                else:
                    if price >= sl:
                        hit = "SL"
                    elif price <= tp3:
                        hit = "TP3"
                    elif price <= tp2 and not sig["tp2_sent"]:
                        hit = "TP2"
                    elif price <= tp1 and not sig["tp1_sent"]:
                        hit = "TP1"

                if hit == "SL":
                    send_sl_message(sig)
                    with signal_lock:
                        active_signals.pop(symbol, None)
                elif hit == "TP3":
                    send_tp3_message(sig)
                    with signal_lock:
                        active_signals.pop(symbol, None)
                elif hit == "TP2":
                    send_tp2_message(sig)
                    with signal_lock:
                        if symbol in active_signals:
                            active_signals[symbol]["tp2_sent"] = True
                elif hit == "TP1":
                    send_tp1_message(sig)
                    with signal_lock:
                        if symbol in active_signals:
                            active_signals[symbol]["tp1_sent"] = True
        except Exception as e:
            print(f"خطا مانیتور زنده: {e}")
        time.sleep(MONITOR_INTERVAL_SECONDS)

# ==========================================
# ۵. تحلیل برای هر نماد
# ==========================================
def analyze_symbol(symbol, now):
    try:
        df = get_ohlc(symbol, interval=TIMEFRAME, limit=200)
        if df is None or len(df) < 50:
            print(f"{symbol}: داده کافی نیست.")
            return

        ha = calculate_heikin_ashi(df)
        bb = calculate_bollinger(df)
        rsi = calculate_rsi(df)

        last_bb = bb.iloc[-1]
        last_rsi = float(rsi.iloc[-1])
        prev_rsi = float(rsi.iloc[-2]) if len(rsi) > 1 else last_rsi
        if pd.isna(last_bb["BB_Lower"]) or pd.isna(last_bb["BB_Upper"]) or np.isnan(last_rsi):
            return

        with signal_lock:
            if symbol in active_signals:
                print(f"{symbol}: سیگنال فعال ({active_signals[symbol]['direction']}) در جریان است.")
                return

        last_ha = ha.iloc[-1]
        prev_ha = ha.iloc[-2]
        last_close = float(df["close"].iloc[-1])
        prev_close = float(df["close"].iloc[-2])

        ha_bullish = last_ha["HA_Close"] > last_ha["HA_Open"]
        ha_bearish = last_ha["HA_Close"] < last_ha["HA_Open"]
        prev_ha_bearish = prev_ha["HA_Close"] < prev_ha["HA_Open"]
        prev_ha_bullish = prev_ha["HA_Close"] > prev_ha["HA_Open"]
        body = abs(last_ha["HA_Close"] - last_ha["HA_Open"])

        proximity = last_close * BAND_PROXIMITY_PCT
        min_body = last_close * MIN_BODY_PCT
        momentum_threshold = last_close * MOMENTUM_PCT

        near_lower = last_close <= last_bb["BB_Lower"] + proximity
        near_upper = last_close >= last_bb["BB_Upper"] - proximity
        momentum_up = last_close > prev_close + momentum_threshold
        momentum_down = last_close < prev_close - momentum_threshold

        rsi_allows_buy = last_rsi < RSI_BUY_MAX
        rsi_allows_sell = last_rsi > RSI_SELL_MIN
        rsi_cross_up = prev_rsi < 30 and last_rsi >= 30
        rsi_cross_down = prev_rsi > 70 and last_rsi <= 70

        buy_signal = (
            ha_bullish and prev_ha_bearish and
            near_lower and momentum_up and body > min_body and
            rsi_allows_buy
        )
        sell_signal = (
            ha_bearish and prev_ha_bullish and
            near_upper and momentum_down and body > min_body and
            rsi_allows_sell
        )
        if not buy_signal and ha_bullish and near_lower and momentum_up and rsi_cross_up and body > min_body:
            buy_signal = True
        if not sell_signal and ha_bearish and near_upper and momentum_down and rsi_cross_down and body > min_body:
            sell_signal = True

        direction = "BUY" if buy_signal else ("SELL" if sell_signal else None)
        if direction is None:
            print(f"{symbol} - بررسی {now.strftime('%H:%M')} - سیگنالی نیست. RSI={last_rsi:.1f}")
            return

        if symbol in last_signal_time:
            elapsed = (now - last_signal_time[symbol]).total_seconds()
            if elapsed < SIGNAL_COOLDOWN_SECONDS:
                print(f"{symbol}: کول‌داون ({elapsed:.0f}s)")
                return
            if direction != last_direction.get(symbol) and elapsed < OPPOSITE_COOLDOWN_SECONDS:
                print(f"{symbol}: کول‌داون مخالف ({elapsed:.0f}s)")
                return

        entry = round(last_close, 2)
        lv = LEVELS[symbol]
        if direction == "BUY":
            sl = round(entry - lv["sl"], 2)
            tp1 = round(entry + lv["tp1"], 2)
            tp2 = round(entry + lv["tp2"], 2)
            tp3 = round(entry + lv["tp3"], 2)
        else:
            sl = round(entry + lv["sl"], 2)
            tp1 = round(entry - lv["tp1"], 2)
            tp2 = round(entry - lv["tp2"], 2)
            tp3 = round(entry - lv["tp3"], 2)

        send_signal_message(symbol, direction, entry, sl, tp1, tp2, tp3, last_bb, last_ha, last_rsi, now)

        with signal_lock:
            active_signals[symbol] = {
                "symbol": symbol,
                "direction": direction,
                "entry": entry,
                "sl": sl,
                "tp1": tp1,
                "tp2": tp2,
                "tp3": tp3,
                "signal_candle_time": df.index[-1],
                "tp1_sent": False,
                "tp2_sent": False,
                "open_time": now
            }
        last_direction[symbol] = direction
        last_signal_time[symbol] = now
        print(f"{symbol}: سیگنال {direction} ارسال شد (RSI={last_rsi:.1f}). ورود: {entry}, SL: {sl}, TP1: {tp1}, TP2: {tp2}, TP3: {tp3}")

    except Exception as e:
        print(f"خطا در تحلیل {symbol}: {e}")

def analyze_all():
    if not analyze_lock.acquire(blocking=False):
        return
    try:
        now = pd.Timestamp.now(tz="Asia/Tehran")
        current_minutes = now.hour * 60 + now.minute
        if not (8 * 60 + 30 <= current_minutes <= 19 * 60 + 30):
            return
        for symbol in SYMBOLS:
            analyze_symbol(symbol, now)
    finally:
        analyze_lock.release()

# ==========================================
# ۶. زمان‌بند و وب‌سرور
# ==========================================
def run_scheduler():
    schedule.every(CHECK_INTERVAL_MINUTES).minutes.do(analyze_all)
    analyze_all()
    while True:
        schedule.run_pending()
        time.sleep(1)

class WebhookHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length).decode("utf-8")
            update = telebot.types.Update.de_json(body)
            bot.process_new_updates([update])
        except Exception as e:
            print(f"خطا وب‌هوک: {e}")
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, format, *args):
        pass

def run_server():
    port = int(os.getenv("PORT", 8080))
    server = HTTPServer(("0.0.0.0", port), WebhookHandler)
    server.serve_forever()

# ==========================================
# ۷. تلگرام
# ==========================================
@bot.message_handler(commands=["start", "help"])
def send_welcome(message):
    welcome_text = (
        "خیلی خوش اومدی رفیق\n"
        "اینجا قراره ترس‌هاتو کنار بزاری\n"
        "😎 و جزو آدم‌های قدرتمند توی این دنیا بشی 😎"
    )
    bot.reply_to(message, welcome_text)

@bot.message_handler(commands=["status"])
def send_status(message):
    with signal_lock:
        sigs = dict(active_signals)
    if not sigs:
        bot.reply_to(message, "هیچ سیگنال فعالی وجود ندارد.")
        return
    lines = ["سیگنال‌های فعال:"]
    for sym, s in sigs.items():
        lines.append(
            f"\n🔹 {sym} ({s['direction']})\n"
            f"ورود: {s['entry']}\nSL: {s['sl']}\nTP1: {s['tp1']} (زده شده: {s['tp1_sent']})\n"
            f"TP2: {s['tp2']} (زده شده: {s['tp2_sent']})\nTP3: {s['tp3']}\n"
            f"زمان: {s['open_time'].strftime('%H:%M')}"
        )
    bot.reply_to(message, "\n".join(lines))

# ==========================================
# ۸. اجرا
# ==========================================
if __name__ == "__main__":
    try:
        bot.remove_webhook()
        bot.set_webhook(url=f"{PUBLIC_URL}/webhook", allowed_updates=["message"])
        print(f"Webhook set to: {PUBLIC_URL}/webhook")
    except Exception as e:
        print(f"خطا وب‌هوک: {e}")

    threading.Thread(target=run_scheduler, daemon=True).start()
    threading.Thread(target=live_monitor_loop, daemon=True).start()
    print("Crypto Futures Bot is running... 🚀")
    run_server()