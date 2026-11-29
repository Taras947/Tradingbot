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

# Індивідуальні налаштування під кожен інструмент (швидший інтрадей + трейлінг)
ASSETS = {
    'SOL-USDT': {
        'leverage': 10,
        'sl': 0.010,          # 1.0% початковий стоп (-10% маржі при 10x)
        'tp': 0.025,          # 2.5% стеля тейку (+25% маржі при 10x)
        'be_trigger': 0.006,  # при +0.6% руху переводимо стоп у беззбиток
        'trail_dist': 0.005,  # далі стоп тягнеться за ціною на відстані 0.5%
        'vol_mult': 1.5,      # сплеск об'єму > 1.5x
        'qty_prec': 2,
        'price_prec': 3
    },
    'XAUT-USDT': {
        'leverage': 9,
        'sl': 0.005,          # 0.5% початковий стоп
        'tp': 0.012,          # 1.2% стеля тейку
        'be_trigger': 0.004,  # при +0.4% руху переводимо стоп у беззбиток
        'trail_dist': 0.003,  # далі стоп тягнеться на відстані 0.3%
        'vol_mult': 1.4,      # сплеск об'єму > 1.4x
        'qty_prec': 3,
        'price_prec': 2
    }
}

print(f"=== СТАРТ БОТА | TOKEN: {'OK' if TOKEN else 'ПУСТО'} | CHAT_ID: {CHAT_ID or 'ПУСТО'} | API_KEY: {'OK' if API_KEY else 'OK' if API_KEY else 'ПУСТО'} ===", flush=True)

bot = telebot.TeleBot(TOKEN) if TOKEN else None
app = Flask(__name__)

status_map = {sym: f"{sym}: очікування перевірки..." for sym in ASSETS}
last_balance_info = "Баланс ще не перевірявся"
trailing_state = {}  # Стан активного трейлінг-стопу по кожній монеті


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
    print(f"Помилка балансу BingX: {r}", flush=True)
    return 0.0


def get_open_positions(symbol: str) -> list:
    r = bingx_request('GET', '/openApi/swap/v2/user/positions', {'symbol': symbol})
    if r and r.get('code') == 0:
        return [p for p in r.get('data', []) if float(p.get('positionAmt', 0)) != 0]
    return []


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


def update_sl_order(symbol: str, pos_side: str, quantity: float, new_sl: float) -> bool:
    """Скасовує старі SL-ордери по парі і ставить новий STOP_MARKET на біржі."""
    open_orders = bingx_request('GET', '/openApi/swap/v2/trade/openOrders', {'symbol': symbol})
    if open_orders and open_orders.get('code') == 0:
        orders = open_orders.get('data', {}).get('orders', [])
        for o in orders:
            if o.get('type') == 'STOP_MARKET' and o.get('positionSide') == pos_side:
                bingx_request('DELETE', '/openApi/swap/v2/trade/order', {
                    'symbol': symbol,
                    'orderId': o.get('orderId')
                })

    close_side = 'SELL' if pos_side == 'LONG' else 'BUY'
    res = bingx_request('POST', '/openApi/swap/v2/trade/order', {
        'symbol': symbol,
        'side': close_side,
        'positionSide': pos_side,
        'type': 'STOP_MARKET',
        'quantity': quantity,
        'stopPrice': new_sl,
        'workingType': 'MARK_PRICE'
    })
    return bool(res and res.get('code') == 0)


def manage_trailing_stop(symbol: str, pos: dict, current_price: float):
    """Керує переведенням у беззбиток та підтягуванням стопу за ціною."""
    cfg = ASSETS[symbol]
    p_prec = cfg['price_prec']
    pos_side = pos.get('positionSide', 'LONG')
    entry_price = float(pos.get('avgPrice', 0))
    quantity = abs(float(pos.get('positionAmt', 0)))
    if entry_price <= 0 or quantity <= 0:
        return

    state = trailing_state.get(symbol)
    if not state or state.get('side') != pos_side or abs(state.get('entry', 0) - entry_price) > 1e-6:
        init_sl = round(entry_price * (1 - cfg['sl'] if pos_side == 'LONG' else 1 + cfg['sl']), p_prec)
        state = {
            'side': pos_side,
            'entry': entry_price,
            'sl': init_sl,
            'be_done': False
        }
        trailing_state[symbol] = state

    be_trigger = cfg['be_trigger']
    trail_dist = cfg['trail_dist']
    fee_pad = 0.0012  # +0.12% запас на комісію біржі для чистого беззбитку

    if pos_side == 'LONG':
        profit_pct = (current_price - entry_price) / entry_price
        if profit_pct >= be_trigger:
            be_price = round(entry_price * (1 + fee_pad), p_prec)
            trail_price = round(current_price * (1 - trail_dist), p_prec)
            target_sl = max(be_price, trail_price)

            if target_sl > state['sl']:
                if update_sl_order(symbol, 'LONG', quantity, target_sl):
                    tag = "Трейлінг SL" if state['be_done'] else "Беззбиток SL"
                    state['sl'] = target_sl
                    state['be_done'] = True
                    send_tg(f"🛡 {symbol} (LONG): {tag} підтягнуто на {target_sl:.{p_prec}f} (профіт +{profit_pct*100:.2f}%)")

    elif pos_side == 'SHORT':
        profit_pct = (entry_price - current_price) / entry_price
        if profit_pct >= be_trigger:
            be_price = round(entry_price * (1 - fee_pad), p_prec)
            trail_price = round(current_price * (1 + trail_dist), p_prec)
            target_sl = min(be_price, trail_price)

            if target_sl < state['sl']:
                if update_sl_order(symbol, 'SHORT', quantity, target_sl):
                    tag = "Трейлінг SL" if state['be_done'] else "Беззбиток SL"
                    state['sl'] = target_sl
                    state['be_done'] = True
                    send_tg(f"🛡 {symbol} (SHORT): {tag} підтягнуто на {target_sl:.{p_prec}f} (профіт +{profit_pct*100:.2f}%)")


def open_position(symbol: str, direction: str, price: float, balance: float):
    cfg = ASSETS[symbol]
    leverage = cfg['leverage']
    sl_pct = cfg['sl']
    tp_pct = cfg['tp']
    qty_prec = cfg['qty_prec']
    price_prec = cfg['price_prec']

    margin_usdt = round(balance * RISK_PERCENT, 2)
    if margin_usdt < 2.0:
        send_tg(f"⚠️ Сигнал {direction} по {symbol}, але замало балансу ({balance:.2f} USDT)")
        return

    # Ліміт номіналу 95k USDT проти помилки BingX 101209
    notional = min(margin_usdt * leverage, 95000.0)
    quantity = round(notional / price, qty_prec)
    if quantity <= 0:
        return

    if direction == 'LONG':
        side = 'BUY'
        position_side = 'LONG'
        sl_price = round(price * (1 - sl_pct), price_prec)
        tp_price = round(price * (1 + tp_pct), price_prec)
    else:
        side = 'SELL'
        position_side = 'SHORT'
        sl_price = round(price * (1 + sl_pct), price_prec)
        tp_price = round(price * (1 - tp_pct), price_prec)

    set_leverage(symbol, position_side, leverage)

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
        'symbol': symbol,
        'side': side,
        'positionSide': position_side,
        'type': 'MARKET',
        'quantity': quantity,
        'stopLoss': sl_json,
        'takeProfit': tp_json
    }

    res = bingx_request('POST', '/openApi/swap/v2/trade/order', order_params)
    if res and res.get('code') == 0:
        trailing_state[symbol] = {
            'side': position_side,
            'entry': price,
            'sl': sl_price,
            'be_done': False
        }
        icon = "🟢" if direction == 'LONG' else "🔴"
        coin_name = symbol.split('-')[0]
        msg = (
            f"{icon} ВІДКРИТО {direction} по {symbol}\n"
            f"Ціна входу: ~{price:.{price_prec}f}\n"
            f"Об'єм: {quantity} {coin_name} (Маржа: {round(notional / leverage, 2):.2f} USDT | {leverage}x)\n"
            f"🎯 TP: {tp_price} | 🛑 SL: {sl_price}"
        )
    else:
        msg = f"❌ Помилка відкриття {direction} по {symbol}:\n{res}"

    send_tg(msg)


def close_all_positions():
    results = []
    for symbol in ASSETS:
        positions = get_open_positions(symbol)
        for p in positions:
            amt = abs(float(p.get('positionAmt', 0)))
            pos_side = p.get('positionSide', 'LONG')
            close_side = 'SELL' if pos_side == 'LONG' else 'BUY'
            res = bingx_request('POST', '/openApi/swap/v2/trade/order', {
                'symbol': symbol,
                'side': close_side,
                'positionSide': pos_side,
                'type': 'MARKET',
                'quantity': amt
            })
            results.append(f"{symbol} ({pos_side}): {'OK' if res.get('code') == 0 else res}")
        trailing_state.pop(symbol, None)

    if not results:
        return "Відкритих позицій по SOL-USDT та XAUT-USDT немає."
    return "Закриття позицій:\n" + "\n".join(results)


def calc_rsi(series: pd.Series, period: int = 14) -> pd.Series:
    delta = series.diff()
    gain = delta.clip(lower=0).ewm(alpha=1/period, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1/period, adjust=False).mean()
    rs = gain / loss.replace(0, 1e-10)
    return 100 - (100 / (1 + rs))


def get_bingx_klines(symbol: str, interval='5m', limit=35):
    url = f'{BASE_URL}/openApi/swap/v3/quote/klines'
    params = {'symbol': symbol, 'interval': interval, 'limit': limit}
    try:
        r = requests.get(url, params=params, timeout=5).json()
        if r.get('code') != 0:
            print(f"Помилка свічок BingX ({symbol}): {r}", flush=True)
            return pd.DataFrame()
        df = pd.DataFrame(r['data'])
        for col in ['open', 'high', 'low', 'close', 'volume']:
            df[col] = df[col].astype(float)
        return df.iloc[::-1].reset_index(drop=True)
    except Exception as e:
        print(f'Помилка отримання даних ({symbol}):', e, flush=True)
        return pd.DataFrame()


def run_strategy():
    global last_balance_info
    balance = get_available_balance()
    margin_usdt = round(balance * RISK_PERCENT, 2)
    total_positions = 0

    for symbol, cfg in ASSETS.items():
        df = get_bingx_klines(symbol, '5m', 30)
        df_15m = get_bingx_klines(symbol, '15m', 35)
        if df.empty or df_15m.empty:
            status_map[symbol] = f"⚠️ {symbol}: немає даних від BingX"
            continue

        df['EMA20'] = df['close'].ewm(span=20, adjust=False).mean()
        df['Vol_MA'] = df['volume'].rolling(window=20).mean()
        df_15m['EMA20'] = df_15m['close'].ewm(span=20, adjust=False).mean()
        df_15m['RSI'] = calc_rsi(df_15m['close'], 14)

        curr = df.iloc[-1]
        curr_15m = df_15m.iloc[-1]
        rsi_val = curr_15m['RSI']

        trend_up = curr_15m['close'] > curr_15m['EMA20']
        trend_down = curr_15m['close'] < curr_15m['EMA20']
        vol_spike = curr['volume'] > (curr['Vol_MA'] * cfg['vol_mult'])

        positions = get_open_positions(symbol)
        total_positions += len(positions)
        p_prec = cfg['price_prec']

        sl_info = ""
        if positions:
            manage_trailing_stop(symbol, positions[0], curr['close'])
            cur_sl = trailing_state.get(symbol, {}).get('sl')
            if cur_sl:
                sl_info = f" | Активний SL: {cur_sl:.{p_prec}f}"
        else:
            trailing_state.pop(symbol, None)

        status_map[symbol] = (
            f"📊 {symbol} ({cfg['leverage']}x):\n"
            f"Ціна: {curr['close']:.{p_prec}f} | RSI(15m): {rsi_val:.1f}\n"
            f"5m EMA20: {curr['EMA20']:.{p_prec}f} | 15m EMA20: {curr_15m['EMA20']:.{p_prec}f}\n"
            f"Об'єм: {curr['volume']:.0f} (сер: {curr['Vol_MA']:.0f} | поріг: x{cfg['vol_mult']})\n"
            f"Тренд 15m: {'ВГОРУ' if trend_up else 'ВНИЗ'} | Позицій: {len(positions)}{sl_info}"
        )

        if positions:
            continue

        # Вхід тільки при підтвердженому відкаті до 5m EMA20 + об'ємі + без екстремального RSI
        if trend_up and rsi_val < 65 and vol_spike and curr['low'] <= curr['EMA20'] <= curr['close']:
            open_position(symbol, 'LONG', curr['close'], balance)
            balance = get_available_balance()
        elif trend_down and rsi_val > 35 and vol_spike and curr['close'] <= curr['EMA20'] <= curr['high']:
            open_position(symbol, 'SHORT', curr['close'], balance)
            balance = get_available_balance()

    last_balance_info = (
        f"💰 Депозит VST: {balance:.2f} USDT | Ставка 15%: {margin_usdt:.2f} USDT\n"
        f"Всього активних позицій: {total_positions}"
    )


if bot:
    @bot.message_handler(commands=['start', 'status'])
    def handle_status(message):
        bot.reply_to(message, f"🤖 GasHanter на зв'язку!\nВаш chat_id: {message.chat.id}\n\n{get_status_text()}")

    @bot.message_handler(commands=['close'])
    def handle_close(message):
        if CHAT_ID and str(message.chat.id) != CHAT_ID:
            bot.reply_to(message, "⛔ Немає доступу.")
            return
        report = close_all_positions()
        bot.reply_to(message, report)


def strategy_loop():
    print("=== STRATEGY LOOP STARTED ===", flush=True)
    bal = get_available_balance()
    pairs = ", ".join(ASSETS.keys())
    send_tg(
        f"🚀 GasHanter v2 (Трейлінг + RSI) запущено!\n"
        f"Пари: {pairs}\n"
        f"Депозит: {bal:.2f} USDT | Вхід 15%: {round(bal * RISK_PERCENT, 2)} USDT"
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
    return f"Bot is running | {get_status_text()}"


if not os.environ.get("BOT_THREADS_STARTED"):
    os.environ["BOT_THREADS_STARTED"] = "1"
    threading.Thread(target=strategy_loop, daemon=True).start()
    threading.Thread(target=telegram_polling, daemon=True).start()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
