import os
import time
import json
import hmac
import hashlib
import threading
import requests
import pandas as pd
import telebot
from flask import Flask

TOKEN = (os.environ.get('TOKEN') or os.environ.get('BOT_TOKEN') or '').strip()
CHAT_ID = (os.environ.get('CHAT_ID') or '').strip()
API_KEY = (os.environ.get('API_KEY') or '').strip()
SECRET_KEY = (os.environ.get('SECRET_KEY') or '').strip()

# Демо-рахунок VST (для реального потім заміниш на 'https://open-api.bingx.com')
BASE_URL = 'https://open-api-vst.bingx.com'

SYMBOL = 'SOL-USDT'
LEVERAGE = 10
RISK_PERCENT = 0.15   # 15% від вільного депозиту
SL_PERCENT = 0.015    # Стоп-лосс 1.5% від ціни входу (-15% маржі при 10x)
TP_PERCENT = 0.030    # Тейк-профіт 3.0% від ціни входу (+30% маржі при 10x)

print(f"=== СТАРТ БОТА | TOKEN: {'OK' if TOKEN else 'ПУСТО'} | CHAT_ID: {CHAT_ID or 'ПУСТО'} | API_KEY: {'OK' if API_KEY else 'ПУСТО'} ===", flush=True)

bot = telebot.TeleBot(TOKEN) if TOKEN else None
app = Flask(__name__)

last_check_info = "Ще не було перевірки ринку"


def sign_params(params: dict) -> str:
    params['timestamp'] = int(time.time() * 1000)
    query_str = "&".join(f"{k}={v}" for k, v in sorted(params.items()))
    signature = hmac.new(
        SECRET_KEY.encode('utf-8'),
        query_str.encode('utf-8'),
        hashlib.sha256
    ).hexdigest()
    return f"{query_str}&signature={signature}"


def bingx_request(method: str, path: str, params: dict = None):
    if not API_KEY or not SECRET_KEY:
        return {"code": -1, "msg": "Немає API ключів"}
    params = params or {}
    signed_query = sign_params(params)
    url = f"{BASE_URL}{path}?{signed_query}"
    headers = {'X-BX-APIKEY': API_KEY}
    try:
        if method == 'GET':
            return requests.get(url, headers=headers, timeout=7).json()
        elif method == 'POST':
            return requests.post(url, headers=headers, timeout=7).json()
    except Exception as e:
        print(f"Помилка запиту {path}: {e}", flush=True)
        return {"code": -1, "msg": str(e)}


def get_available_balance() -> float:
    r = bingx_request('GET', '/openApi/swap/v2/user/balance')
    if r and r.get('code') == 0:
        return float(r.get('data', {}).get('balance', {}).get('availableMargin', 0.0))
    print(f"Помилка балансу BingX: {r}", flush=True)
    return 0.0


def get_open_positions() -> list:
    r = bingx_request('GET', '/openApi/swap/v2/user/positions', {'symbol': SYMBOL})
    if r and r.get('code') == 0:
        return [p for p in r.get('data', []) if float(p.get('positionAmt', 0)) != 0]
    return []


def set_leverage(position_side: str):
    bingx_request('POST', '/openApi/swap/v2/trade/leverage', {
        'symbol': SYMBOL,
        'side': position_side,
        'leverage': LEVERAGE
    })


def send_tg(text: str):
    print(f"[TG] {text}", flush=True)
    if bot and CHAT_ID:
        try:
            bot.send_message(CHAT_ID, text)
        except Exception as e:
            print(f"Помилка відправки в TG: {e}", flush=True)


def open_position(direction: str, price: float, balance: float):
    margin_usdt = round(balance * RISK_PERCENT, 2)
    if margin_usdt < 2.0:
        send_tg(f"⚠️ Сигнал {direction}, але замало балансу ({balance:.2f} USDT)")
        return

    quantity = round((margin_usdt * LEVERAGE) / price, 2)
    if quantity <= 0:
        return

    if direction == 'LONG':
        side = 'BUY'
        position_side = 'LONG'
        sl_price = round(price * (1 - SL_PERCENT), 3)
        tp_price = round(price * (1 + TP_PERCENT), 3)
    else:
        side = 'SELL'
        position_side = 'SHORT'
        sl_price = round(price * (1 + SL_PERCENT), 3)
        tp_price = round(price * (1 - TP_PERCENT), 3)

    set_leverage(position_side)

    sl_json = json.dumps({
        "type": "STOP_MARKET",
        "stopPrice": sl_price,
        "workingType": "MARK_PRICE"
    }, separators=(',', ':'))

    tp_json = json.dumps({
        "type": "TAKE_PROFIT_MARKET",
        "stopPrice": tp_price,
        "workingType": "MARK_PRICE"
    }, separators=(',', ':'))

    order_params = {
        'symbol': SYMBOL,
        'side': side,
        'positionSide': position_side,
        'type': 'MARKET',
        'quantity': quantity,
        'stopLoss': sl_json,
        'takeProfit': tp_json
    }

    res = bingx_request('POST', '/openApi/swap/v2/trade/order', order_params)
    if res and res.get('code') == 0:
        icon = "🟢" if direction == 'LONG' else "🔴"
        msg = (
            f"{icon} ВІДКРИТО {direction} по {SYMBOL}\n"
            f"Ціна входу: ~{price:.3f}\n"
            f"Об'єм: {quantity} SOL (Маржа: {margin_usdt:.2f} USDT | {LEVERAGE}x)\n"
            f"🎯 TP: {tp_price} | 🛑 SL: {sl_price}"
        )
    else:
        msg = f"❌ Помилка відкриття {direction} по {SYMBOL}:\n{res}"

    send_tg(msg)


def close_all_positions():
    positions = get_open_positions()
    if not positions:
        return "Відкритих позицій по SOL-USDT немає."
    results = []
    for p in positions:
        amt = abs(float(p.get('positionAmt', 0)))
        pos_side = p.get('positionSide', 'LONG')
        close_side = 'SELL' if pos_side == 'LONG' else 'BUY'
        res = bingx_request('POST', '/openApi/swap/v2/trade/order', {
            'symbol': SYMBOL,
            'side': close_side,
            'positionSide': pos_side,
            'type': 'MARKET',
            'quantity': amt
        })
        results.append(f"{pos_side}: {'OK' if res.get('code') == 0 else res}")
    return "Закриття позицій:\n" + "\n".join(results)


def get_bingx_klines(symbol, interval='5m', limit=30):
    url = f'{BASE_URL}/openApi/swap/v3/quote/klines'
    params = {'symbol': symbol, 'interval': interval, 'limit': limit}
    try:
        r = requests.get(url, params=params, timeout=5).json()
        if r.get('code') != 0:
            print(f"Помилка свічок BingX: {r}", flush=True)
            return pd.DataFrame()
        df = pd.DataFrame(r['data'])
        for col in ['open', 'high', 'low', 'close', 'volume']:
            df[col] = df[col].astype(float)
        return df.iloc[::-1].reset_index(drop=True)
    except Exception as e:
        print('Помилка отримання даних:', e, flush=True)
        return pd.DataFrame()


def run_strategy():
    global last_check_info
    df = get_bingx_klines(SYMBOL, '5m', 30)
    df_15m = get_bingx_klines(SYMBOL, '15m', 20)
    if df.empty or df_15m.empty:
        return

    df['EMA20'] = df['close'].ewm(span=20, adjust=False).mean()
    df['Vol_MA'] = df['volume'].rolling(window=20).mean()
    df_15m['EMA20'] = df_15m['close'].ewm(span=20, adjust=False).mean()

    curr = df.iloc[-1]
    curr_15m = df_15m.iloc[-1]

    trend_up = curr_15m['close'] > curr_15m['EMA20']
    trend_down = curr_15m['close'] < curr_15m['EMA20']
    vol_spike = curr['volume'] > (curr['Vol_MA'] * 1.8)

    balance = get_available_balance()
    positions = get_open_positions()
    margin_usdt = round(balance * RISK_PERCENT, 2)

    last_check_info = (
        f"Ціна {SYMBOL}: {curr['close']:.3f}\n"
        f"5m EMA20: {curr['EMA20']:.3f} | 15m EMA20: {curr_15m['EMA20']:.3f}\n"
        f"Об'єм: {curr['volume']:.0f} (середній: {curr['Vol_MA']:.0f})\n"
        f"Тренд 15m: {'ВГОРУ' if trend_up else 'ВНИЗ'}\n"
        f"Депозит VST: {balance:.2f} USDT | Ставка 15%: {margin_usdt:.2f} USDT\n"
        f"Активних позицій: {len(positions)}"
    )

    if positions:
        return

    if trend_up and vol_spike and curr['low'] <= curr['EMA20'] <= curr['close']:
        open_position('LONG', curr['close'], balance)
    elif trend_down and vol_spike and curr['close'] <= curr['EMA20'] <= curr['high']:
        open_position('SHORT', curr['close'], balance)


if bot:
    @bot.message_handler(commands=['start', 'status'])
    def handle_status(message):
        bot.reply_to(message, f"🤖 GasHanter на зв'язку!\nВаш chat_id: {message.chat.id}\n\n{last_check_info}")

    @bot.message_handler(commands=['close'])
    def handle_close(message):
        report = close_all_positions()
        bot.reply_to(message, report)


def strategy_loop():
    print("=== STRATEGY LOOP STARTED ===", flush=True)
    bal = get_available_balance()
    send_tg(
        f"🚀 GasHanter у бойовому режимі (VST)!\n"
        f"Депозит: {bal:.2f} USDT | Вхід 15%: {round(bal * RISK_PERCENT, 2)} USDT | Плече: {LEVERAGE}x"
    )
    while True:
        try:
            run_strategy()
        except Exception as e:
            print('Цикл помилки:', e, flush=True)
        time.sleep(30)


def telegram_polling():
    if not bot:
        print("=== TELEGRAM POLLING СКАСОВАНО: НЕМАЄ TOKEN ===", flush=True)
        return
    print("=== TELEGRAM POLLING STARTED ===", flush=True)
    while True:
        try:
            bot.remove_webhook()
            bot.infinity_polling(timeout=20, long_polling_timeout=10, skip_pending=True)
        except Exception as e:
            print('Помилка Telegram polling:', e, flush=True)
            time.sleep(5)


@app.route("/")
@app.route("/", methods=["HEAD"])
def home():
    return f"Bot is running | {last_check_info}"


if not os.environ.get("BOT_THREADS_STARTED"):
    os.environ["BOT_THREADS_STARTED"] = "1"
    threading.Thread(target=strategy_loop, daemon=True).start()
    threading.Thread(target=telegram_polling, daemon=True).start()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
