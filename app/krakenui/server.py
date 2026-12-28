"""The web server: static files, the JSON API and the SSE stream."""

import json
import logging
import os
import queue
import socket
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .config import INTERVALS
from .errors import APIError, UnreachableError
from .keycheck import describe
from .runtime import App

log = logging.getLogger("krakenui.server")

PING_SECONDS = 15
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'",
}
# static/ sits next to this package
STATIC_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "static"
)
STATIC_FILES = {
    "/": "index.html",
    "/app.css": "app.css",
    "/app.js": "app.js",
    "/logic.js": "logic.js",
    "/axis-dots.js": "axis-dots.js",
    "/open-lines.js": "open-lines.js",
    "/vendor/lightweight-charts.standalone.production.js": (
        "vendor/lightweight-charts.standalone.production.js"
    ),
}
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
}


def load_static(static_dir: str = STATIC_DIR) -> dict:
    """URL path -> (content type, bytes), read once at startup."""
    files = {}
    for url, name in STATIC_FILES.items():
        with open(os.path.join(static_dir, name), "rb") as f:
            files[url] = (CONTENT_TYPES[os.path.splitext(name)[1]], f.read())
    return files


class BadRequest(Exception):
    """A missing or invalid query parameter: answered with 400."""


class RequestHandler(BaseHTTPRequestHandler):
    """serve() makes a subclass that sets app, static and allowed_hosts."""

    app: App
    static: dict
    allowed_hosts: frozenset[str]
    params: dict[str, list[str]] = {}

    ROUTES = {
        "/api/status": "_status",
        "/api/config": "_config",
        "/api/pairs": "_pairs",
        "/api/candles": "_candles",
        "/api/orders": "_orders",
        "/api/stream": "_stream",
    }
    # these need a working API key
    DATA_ROUTES = ("/api/candles", "/api/orders", "/api/stream")

    def do_GET(self):  # pylint: disable=invalid-name
        path, _, query = self.path.partition("?")
        self.params = urllib.parse.parse_qs(query)
        # DNS rebinding: a page on another site, resolving to 127.0.0.1,
        # must not read your orders
        if self.headers.get("Host", "") not in self.allowed_hosts:
            self._json(403, {"error": "bad Host header"})
            return
        if path in self.static:
            self._send(200, *self.static[path])
            return
        handler = self.ROUTES.get(path)
        if handler is None:
            self._json(404, {"error": "not found"})
            return
        if path in self.DATA_ROUTES and self.app.problems:
            self._json(
                503,
                {
                    "error": "the API key check is failing",
                    "problems": describe(self.app.problems),
                },
            )
            return
        try:
            getattr(self, handler)()
        except BadRequest as e:
            self._json(400, {"error": str(e)})

    def _send(self, code, ctype, body, headers=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in {**SECURITY_HEADERS, **(headers or {})}.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code, obj):
        body = json.dumps(obj, separators=(",", ":")).encode()
        self._send(code, "application/json", body)

    # parameters

    def _param(self, name, kind=str, required=True):
        values = self.params.get(name)
        if not values or values[0] == "":
            if required:
                raise BadRequest(f"{name} is required")
            return None
        try:
            return kind(values[0])
        except ValueError as e:
            raise BadRequest(f"bad {name}") from e

    def _pair(self):
        info = self.app.client.pair(self._param("pair"))
        if info is None or not info.ws_symbol:
            raise BadRequest("unknown pair")
        return info.pair_id

    def _interval(self):
        interval = self._param("interval", int)
        if interval not in INTERVALS:
            raise BadRequest("unknown interval")
        return interval

    # routes

    def _status(self):
        if self._param("recheck", required=False) == "1":
            self.app.recheck()
        status = self.app.status()
        self._json(200, {"ok": not status["problems"], **status})

    def _config(self):
        cfg = self.app.cfg
        self._json(
            200,
            {
                "default_pair": cfg.default_pair,
                "default_interval": cfg.default_interval,
                "intervals": INTERVALS,
            },
        )

    def _pairs(self):
        self._json(200, self.app.pairs())

    def _candles(self):
        pair, interval = self._pair(), self._interval()
        try:
            data = self.app.candles(
                pair,
                interval,
                after=self._param("after", int, required=False),
                before=self._param("before", int, required=False),
            )
        except (APIError, UnreachableError) as e:
            self._json(502, {"error": str(e)})
            return
        self._json(200, data)

    def _orders(self):
        pair = self._pair()
        since = self._param("since", float)
        until = self._param("until", float, required=False)
        self._json(200, self.app.orders(pair, since, until))

    def _event(self, event, data):
        body = json.dumps(data, separators=(",", ":"))
        self.wfile.write(f"event: {event}\ndata: {body}\n\n".encode())
        self.wfile.flush()

    def _stream(self):
        pair, interval = self._pair(), self._interval()
        client = self.app.hub.subscribe(pair, interval)
        self.app.public.add_viewer(pair, interval)
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            for k, v in SECURITY_HEADERS.items():
                self.send_header(k, v)
            self.end_headers()
            self._event("status", self.app.status())
            self._event(
                "orders",
                {"open": self.app.private.open_for(pair), "closed": []},
            )
            while not client.dropped and not self.app.stopping.is_set():
                try:
                    self._event(*client.queue.get(timeout=PING_SECONDS))
                except queue.Empty:
                    # a real event, so the page's watchdog sees it
                    self._event("ping", {})
            self.close_connection = True
        except OSError:
            pass  # the browser went away
        finally:
            self.app.hub.unsubscribe(client)
            self.app.public.remove_viewer(pair, interval)

    def log_message(self, format, *args):  # pylint: disable=W0622
        log.debug("%s %s", self.address_string(), format % args)


def allowed_hosts(port: int) -> frozenset[str]:
    return frozenset(
        f"{h}:{port}" for h in ("127.0.0.1", "localhost", "[::1]")
    )


class ThreadingHTTPServer6(ThreadingHTTPServer):
    """For an IPv6 host such as ::1."""

    address_family = socket.AF_INET6


def make_server(
    app: App, static: dict, host: str, port: int
) -> ThreadingHTTPServer:
    class Handler(RequestHandler):
        """This server's handler, with its app and files."""

    Handler.app = app
    Handler.static = static
    Handler.allowed_hosts = allowed_hosts(port)
    server_class = ThreadingHTTPServer6 if ":" in host else ThreadingHTTPServer
    httpd = server_class((host, port), Handler)
    httpd.daemon_threads = True
    # the port actually used, in case 0 asked for any free one
    Handler.allowed_hosts = allowed_hosts(int(httpd.server_address[1]))
    return httpd


def serve(app: App, static: dict, host: str, port: int) -> ThreadingHTTPServer:
    """Start the web server in a background thread; returns the server."""
    httpd = make_server(app, static, host, port)
    threading.Thread(
        target=httpd.serve_forever, name="http", daemon=True
    ).start()
    return httpd
