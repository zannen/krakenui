"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const L = require("../../app/static/logic.js");

const T0 = 1766700000; // 22:00 UTC

function order(fields) {
  return Object.assign(
    {
      id: "O1",
      side: "buy",
      ordertype: "limit",
      price: 100,
      price2: null,
      volume: 1,
      vol_exec: 1,
      status: "closed",
      opentm: T0 - 60,
      closetm: T0 + 90.5,
    },
    fields,
  );
}

test("candleTime snaps to the candle start", () => {
  assert.equal(L.candleTime(T0 + 90.5, 1), T0 + 60);
  assert.equal(L.candleTime(T0 + 3599, 60), T0);
  assert.equal(L.candleTime(T0, 60), T0);
});

test("closedMarkers puts a dot at the fill price on its candle", () => {
  const candles = [{ time: T0, open: 1 }, { time: T0 + 60, open: 1 }];
  const markers = L.closedMarkers(
    [order({}), order({ id: "O2", side: "sell", price: 99, closetm: T0 + 1 })],
    candles,
    1,
  );
  assert.deepEqual(markers, [
    {
      time: T0,
      position: "atPriceMiddle",
      price: 99,
      shape: "circle",
      color: L.SELL_COLOR,
      id: "O2",
    },
    {
      time: T0 + 60,
      position: "atPriceMiddle",
      price: 100,
      shape: "circle",
      color: L.BUY_COLOR,
      id: "O1",
    },
  ]);
});

test("closedMarkers drops orders outside the candles or in a gap", () => {
  const candles = [{ time: T0, open: 1 }, { time: T0 + 60 }];
  const markers = L.closedMarkers(
    [order({ closetm: T0 + 61 }), order({ closetm: T0 - 1 })],
    candles,
    1,
  );
  assert.deepEqual(markers, []);
});

test("closedMarkers gives several orders in one candle a dot each", () => {
  const candles = [{ time: T0, open: 1 }];
  const markers = L.closedMarkers(
    [
      order({ id: "A", closetm: T0 + 1, price: 5 }),
      order({ id: "B", closetm: T0 + 2, price: 6 }),
    ],
    candles,
    1,
  );
  assert.deepEqual(
    markers.map((m) => [m.id, m.price]),
    [
      ["A", 5],
      ["B", 6],
    ],
  );
});

test("hitTestDots finds the nearest dot within 6px", () => {
  const dots = [
    { x: 4, y: 100, order: "a" },
    { x: 4, y: 108, order: "b" },
  ];
  assert.equal(L.hitTestDots(dots, 5, 103).order, "a");
  assert.equal(L.hitTestDots(dots, 5, 106).order, "b");
  assert.equal(L.hitTestDots(dots, 4, 120), null);
  assert.equal(L.hitTestDots(dots, 20, 100), null);
  assert.equal(L.hitTestDots([], 0, 0), null);
});

test("mergeCandle replaces, appends or ignores", () => {
  const data = [{ time: T0, close: 1 }];
  assert.equal(L.mergeCandle(data, { time: T0, close: 2 }), "replace");
  assert.deepEqual(data, [{ time: T0, close: 2 }]);
  assert.equal(L.mergeCandle(data, { time: T0 + 60, close: 3 }), "append");
  assert.equal(data.length, 2);
  assert.equal(L.mergeCandle(data, { time: T0, close: 9 }), null);
  assert.equal(data[0].close, 2);
  assert.equal(L.mergeCandle([], { time: T0 }), "append");
});

test("mergeOlder and mergeNewer keep each time once", () => {
  const data = [{ time: 120 }, { time: 180 }];
  assert.deepEqual(
    L.mergeOlder([{ time: 0 }, { time: 60 }, { time: 120 }], data).map(
      (c) => c.time,
    ),
    [0, 60, 120, 180],
  );
  const newer = [{ time: 180, close: 2 }, { time: 240 }];
  const merged = L.mergeNewer(data, newer);
  assert.deepEqual(
    merged.map((c) => c.time),
    [120, 180, 240],
  );
  assert.equal(merged[1].close, 2);
  assert.equal(L.mergeNewer(data, []), data);
});

test("newestTime skips whitespace items", () => {
  assert.equal(L.newestTime([{ time: 1, open: 1 }, { time: 2 }]), 1);
  assert.equal(L.newestTime([]), null);
  assert.equal(L.oldestTime([{ time: 5 }]), 5);
});

test("problemText maps codes to panel text", () => {
  const text = L.problemText({ code: "missing_websocket_permission" });
  assert.match(text, /WebSocket permission/);
  assert.match(text, /Settings → API/);
  for (const code of [
    "missing_open_orders_permission",
    "missing_closed_orders_permission",
    "invalid_key",
    "kraken_unreachable",
    "kraken_error",
  ]) {
    assert.notEqual(L.problemText({ code }), code);
  }
  assert.equal(L.problemText({ code: "new_code", message: "msg" }), "msg");
});

test("tooltipLines describes an order", () => {
  const lines = L.tooltipLines(
    order({ ordertype: "stop-loss-limit", price2: 98, side: "sell" }),
    1,
    4,
  );
  assert.equal(lines[0].text, "Sell stop loss limit");
  assert.equal(lines[1].text, "Average price 100.0 / 98.0");
  assert.equal(lines[2].text, "Volume 1.0000 (executed 1.0000)");
  assert.equal(lines[lines.length - 1].text, "O1");
  assert.equal(lines[lines.length - 1].small, true);
  const open = L.tooltipLines(order({ closetm: null, status: "open" }), 2, 2);
  assert.equal(open[1].text, "Price 100.00");
  assert.ok(!open.some((l) => l.text.startsWith("Closed")));
});

test("badge", () => {
  const live = { feeds: { public: "live", private: "live" } };
  assert.equal(L.badge(false, live).text, "Offline");
  assert.equal(L.badge(true, live).text, "Live");
  const down = { feeds: { public: "reconnecting", private: "live" } };
  assert.equal(L.badge(true, down).cls, "reconnecting");
});

test("openLines runs from the dot back to the open candle", () => {
  const candles = [0, 60, 120, 180].map((t) => ({ time: T0 + t, open: 1 }));
  const lines = L.openLines(
    [order({ opentm: T0 + 70, closetm: T0 + 190, price: 101 })],
    candles,
    1,
  );
  assert.deepEqual(lines, [
    {
      id: "O1",
      price: 101,
      color: L.BUY_COLOR,
      closeTime: T0 + 180,
      openTime: T0 + 60,
    },
  ]);
});

test("openLines clips to the left edge when opened before the data", () => {
  const candles = [{ time: T0, open: 1 }, { time: T0 + 60, open: 1 }];
  const [line] = L.openLines(
    [order({ opentm: T0 - 3600, closetm: T0 + 61 })],
    candles,
    1,
  );
  assert.equal(line.openTime, null);
});

test("openLines uses the first candle after a gap", () => {
  const candles = [
    { time: T0, open: 1 },
    { time: T0 + 60 }, // whitespace: the gap starts
    { time: T0 + 600, open: 1 },
    { time: T0 + 660, open: 1 },
  ];
  const [line] = L.openLines(
    [order({ opentm: T0 + 300, closetm: T0 + 670 })],
    candles,
    1,
  );
  assert.equal(line.openTime, T0 + 600);
});

test("openLines skips orders opened in their closing candle or with no open time", () => {
  const candles = [{ time: T0, open: 1 }];
  const orders = [
    order({ opentm: T0 + 5, closetm: T0 + 50 }),
    order({ id: "O2", opentm: null, closetm: T0 + 50 }),
  ];
  assert.deepEqual(L.openLines(orders, candles, 1), []);
});

test("createLines runs from the axis back to the create candle", () => {
  const candles = [0, 60, 120].map((t) => ({ time: T0 + t, open: 1 }));
  const open = order({ status: "open", closetm: null, opentm: T0 + 65, side: "sell" });
  assert.deepEqual(L.createLines([open], candles, 1), [
    {
      id: "O1",
      price: 100,
      color: L.SELL_COLOR,
      closeTime: null,
      openTime: T0 + 60,
    },
  ]);
});

test("createLines clips, skips and handles gaps", () => {
  const candles = [
    { time: T0, open: 1 },
    { time: T0 + 60 },
    { time: T0 + 600, open: 1 },
  ];
  const lines = L.createLines(
    [
      order({ id: "old", closetm: null, opentm: T0 - 3600 }),
      order({ id: "gap", closetm: null, opentm: T0 + 300 }),
      order({ id: "new", closetm: null, opentm: T0 + 900 }),
      order({ id: "none", closetm: null, opentm: null }),
      order({ id: "market", closetm: null, price: null }),
    ],
    candles,
    1,
  );
  assert.deepEqual(
    lines.map((l) => [l.id, l.openTime]),
    [
      ["old", null],
      ["gap", T0 + 600],
    ],
  );
  assert.deepEqual(L.createLines([order({})], [], 1), []);
});

test("pageTitle shows market and latest price", () => {
  assert.equal(L.pageTitle("BTC/GBP", 12345.67, 2), "BTC/GBP 12,345.67 - KrakenUI");
  assert.equal(L.pageTitle("BTC/USD", 64000, 1), "BTC/USD 64,000.0 - KrakenUI");
  assert.equal(L.pageTitle("DOGE/USD", 0.1234567, 7), "DOGE/USD 0.1234567 - KrakenUI");
  assert.equal(L.pageTitle("BTC/GBP", null, 2), "BTC/GBP - KrakenUI");
  assert.equal(L.pageTitle(null, null, 2), "KrakenUI");
});

test("latestPrice is the newest real candle's close", () => {
  assert.equal(L.latestPrice([{ time: 1, open: 1, close: 5 }, { time: 2 }]), 5);
  assert.equal(L.latestPrice([]), null);
});

test("mergeNewer keeps live candles newer than the catch-up", () => {
  const data = [{ time: 0 }, { time: 60 }, { time: 600, close: 9 }];
  const merged = L.mergeNewer(data, [{ time: 60 }, { time: 120 }, { time: 180 }]);
  assert.deepEqual(
    merged.map((c) => c.time),
    [0, 60, 120, 180, 600],
  );
  assert.equal(merged[4].close, 9);
});

test("isJump spots missing candles", () => {
  assert.equal(L.isJump(T0, T0 + 60, 1), false);
  assert.equal(L.isJump(T0, T0, 1), false);
  assert.equal(L.isJump(T0, T0 + 120, 1), true);
  assert.equal(L.isJump(T0, T0 + 3600, 60), false);
  assert.equal(L.isJump(null, T0, 1), false);
});

test("retryDelay doubles to 2 minutes", () => {
  assert.deepEqual(
    [0, 1, 2, 3, 4, 5, 9].map(L.retryDelay),
    [5000, 10000, 20000, 40000, 80000, 120000, 120000],
  );
});

test("ago", () => {
  assert.equal(L.ago(200), "just now");
  assert.equal(L.ago(12500), "12s ago");
  assert.equal(L.ago(185000), "3m 5s ago");
  assert.equal(L.ago(7440000), "2h 4m ago");
  assert.equal(L.ago(-5), "just now");
});

test("streamStale after silence or sleep", () => {
  const now = 1e9;
  // silent for over 45s
  assert.equal(L.streamStale(now, now - 1000, now - 46000), true);
  // timer slept 10 minutes, nothing since: the PC was asleep
  assert.equal(L.streamStale(now, now - 600000, now - 600000), true);
  // hidden tab: timer ran a minute late, but pings kept arriving
  assert.equal(L.streamStale(now, now - 60000, now - 10000), false);
  // all well
  assert.equal(L.streamStale(now, now - 1000, now - 5000), false);
});
