"use strict";

const L = KrakenLogic;
const $ = (id) => document.getElementById(id);

const state = {
  config: null,
  pairs: [],
  pairInfo: null,
  pair: null,
  interval: null,
  data: [], // candles and whitespace items, oldest first
  moreBefore: false,
  closed: new Map(), // id -> closed order
  open: [],
  status: null,
  stream: null,
  streamOpen: false,
  needCatchUp: false,
  abort: null,
  loadingOlder: false,
  axisHover: null,
  markerHover: null,
  // the newest candle time up to which the data is known to be complete
  syncedTo: null,
  catchUp: { gen: 0, running: false, again: false, attempt: 0, timer: null },
  lastMessageAt: null, // Date.now() of the last stream event
  lastTick: null, // Date.now() of the last watchdog tick
  load: { attempt: 0, timer: null }, // retrying a chart load that failed
};

let chart = null;
let series = null;
let markers = null;
let axisDots = null;
let openLines = null; // closed orders: back to when they were opened
let createLines = null; // open orders: back to when they were created

const SHOW_OPEN_TIME_KEY = "krakenui.showOpenTime";
const SHOW_CREATE_TIME_KEY = "krakenui.showCreateTime";

class HttpError extends Error {
  constructor(status, body) {
    super((body && body.error) || "HTTP " + status);
    this.status = status;
    this.body = body;
  }
}

async function getJSON(url, signal) {
  const resp = await fetch(url, { signal: signal });
  const body = await resp.json().catch(() => null);
  if (!resp.ok) {
    throw new HttpError(resp.status, body);
  }
  return body;
}

function setMessage(text) {
  $("message").textContent = text || "";
}

// chart

function pad(n) {
  return String(n).padStart(2, "0");
}

function tickMark(time, type) {
  const d = new Date(time * 1000);
  switch (type) {
    case 0:
      return String(d.getFullYear());
    case 1:
      return d.toLocaleString(undefined, { month: "short" });
    case 2:
      return String(d.getDate());
    case 4:
      return pad(d.getHours()) + ":" + pad(d.getMinutes()) + ":" + pad(d.getSeconds());
    default:
      return pad(d.getHours()) + ":" + pad(d.getMinutes());
  }
}

function createChart() {
  const LC = LightweightCharts;
  chart = LC.createChart($("chart"), {
    autoSize: true,
    layout: {
      background: { color: "#131722" },
      textColor: "#d1d4dc",
      // the logo adds an inline style, which the page's CSP blocks; the
      // attribution is a link in the top bar instead
      attributionLogo: false,
    },
    grid: {
      vertLines: { color: "#1f2430" },
      horzLines: { color: "#1f2430" },
    },
    rightPriceScale: { borderColor: "#2a2e39" },
    timeScale: {
      borderColor: "#2a2e39",
      timeVisible: true,
      secondsVisible: false,
      tickMarkFormatter: tickMark,
    },
    crosshair: { mode: LC.CrosshairMode.Normal },
    localization: {
      timeFormatter: (time) => new Date(time * 1000).toLocaleString(),
    },
  });
  // muted candles, so the bright order dots stand out on either colour
  series = chart.addSeries(LC.CandlestickSeries, {
    upColor: "#3d7f78",
    downColor: "#8c4a50",
    borderUpColor: "#4f9c93",
    borderDownColor: "#a85a61",
    wickUpColor: "#4f9c93",
    wickDownColor: "#a85a61",
  });
  openLines = new OrderTimeLines();
  series.attachPrimitive(openLines);
  createLines = new OrderTimeLines();
  series.attachPrimitive(createLines);
  markers = LC.createSeriesMarkers(series, [], { zOrder: "aboveSeries" });
  axisDots = new OpenOrderAxisDots();
  series.attachPrimitive(axisDots);

  chart.subscribeCrosshairMove(onCrosshairMove);
  chart.timeScale().subscribeVisibleLogicalRangeChange(onRangeChange);
  $("chart").addEventListener("mousemove", onMouseMove);
  $("chart").addEventListener("mouseleave", () => {
    state.axisHover = null;
    state.markerHover = null;
    hideTooltip();
  });
}

function renderMarkers() {
  const closed = [...state.closed.values()];
  markers.setMarkers(L.closedMarkers(closed, state.data, state.interval));
  openLines.setLines(L.openLines(closed, state.data, state.interval));
  createLines.setLines(L.createLines(state.open, state.data, state.interval));
}

/** A top-bar toggle that shows or hides lines, remembered in storage. */
function setupToggle(id, key, lines) {
  let on = false;
  try {
    on = localStorage.getItem(key) === "1";
  } catch {
    // storage unavailable: start with it off
  }
  $(id).checked = on;
  lines.setVisible(on);
  $(id).addEventListener("change", (e) => {
    lines.setVisible(e.target.checked);
    try {
      localStorage.setItem(key, e.target.checked ? "1" : "0");
    } catch {
      // storage unavailable: the choice lasts until the page is reloaded
    }
  });
}

function applyPriceFormat() {
  const decimals = state.pairInfo ? state.pairInfo.pair_decimals : 2;
  series.applyOptions({
    priceFormat: {
      type: "price",
      precision: decimals,
      minMove: Math.pow(10, -decimals),
    },
  });
}

// tooltips

function showTooltip(order, x, y) {
  const tip = $("tooltip");
  tip.replaceChildren();
  const info = state.pairInfo || { pair_decimals: 2, lot_decimals: 8 };
  for (const line of L.tooltipLines(order, info.pair_decimals, info.lot_decimals)) {
    const div = document.createElement("div");
    div.textContent = line.text;
    if (line.small) {
      div.className = "small";
    }
    tip.appendChild(div);
  }
  tip.hidden = false;
  const box = $("chart").getBoundingClientRect();
  const width = tip.offsetWidth;
  const height = tip.offsetHeight;
  let left = x + 16;
  if (left + width > box.width) {
    left = x - width - 16;
  }
  const top = Math.max(0, Math.min(y + 16, box.height - height));
  tip.style.left = Math.max(0, left) + "px";
  tip.style.top = top + "px";
}

function hideTooltip() {
  $("tooltip").hidden = true;
}

function onCrosshairMove(param) {
  const id =
    (param.hoveredInfo && param.hoveredInfo.objectId) || param.hoveredObjectId;
  const order = id ? state.closed.get(id) : null;
  state.markerHover = order && param.point ? order : null;
  if (state.axisHover) {
    return;
  }
  if (state.markerHover) {
    showTooltip(state.markerHover, param.point.x, param.point.y);
  } else {
    hideTooltip();
  }
}

function onMouseMove(event) {
  const box = $("chart").getBoundingClientRect();
  const axisWidth = chart.priceScale("right").width();
  const axisLeft = box.width - axisWidth;
  const x = event.clientX - box.left;
  const y = event.clientY - box.top;
  const hit = x >= axisLeft ? L.hitTestDots(axisDots.dots(), x - axisLeft, y) : null;
  state.axisHover = hit ? hit.order : null;
  if (hit) {
    showTooltip(hit.order, axisLeft - 8, y);
  } else if (!state.markerHover) {
    hideTooltip();
  }
}

// status and problems

function applyStatus(status) {
  state.status = status;
  const b = L.badge(state.streamOpen, status);
  $("badge").textContent = b.text;
  $("badge").className = "badge " + b.cls;
  $("backfill").hidden = !status.backfilling;
  $("ratelimit").hidden = !status.rate_limited;
  if (status.problems && status.problems.length) {
    showProblems(status.problems);
  }
}

function showProblems(problems) {
  closeStream();
  if (state.abort) {
    state.abort.abort();
  }
  hideTooltip();
  $("chart").hidden = true;
  const list = $("problem-list");
  list.replaceChildren();
  for (const p of problems) {
    const li = document.createElement("li");
    li.textContent = L.problemText(p);
    list.appendChild(li);
  }
  $("problems").hidden = false;
}

function hideProblems() {
  $("problems").hidden = true;
  $("chart").hidden = false;
}

async function recheck() {
  $("recheck").disabled = true;
  $("recheck-note").textContent = "Checking…";
  try {
    const status = await getJSON("/api/status?recheck=1");
    if (status.ok) {
      $("recheck-note").textContent = "";
      hideProblems();
      await start();
    } else {
      showProblems(status.problems);
      $("recheck-note").textContent = "Still not working. Checks are limited to one every 10 seconds.";
    }
  } catch (e) {
    $("recheck-note").textContent = "Cannot reach the krakenui server: " + e.message;
  } finally {
    $("recheck").disabled = false;
  }
}

// loading

function handleError(e) {
  if (e.name === "AbortError") {
    return;
  }
  if (e instanceof HttpError && e.status === 503 && e.body) {
    showProblems(e.body.problems || []);
    return;
  }
  setMessage(e.message);
}

async function loadChart() {
  clearTimeout(state.load.timer);
  state.load.timer = null;
  closeStream();
  if (state.abort) {
    state.abort.abort();
  }
  const abort = new AbortController();
  state.abort = abort;
  state.closed = new Map();
  state.open = [];
  state.data = [];
  resetCatchUp();
  hideTooltip();
  setMessage("Loading…");
  applyPriceFormat();
  try {
    const q = "pair=" + encodeURIComponent(state.pair) + "&interval=" + state.interval;
    const c = await getJSON("/api/candles?" + q, abort.signal);
    state.data = c.candles;
    state.moreBefore = c.more_before;
    state.syncedTo = L.newestTime(state.data);
    series.setData(state.data);
    updateTitle();
    markers.setMarkers([]);
    axisDots.setOrders([]);
    const first = L.oldestTime(state.data);
    if (first !== null) {
      const o = await getJSON(
        "/api/orders?pair=" + encodeURIComponent(state.pair) + "&since=" + first,
        abort.signal,
      );
      applyOrders(o.open, o.closed);
      $("backfill").hidden = !o.backfilling;
    }
    chart.timeScale().scrollToRealTime();
    setMessage(state.data.length ? "" : "No candles for this pair yet.");
    openStream();
    state.load.attempt = 0;
    if (!c.synced) {
      retryCatchUp(); // Kraken couldn't be asked: the newest may be missing
    }
  } catch (e) {
    if (e.name === "AbortError" || abort !== state.abort) {
      return;
    }
    if (e instanceof HttpError && e.status === 503) {
      handleError(e);
      return;
    }
    // e.g. Kraken is rate limiting us and nothing is stored yet: try again
    const delay = L.retryDelay(state.load.attempt++);
    const why =
      e instanceof HttpError
        ? "Kraken is busy or can't be reached"
        : "the krakenui server can't be reached";
    setMessage(
      "Cannot load the chart yet (" +
        why +
        "): trying again in " +
        Math.round(delay / 1000) +
        "s\u2026",
    );
    state.load.timer = setTimeout(loadChart, delay);
  }
}

function applyOrders(open, closed) {
  if (open) {
    state.open = open;
    axisDots.setOrders(open);
  }
  for (const o of closed || []) {
    state.closed.set(o.id, o);
  }
  renderMarkers();
}

// Catching up: fetch everything from the newest candle known to be
// complete, and the orders since then. One at a time; a request while one
// runs makes it run again afterwards. When Kraken can't be asked (e.g. it
// is rate limiting us), retry with back-off until it works.

function resetCatchUp() {
  const cu = state.catchUp;
  clearTimeout(cu.timer);
  state.catchUp = { gen: cu.gen + 1, running: false, again: false, attempt: 0, timer: null };
  state.syncedTo = null;
}

function retryCatchUp() {
  const cu = state.catchUp;
  clearTimeout(cu.timer);
  const delay = L.retryDelay(cu.attempt++);
  setMessage(
    "Filling in missing candles: Kraken is busy, trying again in " +
      Math.round(delay / 1000) +
      "s\u2026",
  );
  cu.timer = setTimeout(() => {
    cu.timer = null;
    catchUp();
  }, delay);
}

/** Catch up now, unless a retry is already waiting out a back-off. */
function requestCatchUp() {
  if (state.catchUp.timer === null) {
    catchUp();
  }
}

function keepView(update) {
  const timeScale = chart.timeScale();
  const atRealTime = timeScale.scrollPosition() < 1;
  const range = timeScale.getVisibleLogicalRange();
  update();
  if (atRealTime) {
    timeScale.scrollToRealTime();
  } else if (range) {
    timeScale.setVisibleLogicalRange(range);
  }
}

async function catchUp() {
  const cu = state.catchUp;
  if (cu.running) {
    cu.again = true;
    return;
  }
  clearTimeout(cu.timer);
  cu.timer = null;
  const from = state.syncedTo === null ? L.newestTime(state.data) : state.syncedTo;
  if (from === null) {
    loadChart();
    return;
  }
  cu.running = true;
  const gen = cu.gen;
  const abort = state.abort;
  const q = "pair=" + encodeURIComponent(state.pair);
  let ok = false;
  try {
    const c = await getJSON(
      "/api/candles?" + q + "&interval=" + state.interval + "&after=" + from,
      abort.signal,
    );
    if (gen !== state.catchUp.gen) {
      return;
    }
    keepView(() => {
      state.data = L.mergeNewer(state.data, c.candles);
      series.setData(state.data);
    });
    updateTitle();
    const since = from - state.interval * 60;
    const o = await getJSON("/api/orders?" + q + "&since=" + since, abort.signal);
    if (gen !== state.catchUp.gen) {
      return;
    }
    applyOrders(o.open, o.closed);
    if (c.synced) {
      const newest = L.newestTime(c.candles);
      if (newest !== null) {
        state.syncedTo = Math.max(from, newest);
      }
      ok = true;
    }
  } catch (e) {
    if (e.name === "AbortError" || gen !== state.catchUp.gen) {
      return;
    }
    if (e instanceof HttpError && e.status === 503) {
      handleError(e);
      return;
    }
    // Kraken failed with nothing stored (502), or our server is down
  } finally {
    if (gen === state.catchUp.gen) {
      cu.running = false;
      if (ok) {
        cu.attempt = 0;
        setMessage("");
      }
      const again = cu.again;
      cu.again = false;
      if (!ok) {
        if ($("problems").hidden) {
          retryCatchUp(); // this covers any request made meanwhile
        }
      } else if (again) {
        catchUp();
      }
    }
  }
}

async function loadOlder() {
  const oldest = L.oldestTime(state.data);
  if (oldest === null || state.loadingOlder) {
    return;
  }
  state.loadingOlder = true;
  const abort = state.abort;
  const q = "pair=" + encodeURIComponent(state.pair);
  try {
    const c = await getJSON(
      "/api/candles?" + q + "&interval=" + state.interval + "&before=" + oldest,
      abort.signal,
    );
    const since = L.oldestTime(c.candles);
    let closed = [];
    if (since !== null) {
      const o = await getJSON(
        "/api/orders?" + q + "&since=" + since + "&until=" + oldest,
        abort.signal,
      );
      closed = o.closed;
    }
    const before = state.data.length;
    state.data = L.mergeOlder(c.candles, state.data);
    state.moreBefore = c.more_before;
    const added = state.data.length - before;
    const range = chart.timeScale().getVisibleLogicalRange();
    series.setData(state.data);
    if (range && added) {
      chart.timeScale().setVisibleLogicalRange({
        from: range.from + added,
        to: range.to + added,
      });
    }
    applyOrders(null, closed);
  } catch (e) {
    handleError(e);
  } finally {
    state.loadingOlder = false;
  }
}

function onRangeChange(range) {
  if (range && range.from < 20 && state.moreBefore && !state.loadingOlder) {
    loadOlder();
  }
}

// live updates

function openStream() {
  closeStream();
  const url =
    "/api/stream?pair=" + encodeURIComponent(state.pair) + "&interval=" + state.interval;
  const es = new EventSource(url);
  state.stream = es;
  es.onopen = () => {
    state.streamOpen = true;
    state.lastMessageAt = Date.now();
    if (state.status) {
      applyStatus(state.status);
    }
    if (state.needCatchUp) {
      requestCatchUp();
    }
    state.needCatchUp = true; // for the next time it opens
  };
  es.onerror = () => {
    state.streamOpen = false;
    if (state.status) {
      applyStatus(state.status);
    }
    if (es.readyState === EventSource.CLOSED && state.stream === es) {
      // the server refused the stream (e.g. 503): find out why
      state.stream = null;
      getJSON("/api/status")
        .then((status) => {
          if (status.ok) {
            setTimeout(() => {
              if (!state.stream) {
                openStream();
              }
            }, 5000);
          } else {
            showProblems(status.problems);
          }
        })
        .catch(() => setTimeout(openStream, 5000));
    }
  };
  const on = (event, handler) =>
    es.addEventListener(event, (e) => {
      gotMessage();
      handler(JSON.parse(e.data));
    });
  on("candle", (candle) => {
    const jump = L.isJump(state.syncedTo, candle.time, state.interval);
    const action = L.mergeCandle(state.data, candle);
    if (action) {
      series.update(candle);
      updateTitle();
    }
    if (action === "append") {
      renderMarkers(); // orders that closed in the new candle
    }
    if (jump) {
      requestCatchUp(); // candles are missing between the last one and this
    } else if (action && state.syncedTo !== null) {
      state.syncedTo = Math.max(state.syncedTo, candle.time);
    }
  });
  on("orders", (d) => applyOrders(d.open, d.closed));
  on("status", applyStatus);
  on("ping", () => {});
}

function gotMessage() {
  const now = Date.now();
  if (state.lastMessageAt !== null && now - state.lastMessageAt > 45000) {
    requestCatchUp(); // the stream was silent for a while: something was missed
  }
  state.lastMessageAt = now;
  showLastMessage(now);
}

function reopenStream() {
  openStream();
  state.needCatchUp = true; // catch up once it's open
  state.lastMessageAt = Date.now(); // give it time to open
}

function showLastMessage(now) {
  const el = $("last-message");
  if (!state.stream || state.lastMessageAt === null) {
    el.textContent = "";
    return;
  }
  const quiet = now - state.lastMessageAt;
  el.textContent = "last message " + L.ago(quiet);
  el.classList.toggle("stale", quiet > 30000);
}

// Every second: update the "last message" note, and reopen the stream if
// it has gone quiet or the PC has just woken from sleep.
function tick() {
  const now = Date.now();
  if (
    state.stream &&
    state.lastMessageAt !== null &&
    L.streamStale(now, state.lastTick, state.lastMessageAt)
  ) {
    reopenStream();
  }
  state.lastTick = now;
  showLastMessage(now);
}

function closeStream() {
  if (state.stream) {
    state.stream.close();
    state.stream = null;
  }
  state.streamOpen = false;
  state.needCatchUp = false;
  state.lastMessageAt = null;
}

// The stream stays open on hidden tabs, so the title keeps showing the
// latest price.

function updateTitle() {
  const info = state.pairInfo;
  const market = info ? info.symbol || info.wsname : state.pair;
  const decimals = info ? info.pair_decimals : 2;
  document.title = L.pageTitle(market, L.latestPrice(state.data), decimals);
}

// pair and interval

function fillSelectors() {
  const pairSel = $("pair");
  pairSel.replaceChildren();
  const groups = [
    ["With orders", state.pairs.filter((p) => p.has_orders)],
    ["All pairs", state.pairs.filter((p) => !p.has_orders)],
  ];
  for (const [label, pairs] of groups) {
    if (!pairs.length) {
      continue;
    }
    const group = document.createElement("optgroup");
    group.label = label;
    for (const p of pairs) {
      const opt = document.createElement("option");
      opt.value = p.altname;
      opt.textContent = p.wsname;
      group.appendChild(opt);
    }
    pairSel.appendChild(group);
  }
  pairSel.value = state.pair;

  const intSel = $("interval");
  intSel.replaceChildren();
  for (const i of state.config.intervals) {
    const opt = document.createElement("option");
    opt.value = String(i);
    opt.textContent = L.INTERVAL_LABELS[i] || i + "m";
    intSel.appendChild(opt);
  }
  intSel.value = String(state.interval);
}

function choose(pair, interval) {
  state.pair = pair;
  state.interval = interval;
  state.pairInfo = state.pairs.find((p) => p.altname === pair) || null;
  const url = new URL(location.href);
  url.searchParams.set("pair", pair);
  url.searchParams.set("interval", String(interval));
  history.replaceState(null, "", url);
  state.load.attempt = 0;
  state.data = [];
  updateTitle();
  loadChart();
}

async function start() {
  const [config, pairs] = await Promise.all([
    getJSON("/api/config"),
    getJSON("/api/pairs"),
  ]);
  state.config = config;
  state.pairs = pairs;
  const params = new URLSearchParams(location.search);
  let pair = params.get("pair") || config.default_pair;
  if (!pairs.some((p) => p.altname === pair)) {
    pair = pairs.some((p) => p.altname === config.default_pair)
      ? config.default_pair
      : (pairs[0] || {}).altname;
  }
  let interval = Number(params.get("interval")) || config.default_interval;
  if (!config.intervals.includes(interval)) {
    interval = config.default_interval;
  }
  state.pair = pair;
  state.interval = interval;
  fillSelectors();
  if (!pair) {
    setMessage("No pairs available from Kraken yet.");
    return;
  }
  choose(pair, interval);
}

async function init() {
  for (const p of L.PERMISSIONS) {
    const li = document.createElement("li");
    li.textContent = p;
    $("permission-list").appendChild(li);
  }
  $("recheck").addEventListener("click", recheck);
  $("pair").addEventListener("change", (e) => choose(e.target.value, state.interval));
  $("interval").addEventListener("change", (e) =>
    choose(state.pair, Number(e.target.value)),
  );
  createChart();
  setInterval(tick, 1000);
  setupToggle("show-open-time", SHOW_OPEN_TIME_KEY, openLines);
  setupToggle("show-create-time", SHOW_CREATE_TIME_KEY, createLines);
  try {
    const status = await getJSON("/api/status");
    state.status = status;
    if (!status.ok) {
      showProblems(status.problems);
      return;
    }
    await start();
  } catch (e) {
    setMessage("Cannot reach the krakenui server: " + e.message);
  }
}

init();
