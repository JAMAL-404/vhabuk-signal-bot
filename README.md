# VHABUK Signal Bot by Rafsan

Telegram bot: tap an asset button, get its live VHABUK signal instantly.
Real market only, no OTC. Rule-based signal, win is not guaranteed.

Assets: EUR/USD, GBP/USD, USD/JPY, AUD/USD, USD/CAD, XAU/USD (Gold),
BTC/USD, ETH/USD, BNB/USD, SOL/USD.

Data: Yahoo Finance 1m candles (forex),
Kraken 1m candles (crypto + PAXG gold-backed token tracking XAU/USD,
since Yahoo gold futures returned no 1m candles in testing). If the market is closed/stale, the bot says
so with the last candle time instead of giving a fake signal.

Signal logic mirrors VHABUK-Indicator.pine: score from last closed 1m
candle, EMA 9/21 trend, signal when score >= 3 and difference >= 2,
else WAIT.

## Run / deploy (Railway)
1. Create the bot in BotFather (/newbot) and copy its token.
2. Push this folder to a GitHub repo, create a Railway service from it.
3. In Railway > Variables, add `BOT_TOKEN` = your bot token (paste it
   yourself in Railway; never send the token in chat).
4. Start command: `python3 bot.py` (Procfile already set).
5. Open the bot in Telegram, press /start, tap an asset.

Users who press /start are saved in users.json (note: on Railway the
file resets on redeploy unless a volume is attached).
