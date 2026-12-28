// Pure functions used by app.js, kept here so that Node can test them
// (node --test tests/js). Loaded as a classic script it defines KrakenLogic;
// required from Node it exports the same object.
(function (root) {
  "use strict";

  const BUY_COLOR = "#00e676";
  const SELL_COLOR = "#ff1744";

  const PERMISSIONS = [
    "Query open orders & trades",
    "Query closed orders & trades",
    "Access WebSocket API",
  ];

  const HOW_TO_FIX =
    "In Kraken, go to Settings → API, edit this key, and turn on ";

  const PROBLEM_TEXT = {
    missing_websocket_permission:
      "This key doesn't have WebSocket permission. " +
      HOW_TO_FIX +
      "“Access WebSocket API” (called “WebSocket interface” on some pages).",
    missing_open_orders_permission:
      "This key can't see your open orders. " +
      HOW_TO_FIX +
      "“Query open orders & trades” under Orders and trades.",
    missing_closed_orders_permission:
      "This key can't see your order history. " +
      HOW_TO_FIX +
      "“Query closed orders & trades” under Orders and trades.",
    invalid_key:
      "Kraken doesn't accept this key. Check the key and secret in the " +
      "config file, or create a new key. (Another program using the same " +
      "key at the same time can also cause this.)",
    kraken_unreachable:
      "Kraken can't be reached at the moment. The server tries again " +
      "every 30 seconds.",
    kraken_error:
      "Kraken returned an error while the key was being checked. The " +
      "server tries again every 30 seconds.",
  };

  const INTERVAL_LABELS = {
    1: "1m",
    5: "5m",
    15: "15m",
    30: "30m",
    60: "1h",
    240: "4h",
    1440: "1d",
    10080: "1w",
    21600: "15d",
  };

  /** Start time of the candle an order closed in. */
  function candleTime(closetm, interval) {
    const step = interval * 60;
    return Math.floor(closetm / step) * step;
  }

  function isWhitespace(item) {
    return item.open === undefined;
  }

  /**
   * Series markers for closed orders: a dot on the candle the order closed
   * in, at the price it filled at. Orders outside the loaded candles, or in
   * a gap, are left out.
   */
  function closedMarkers(orders, candles, interval) {
    const times = new Set();
    for (const c of candles) {
      if (!isWhitespace(c)) {
        times.add(c.time);
      }
    }
    const markers = [];
    for (const o of orders) {
      if (o.closetm === null || o.price === null) {
        continue;
      }
      const time = candleTime(o.closetm, interval);
      if (!times.has(time)) {
        continue;
      }
      markers.push({
        time: time,
        position: "atPriceMiddle",
        price: o.price,
        shape: "circle",
        color: o.side === "buy" ? BUY_COLOR : SELL_COLOR,
        id: o.id,
      });
    }
    markers.sort((a, b) => a.time - b.time || a.price - b.price);
    return markers;
  }

  /** The first time in candles (oldest first) at or after t, or null. */
  function firstTimeFrom(candles, t) {
    let lo = 0;
    let hi = candles.length;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (candles[mid].time < t) {
        lo = mid + 1;
      } else {
        hi = mid;
      }
    }
    return lo < candles.length ? candles[lo].time : null;
  }

  /**
   * Lines from each closed order's dot back to the candle it was opened
   * in, at the order's price. openTime is null when the order was opened
   * before the oldest loaded candle: the line runs to the chart's left
   * edge. An open time in a gap uses the first candle after the gap.
   */
  function openLines(orders, candles, interval) {
    const lines = [];
    const first = candles.length ? candles[0].time : null;
    const byId = new Map(orders.map((o) => [o.id, o]));
    for (const m of closedMarkers(orders, candles, interval)) {
      const o = byId.get(m.id);
      if (!o || o.opentm === null || o.opentm === undefined) {
        continue;
      }
      const start = candleTime(o.opentm, interval);
      if (start >= m.time) {
        continue; // opened in the same candle: nothing to draw
      }
      lines.push({
        id: o.id,
        price: m.price,
        color: m.color,
        closeTime: m.time,
        openTime: start < first ? null : firstTimeFrom(candles, start),
      });
    }
    return lines;
  }

  /**
   * Lines from each open order's dot on the price axis back to the candle
   * the order was created in, at the order's price. closeTime is null: the
   * line starts at the axis. openTime is null when the order was created
   * before the oldest loaded candle: the line runs to the chart's left
   * edge.
   */
  function createLines(orders, candles, interval) {
    const lines = [];
    if (!candles.length) {
      return lines;
    }
    const first = candles[0].time;
    for (const o of orders) {
      if (o.price === null || o.opentm === null || o.opentm === undefined) {
        continue;
      }
      const start = candleTime(o.opentm, interval);
      const openTime = start < first ? null : firstTimeFrom(candles, start);
      if (start >= first && openTime === null) {
        continue; // newer than the loaded candles
      }
      lines.push({
        id: o.id,
        price: o.price,
        color: o.side === "buy" ? BUY_COLOR : SELL_COLOR,
        closeTime: null,
        openTime: openTime,
      });
    }
    return lines;
  }

  /** The dot (as drawn by OpenOrderAxisDots) within radius of x, y. */
  function hitTestDots(dots, x, y, radius) {
    const r = radius === undefined ? 6 : radius;
    let best = null;
    let bestDist = Infinity;
    for (const d of dots) {
      const dist = Math.hypot(d.x - x, d.y - y);
      if (dist <= r && dist < bestDist) {
        best = d;
        bestDist = dist;
      }
    }
    return best;
  }

  /**
   * Fold a live candle into the series data (oldest first). Returns
   * "replace" (the forming candle changed), "append" (a new candle) or
   * null (older than the newest candle: ignore it).
   */
  function mergeCandle(data, candle) {
    const last = data.length ? data[data.length - 1] : null;
    if (last && candle.time < last.time) {
      return null;
    }
    if (last && candle.time === last.time) {
      data[data.length - 1] = candle;
      return "replace";
    }
    data.push(candle);
    return "append";
  }

  /** Older candles in front of data; items both have are kept once. */
  function mergeOlder(older, data) {
    const first = data.length ? data[0].time : Infinity;
    return older.filter((c) => c.time < first).concat(data);
  }

  /**
   * Newer candles (from a catch-up) replace data from their first time to
   * their last. Anything in data after that (e.g. a live candle that came
   * in while the catch-up was being fetched) is kept.
   */
  function mergeNewer(data, newer) {
    if (!newer.length) {
      return data;
    }
    const from = newer[0].time;
    const to = newer[newer.length - 1].time;
    return data
      .filter((c) => c.time < from)
      .concat(newer, data.filter((c) => c.time > to));
  }

  /**
   * A live candle more than one interval after the newest candle known to
   * be complete up to it: candles in between are missing.
   */
  function isJump(syncedTo, time, interval) {
    return syncedTo !== null && time > syncedTo + interval * 60;
  }

  /** Delay before the nth retry (0-based): 5s doubling to 2 minutes. */
  function retryDelay(attempt) {
    return Math.min(120000, 5000 * Math.pow(2, attempt));
  }

  /** How long ago, e.g. "just now", "12s ago", "3m 5s ago", "2h 4m ago". */
  function ago(ms) {
    const s = Math.max(0, Math.floor(ms / 1000));
    if (s < 1) {
      return "just now";
    }
    if (s < 60) {
      return s + "s ago";
    }
    if (s < 3600) {
      return Math.floor(s / 60) + "m " + (s % 60) + "s ago";
    }
    return Math.floor(s / 3600) + "h " + Math.floor((s % 3600) / 60) + "m ago";
  }

  /**
   * Whether the stream should be reopened: nothing received for 45s, or
   * the page's timer has just woken after more than 20s (the PC slept or
   * the browser paused the page) with nothing received for 20s. Hidden
   * tabs' timers can run only once a minute, but the server's pings still
   * arrive every 15s, so they don't count as asleep.
   */
  function streamStale(now, lastTick, lastMessage) {
    const quiet = now - lastMessage;
    const slept = lastTick !== null && now - lastTick > 20000;
    return quiet > 45000 || (slept && quiet > 20000);
  }

  function newestTime(data) {
    for (let i = data.length - 1; i >= 0; i--) {
      if (!isWhitespace(data[i])) {
        return data[i].time;
      }
    }
    return null;
  }

  function oldestTime(data) {
    return data.length ? data[0].time : null;
  }

  function problemText(problem) {
    return PROBLEM_TEXT[problem.code] || problem.message || problem.code;
  }

  function capitalise(s) {
    return s ? s.charAt(0).toUpperCase() + s.slice(1) : s;
  }

  function formatTime(seconds) {
    if (seconds === null || seconds === undefined) {
      return "";
    }
    return new Date(seconds * 1000).toLocaleString();
  }

  function formatNumber(n, decimals) {
    if (n === null || n === undefined) {
      return "";
    }
    return Number(n).toFixed(decimals);
  }

  /**
   * The page title: market and latest price, e.g.
   * "BTC/GBP 12,345.67 - KrakenUI". Without a price, just the market.
   */
  function pageTitle(market, price, decimals) {
    if (!market) {
      return "KrakenUI";
    }
    if (price === null || price === undefined) {
      return market + " - KrakenUI";
    }
    const text = Number(price).toLocaleString("en-US", {
      minimumFractionDigits: decimals,
      maximumFractionDigits: decimals,
    });
    return market + " " + text + " - KrakenUI";
  }

  /** The close of the newest real candle, or null. */
  function latestPrice(data) {
    for (let i = data.length - 1; i >= 0; i--) {
      if (!isWhitespace(data[i])) {
        return data[i].close;
      }
    }
    return null;
  }

  /** The tooltip's lines for an order: [{text, small}]. */
  function tooltipLines(order, pairDecimals, lotDecimals) {
    const type = order.ordertype.replace(/-/g, " ");
    let price = formatNumber(order.price, pairDecimals);
    if (order.price2 !== null && order.price2 !== undefined) {
      price += " / " + formatNumber(order.price2, pairDecimals);
    }
    const lines = [
      { text: capitalise(order.side) + " " + type, small: false },
      {
        text: (order.closetm ? "Average price " : "Price ") + price,
        small: false,
      },
      {
        text:
          "Volume " +
          formatNumber(order.volume, lotDecimals) +
          " (executed " +
          formatNumber(order.vol_exec, lotDecimals) +
          ")",
        small: false,
      },
      { text: "Status " + order.status, small: false },
    ];
    if (order.opentm) {
      lines.push({ text: "Opened " + formatTime(order.opentm), small: false });
    }
    if (order.closetm) {
      lines.push({ text: "Closed " + formatTime(order.closetm), small: false });
    }
    lines.push({ text: order.id, small: true });
    return lines;
  }

  /** The connection badge for our own stream and Kraken's feeds. */
  function badge(streamOpen, status) {
    if (!streamOpen) {
      return { text: "Offline", cls: "offline" };
    }
    const feeds = (status && status.feeds) || {};
    if (feeds.public === "live" && feeds.private === "live") {
      return { text: "Live", cls: "live" };
    }
    return { text: "Reconnecting…", cls: "reconnecting" };
  }

  const api = {
    BUY_COLOR,
    SELL_COLOR,
    INTERVAL_LABELS,
    PERMISSIONS,
    badge,
    candleTime,
    closedMarkers,
    createLines,
    openLines,
    hitTestDots,
    isWhitespace,
    mergeCandle,
    mergeNewer,
    isJump,
    retryDelay,
    ago,
    streamStale,
    mergeOlder,
    newestTime,
    oldestTime,
    latestPrice,
    pageTitle,
    problemText,
    tooltipLines,
  };
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  } else {
    root.KrakenLogic = api;
  }
})(this);
