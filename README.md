# Kraken UI

Back to the good old days when the Kraken UI showed open/closed orders more nicely.

A small web app on localhost that draws Kraken candlestick charts with your
orders shown the way Kraken's charts used to show them:

- **Closed orders:** a dot on the candle at the exact price the order filled
  at (the average price, for an order filled in parts). Green for buy, red
  for sell.
- **Open orders:** a small dot on the price axis at the order's price, with
  the axis labels left readable. An order priced off the visible scale is a
  small triangle at the top or bottom of the axis.
- Hover over a dot to see the order's details.
- Tick **Show open time of closed orders** to draw a dotted line from each
  closed order's dot back to when the order was opened. The choice is
  remembered in your browser.
- Tick **Show create time of open orders** to draw a dotted line from each
  open order's dot on the price axis back to when the order was created.

Candles and your orders update live over Kraken's WebSocket API. Candles and
order history are stored locally in SQLite, so they're never fetched twice,
and the stored history grows back past Kraken's 720-candle limit while the
app runs.

The app only reads data. It can't place, change or cancel orders.

## Setup

You need Python 3.12 or newer.

1. Install the dependencies:

   ```sh
   python3 -m venv .venv
   .venv/bin/pip install -r requirements.txt
   ```

2. Create a Kraken API key (Settings → API) with exactly these permissions:
   - **Query open orders & trades**
   - **Query closed orders & trades**
   - **Access WebSocket API**

   It needs no funds, trading or withdrawal permissions. The server checks
   the permissions when it starts, and the page says what's missing.

3. Write the config file, and make it readable only by you:

   ```sh
   mkdir -p ~/.config/krakenui
   cp sample-config.toml ~/.config/krakenui/config.toml
   chmod 600 ~/.config/krakenui/config.toml
   ```

   Put your key and secret in it. The server refuses to start if other users
   can read the file.

## Running

```sh
make run
# or, with another config file:
make run CONFIG=/path/to/config.toml
```

Then open <http://127.0.0.1:8150/>. The pair and interval are kept in the
URL, so a bookmark brings back the same chart.

After the PC wakes from sleep (or the browser pauses the page), the page
notices the gap and fills in the missing candles and orders by itself. If
Kraken is rate limiting, it keeps the stored data and tries again with
back-off. The top bar shows how long ago the last live message arrived.

On the first run, the server fetches your whole closed-order history in the
background, slowly enough to stay within Kraken's rate limit. The page shows
"loading order history…" until it's done.

The database is `~/.local/share/krakenui/krakenui.db` by default (see
`[store] path` in the config).

## Security

- The server listens on a loopback address only, and rejects requests whose
  `Host` header isn't `127.0.0.1`, `localhost` or `[::1]` with its port, so
  other websites can't read your orders through your browser.
- The API key, secret and WebSocket token stay in the server process. They
  never reach the page or the log.
- The database holds your order history (never the key), and is created
  readable only by you.
- Other users on the same machine can connect to the port. That's fine on a
  single-user desktop; don't run it on a shared machine.

## Development

```sh
.venv/bin/pip install -r requirements-dev.txt
npm ci
make lint   # black, isort, flake8, mypy, pylint, yamllint, eslint, stylelint, htmlhint
make test   # pytest and node --test
```

## Licences

This project is released into the public domain (see [LICENSE](LICENSE)),
except:

- `app/krakenui/kapi.py` is adapted from
  [krakenex](https://github.com/veox/python3-krakenex/) and is under the
  GNU LGPL v3 (or later), as its header says.
- `app/static/vendor/lightweight-charts.standalone.production.js` is
  [TradingView Lightweight Charts™](https://github.com/tradingview/lightweight-charts),
  Copyright (c) TradingView, Inc., under the Apache License 2.0 (see
  `app/static/vendor/LICENSE-lightweight-charts`).
