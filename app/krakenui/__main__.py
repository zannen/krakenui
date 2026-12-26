"""python -m krakenui [--config PATH]"""

import argparse
import logging
import signal
import sys
import threading

from . import config
from .runtime import App
from .server import load_static, serve
from .version import __version__

log = logging.getLogger("krakenui")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="krakenui",
        description="Kraken candlestick charts with your orders",
    )
    parser.add_argument(
        "--config",
        metavar="PATH",
        help=f"config file (default {config.DEFAULT_CONFIG})",
    )
    parser.add_argument("--debug", action="store_true", help="log more detail")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # urllib3 logs URLs at debug level, never keys; keep it quiet anyway
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    try:
        cfg = config.load(args.config)
    except config.ConfigError as e:
        print(f"krakenui: {e}", file=sys.stderr)
        return 2
    try:
        static = load_static()
    except OSError as e:
        print(f"krakenui: cannot read web UI files: {e}", file=sys.stderr)
        return 1
    log.info("krakenui %s starting", __version__)
    app = App.create(cfg)
    log.info("checking the API key")
    app.startup()
    try:
        httpd = serve(app, static, cfg.host, cfg.port)
    except OSError as e:
        print(
            f"krakenui: cannot listen on {cfg.host}:{cfg.port}: {e}",
            file=sys.stderr,
        )
        return 1
    host = f"[{cfg.host}]" if ":" in cfg.host else cfg.host
    log.info("open http://%s:%d/", host, cfg.port)
    done = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: done.set())
    try:
        done.wait()
    except KeyboardInterrupt:
        pass
    log.info("stopping")
    app.shutdown()
    httpd.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
