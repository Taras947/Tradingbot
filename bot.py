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

    duration_min = int((time.time() - trade['open_time']) / 60)
    send_tg(
        f"{icon} ЗАКРИТО {side} по {symbol}\n"
        f"Причина: {reason} (тривалість: {duration_min} хв)\n"
        f"Вхід: {entry:.{p_prec}f} → Вихід: ~{last_price:.{p_prec}f}\n"
        f"{pnl_line}\n"
        f"💰 Актуальний баланс: {balance:.2f} USDT"
    )


def update_sl_order(symbol: str, pos_side: str, quantity: float, new_sl: float) -> bool:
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
    cfg = ASSETS[symbol]
    p_prec = cfg['price_prec']
    pos_side = pos.get('positionSide', 'LONG')
    entry_price = float(pos.get('avgPrice', 0))
    quantity = abs(float(pos.get('positionAmt', 0)))
    if entry_price <= 0 or quantity <= 0:
        return

    if symbol not in active_trades:
        active_trades[symbol] = {
            'side': pos_side,
            'entry': entry_price,
            'qty': quantity,
            'open_time': time.time()
        }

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
    fee_pad = 0.0012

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


def open_position(symbol: str, direction: str, price: float, balance: float, rsi_val: float):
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
        active_trades[symbol] = {
            'side': position_side,
            'entry': price,
            'qty': quantity,
            'open_time': time.time()
        }
        icon = "🟢" if direction == 'LONG' else "🔴"
        coin_name = symbol.split('-')[0]
        msg = (
            f"{icon} ВХІД {direction} по {symbol}\n"
            f"Ціна: ~{price:.{price_prec}f} | RSI(5m): {rsi_val:.1f}\n"
            f"Об'єм: {quantity} {coin_name} (Маржа: {round(notional / leverage, 2):.2f} USDT | {leverage}x)\n"
            f"🎯 TP: {tp_price} | 🛑 SL: {sl_price}\n"
            f"🛡 Беззбиток активується при +{cfg['be_trigger']*100:.2f}%"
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

    if not results:
        return "Відкритих позицій по SOL-USDT та XAUT-USDT немає."
    return "Ручне закриття позицій:\n" + "\n".join(results)


def calc_rsi(series: pd.Series, period: int = 14) -> pd.Series:
    delta = series.diff()
    gain = delta.clip(lower=0).ewm(alpha=1/period, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1/period, adjust=False).mean()
    rs = gain / loss.replace(0, 1e-10)
    return 100 - (100 / (1 + rs))


def get_bingx_klines(symbol: str, interval='1m', limit=35):
    url = f'{BASE_URL}/openApi/swap/v3/quote/klines'
    params = {'symbol': symbol, 'interval': interval, 'limit': limit}
    try:
        r = requests.get(url, params=params, timeout=5).json()
        if r.get('code') != 0:
            return pd.DataFrame()
        df = pd.DataFrame(r['data'])
        for col in ['open', 'high', 'low', 'close', 'volume']:
            df[col] = df[col].astype(float)
        return df.iloc[::-1].reset_index(drop=True)
    except Exception:
        return pd.DataFrame()


def run_strategy():
    global last_balance_info
    balance = get_available_balance()
    margin_usdt = round(balance * RISK_PERCENT, 2)
    total_positions = 0

    for symbol, cfg in ASSETS.items():
        df_1m = get_bingx_klines(symbol, '1m', 30)
        df_5m = get_bingx_klines(symbol, '5m', 35)
        if df_1m.empty or df_5m.empty:
            status_map[symbol] = f"⚠️ {symbol}: немає даних від BingX"
            continue

        df_1m['EMA20'] = df_1m['close'].ewm(span=20, adjust=False).mean()
        df_1m['Vol_MA'] = df_1m['volume'].shift(1).rolling(window=20).mean()
        df_5m['EMA20'] = df_5m['close'].ewm(span=20, adjust=False).mean()
        df_5m['RSI'] = calc_rsi(df_5m['close'], 14)

        curr = df_1m.iloc[-1]       # Поточна жива ціна
        prev = df_1m.iloc[-2]       # Остання повністю закрита 1m свічка
        curr_5m = df_5m.iloc[-1]
        rsi_val = curr_5m['RSI']

        trend_up = curr_5m['close'] > curr_5m['EMA20']
        trend_down = curr_5m['close'] < curr_5m['EMA20']

        active_vol = max(prev['volume'], curr['volume'])
        vol_spike = active_vol > (curr['Vol_MA'] * cfg['vol_mult'])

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
            if symbol in active_trades:
                balance = get_available_balance()
                notify_trade_closed(symbol, curr['close'], balance)
            trailing_state.pop(symbol, None)

        status_map[symbol] = (
            f"📊 {symbol} ({cfg['leverage']}x):\n"
            f"Ціна: {curr['close']:.{p_prec}f} | RSI(5m): {rsi_val:.1f}\n"
            f"1m EMA20: {curr['EMA20']:.{p_prec}f} | 5m EMA20: {curr_5m['EMA20']:.{p_prec}f}\n"
            f"Об'єм (1m закр): {prev['volume']:.0f} (сер: {curr['Vol_MA']:.0f} | поріг: x{cfg['vol_mult']})\n"
            f"Тренд 5m: {'ВГОРУ' if trend_up else 'ВНИЗ'} | Позицій: {len(positions)}{sl_info}"
        )

        if positions:
            continue

        pad = curr['EMA20'] * 0.0006
        touched_long = (prev['low'] <= prev['EMA20'] + pad and curr['close'] >= curr['EMA20']) or \
                       (curr['low'] <= curr['EMA20'] + pad and curr['close'] >= curr['EMA20'])
        touched_short = (prev['high'] >= prev['EMA20'] - pad and curr['close'] <= curr['EMA20']) or \
                        (curr['high'] >= prev['EMA20'] - pad and curr['close'] <= curr['EMA20'])

        if trend_up and rsi_val < 68 and vol_spike and touched_long:
            open_position(symbol, 'LONG', curr['close'], balance, rsi_val)
            balance = get_available_balance()
        elif trend_down and rsi_val > 32 and vol_spike and touched_short:
            open_position(symbol, 'SHORT', curr['close'], balance, rsi_val)
            balance = get_available_balance()

    last_balance_info = (
        f"💰 Депозит VST: {balance:.2f} USDT | Ставка 15%: {margin_usdt:.2f} USDT\n"
        f"Всього активних позицій: {total_positions}"
    )


if bot:
    @bot.message_handler(commands=['start', 'status'])
    def handle_status(message):
        bot.reply_to(message, f"🤖 GasHanter v3.1 (1m/5m Скальп) на зв'язку!\n\n{get_status_text()}")

    @bot.message_handler(commands=['close'])
    def handle_close(message):
        if CHAT_ID and str(message.chat.id) != CHAT_ID:
            bot.reply_to(message, "⛔ Немає доступу.")
            return
        report = close_all_positions()
        bot.reply_to(message, report)


def strategy_loop():
    print("=== STRATEGY LOOP v3.1 STARTED ===", flush=True)
    bal = get_available_balance()
    pairs = ", ".join(ASSETS.keys())
    send_tg(
        f"⚡ GasHanter v3.1 (закриті 1m свічки + швидкий трейлінг) запущено!\n"
        f"Пари: {pairs} | Цикл: {LOOP_INTERVAL} сек\n"
        f"Депозит: {bal:.2f} USDT | Вхід 15%: {round(bal * RISK_PERCENT, 2)} USDT"
    )
    while True:
        try:
            run_strategy()
        except Exception as e:
            print('Цикл помилки:', e, flush=True)
        time.sleep(LOOP_INTERVAL)


def telegram_polling():
    if not bot:
        return
    while True:
        try:
            bot.remove_webhook()
            bot.infinity_polling(timeout=20, long_polling_timeout=10, skip_pending=True)
        except Exception:
            time.sleep(5)


@app.route("/")
@app.route("/", methods=["HEAD"])
def home():
    return f"Bot v3.1 is running | {get_status_text()}"


if not os.environ.get("BOT_THREADS_STARTED"):
    os.environ["BOT_THREADS_STARTED"] = "1"
    threading.Thread(target=strategy_loop, daemon=True).start()
    threading.Thread(target=telegram_polling, daemon=True).start()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
