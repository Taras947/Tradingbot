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

RISK_PERCENT = 0.15   # 15% від вільного депозиту на одну угоду
LOOP_INTERVAL = 10    # Перевірка ринку та трейлінгу кожні 10 секунд

# Швидкі інтрадей/скальп налаштування (5m тренд + 1m вхід по закритих свічках)
ASSETS = {
    'SOL-USDT': {
        'leverage': 10,
        'sl': 0.006,           # 0.6% початковий стоп (-6% маржі при 10x)
        'tp': 0.018,           # 1.8% стеля тейку (+18% маржі при 10x)
        'be_trigger': 0.0035,  # при +0.35% переводимо стоп у беззбиток
        'trail_dist': 0.0025,  # далі стоп тягнеться за ціною на 0.25%
        'vol_mult': 1.2,       # сплеск об'єму > 1.2x
        'qty_prec': 2,
        'price_prec': 3
    },
    'XAUT-USDT': {
        'leverage': 9,
        'sl': 0.0035,          # 0.35% початковий стоп
        'tp': 0.010,           # 1.0% стеля тейку
        'be_trigger': 0.0022,  # при +0.22% переводимо стоп у беззбиток
        'trail_dist': 0.0015,  # далі стоп тягнеться на 0.15%
        'vol_mult': 1.15,      # сплеск об'єму > 1.15x
        'qty_prec': 3,
        'price_prec': 2
    }
}

print(f"=== СТАРТ БОТА v3.1 | TOKEN: {'OK' if TOKEN else 'ПУСТО'} | CHAT_ID: {CHAT_ID or 'ПУСТО'} | API_KEY: {'OK' if API_KEY else 'ПУСТО'} ===", flush=True)

bot = telebot.TeleBot(TOKEN) if TOKEN else None
app = Flask(__name__)

status_map = {sym: f"{sym}: очікування перевірки..." for sym in ASSETS}
last_balance_info = "Баланс ще не перевірявся"
trailing_state = {}   # Стан активного трейлінгу
active_trades = {}    # Зберігаємо відкриті угоди для фіксації їх закриття


def get_status_text() -> str:
    blocks = "\n\n".join(status_map.values())
    return f"{blocks}\n\n{last_balance_info}"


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
        elif method == 'DELETE':
            return requests.delete(url, headers=headers, timeout=7).json()
    except Exception as e:
        print(f"Помилка запиту {path}: {e}", flush=True)
        return {"code": -1, "msg": str(e)}


def get_available_balance() -> float:
    r = bingx_request('GET', '/openApi/swap/v2/user/balance')
    if r and r.get('code') == 0:
        return float(r.get('data', {}).get('balance', {}).get('availableMargin', 0.0))
    return 0.0


def get_open_positions(symbol: str) -> list:
    r = bingx_request('GET', '/openApi/swap/v2/user/positions', {'symbol': symbol})
    if r and r.get('code') == 0:
        return [p for p in r.get('data', []) if float(p.get('positionAmt', 0)) != 0]
    return []


def get_last_realized_pnl(symbol: str) -> tuple:
    r = bingx_request('GET', '/openApi/swap/v2/user/income', {
        'symbol': symbol,
        'incomeType': 'REALIZED_PNL',
        'limit': 5
    })
    pnl = None
    if r and r.get('code') == 0 and r.get('data'):
        pnl = float(r['data'][0].get('income', 0.0))

    r_fee = bingx_request('GET', '/openApi/swap/v2/user/income', {
        'symbol': symbol,
        'incomeType': 'TRADING_FEE',
        'limit': 5
    })
    fee = 0.0
    if r_fee and r_fee.get('code') == 0 and r_fee.get('data'):
        fee = float(r_fee['data'][0].get('income', 0.0))

    return pnl, fee


def set_leverage(symbol: str, position_side: str, leverage: int):
    bingx_request('POST', '/openApi/swap/v2/trade/leverage', {
        'symbol': symbol,
        'side': position_side,
        'leverage': leverage
    })


def send_tg(text: str):
    print(f"[TG] {text}", flush=True)
    if bot and CHAT_ID:
        try:
            bot.send_message(CHAT_ID, text)
        except Exception as e:
            print(f"Помилка відправки в TG: {e}", flush=True)


def notify_trade_closed(symbol: str, last_price: float, balance: float):
    trade = active_trades.pop(symbol, None)
    st = trailing_state.pop(symbol, None)
    if not trade:
        return

    p_prec = ASSETS[symbol]['price_prec']
    side = trade['side']
    entry = trade['entry']
    qty = trade['qty']
    be_done = st.get('be_done', False) if st else False

    time.sleep(1.5)
    pnl, fee = get_last_realized_pnl(symbol)

    if pnl is not None:
        net_pnl = pnl + fee
        icon = "✅" if net_pnl > 0 else ("🛡" if be_done and net_pnl > -15 else "🛑")
        reason = "Трейлінг / Беззбиток" if be_done else ("Тейк-профіт" if pnl > 0 else "Стоп-лос / Вручну")
        pnl_line = f"Результат: {pnl:+.2f} USDT (комісія {fee:.2f} | чистими: {net_pnl:+.2f} USDT)"
    else:
        diff = (last_price - entry) * qty if side == 'LONG' else (entry - last_price) * qty
        icon = "✅" if diff > 0 else "🛑"
        reason = "Трейлінг / Беззбиток" if be_done else "Стоп-лос / Тейк / Вручну"
        pnl_line = f"Орієнт. PnL: {diff:+.2f} USDT"

    duration
