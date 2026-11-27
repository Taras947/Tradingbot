import time
import requests
import pandas as pd
import telebot
import os
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler

class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Bot is running")

def run_dummy_server():
    port = int(os.environ.get("PORT", 10000))
    server = HTTPServer(("0.0.0.0", port), HealthCheckHandler)
    server.serve_forever()

threading.Thread(target=run_dummy_server, daemon=True).start()


TOKEN = os.environ.get ('8848023609:AAGsgp8u6XfQghpZFF0zvBorJ84g1nLTnFw')
CHAT_ID = os.environ.get ('5619629430')
API_KEY = os.environ.get ('yvRIDnW6LALdUr11xawtDVIDji2p9pzIsjQALu8J3ZzhVJbd1ak7DuNjrpWrcmP7SLdrDQTjiqnChQg71orWA')
SECRET_KEY = os.environ.get('F6NM0FvTRTU6r9hAI6J2cKYfgBqD3FdaUaawYZdsAFSiDXQV5xRcO4oymN6nsy8iedF15sfOl2C2hERfOHQ')
BASE_URL = 'https://open-api-vst.bingx.com' # Для демо-рахунку VST

SYMBOL = 'SOL-USDT'
LEVERAGE = 10
MARGIN_USDT = 15.0

bot = telebot.TeleBot(TOKEN)

def get_bingx_klines(symbol, interval='5m', limit=30):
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
    except Exception as e:
        print('Помилка отримання даних:', e)
        return pd.DataFrame()

def run_strategy():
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

    if trend_up and vol_spike and curr['low'] <= curr['EMA20'] <= curr['close']:
        print(f"Сигнал на купівлю: {curr['close']}")
        # Тут буде логіка відправки ордера
    elif trend_down and vol_spike and curr['close'] <= curr['EMA20'] <= curr['high']:
        print(f"Сигнал на продаж: {curr['close']}")

while True:
    try:
        run_strategy()
    except Exception as e:
        print('Цикл помилки:', e)
    time.sleep(30)
    import os
import threading
from flask import Flask


def run_bot():
    while True:
        try:
            run_strategy()
        except Exception as e:
            print("Цикл помилки:", e)
        time.sleep(30)


app = Flask(__name__)


@app.route("/")
def home():
    return "Bot is running"


if __name__ == "__main__":
    threading.Thread(target=run_bot, daemon=True).start()
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)

