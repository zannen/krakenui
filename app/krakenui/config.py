"""Loading and checking the TOML config file."""

import base64
import binascii
import dataclasses
import ipaddress
import os
import stat
import tomllib

DEFAULT_CONFIG = "~/.config/krakenui/config.toml"
DEFAULT_STORE = "~/.local/share/krakenui/krakenui.db"
# candle intervals in minutes, as Kraken offers them
INTERVALS = [1, 5, 15, 30, 60, 240, 1440, 10080, 21600]


class ConfigError(Exception):
    """The config file is missing, unreadable, unsafe or invalid."""


@dataclasses.dataclass(frozen=True)
class Config:  # pylint: disable=too-many-instance-attributes
    """The checked settings; see sample-config.toml."""

    key: str
    secret: str = dataclasses.field(repr=False)
    host: str = "127.0.0.1"
    port: int = 8150
    default_pair: str = "XBTUSD"
    default_interval: int = 60
    max_candles: int = 5000
    cache_seconds: float = 15
    reconcile_minutes: float = 10
    store_path: str = os.path.expanduser(DEFAULT_STORE)

    def __repr__(self):
        return f"Config(host={self.host!r}, port={self.port})"


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _get(table: dict, section: str, name: str, kind, default):
    value = table.get(section, {}).get(name, default)
    if (
        kind is float
        and isinstance(value, int)
        and not isinstance(value, bool)
    ):
        value = float(value)
    if not isinstance(value, kind) or isinstance(value, bool):
        raise ConfigError(
            f"[{section}] {name} must be a {kind.__name__}, got {value!r}"
        )
    return value


def check_permissions(path: str) -> None:
    mode = os.stat(path).st_mode
    if stat.S_IMODE(mode) & 0o077:
        raise ConfigError(
            f"{path} can be read by other users, but it holds your API "
            f"secret. Run: chmod 600 {path}"
        )


def parse(table: dict) -> Config:
    key = _get(table, "kraken", "key", str, "")
    secret = _get(table, "kraken", "secret", str, "")
    if not key or not secret:
        raise ConfigError("[kraken] key and secret are required")
    try:
        base64.b64decode(secret, validate=True)
    except binascii.Error as e:
        raise ConfigError(
            "[kraken] secret is not base64: copy it exactly as Kraken shows it"
        ) from e
    host = _get(table, "server", "host", str, "127.0.0.1")
    if not is_loopback(host):
        raise ConfigError(
            f"[server] host {host!r} is not a loopback address: the server "
            "only listens on this machine (e.g. 127.0.0.1)"
        )
    port = _get(table, "server", "port", int, 8150)
    if not 0 < port < 65536:
        raise ConfigError(f"[server] port {port} is out of range")
    interval = _get(table, "ui", "default_interval", int, 60)
    if interval not in INTERVALS:
        raise ConfigError(
            f"[ui] default_interval must be one of {INTERVALS}, "
            f"got {interval}"
        )
    max_candles = _get(table, "ui", "max_candles", int, 5000)
    if max_candles < 10:
        raise ConfigError("[ui] max_candles must be at least 10")
    cache_seconds = _get(table, "sync", "cache_seconds", float, 15.0)
    reconcile = _get(table, "sync", "reconcile_minutes", float, 10.0)
    if cache_seconds < 0 or reconcile <= 0:
        raise ConfigError(
            "[sync] cache_seconds must be >= 0 and reconcile_minutes > 0"
        )
    store_path = _get(table, "store", "path", str, DEFAULT_STORE)
    return Config(
        key=key,
        secret=secret,
        host=host,
        port=port,
        default_pair=_get(table, "ui", "default_pair", str, "XBTUSD"),
        default_interval=interval,
        max_candles=max_candles,
        cache_seconds=cache_seconds,
        reconcile_minutes=reconcile,
        store_path=os.path.expanduser(store_path),
    )


def load(path: str | None = None) -> Config:
    path = os.path.expanduser(path or DEFAULT_CONFIG)
    try:
        check_permissions(path)
        with open(path, "rb") as f:
            table = tomllib.load(f)
    except OSError as e:
        raise ConfigError(f"cannot read config {path}: {e}") from e
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path} is not valid TOML: {e}") from e
    return parse(table)
