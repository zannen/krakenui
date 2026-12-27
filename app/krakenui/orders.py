"""The normalised Order, built from Kraken's REST or WebSocket records, and
the rules for which orders appear on the chart."""

import dataclasses
import datetime
import re
from typing import Any, Callable, Optional

# name -> Kraken pair id, or None if unknown
Resolver = Callable[[str], Optional[str]]

CLOSED_STATUSES = ("closed", "canceled", "expired")
# WebSocket v2 order_status -> REST status
WS_STATUS = {
    "pending_new": "pending",
    "new": "open",
    "partially_filled": "open",
    "filled": "closed",
    "canceled": "canceled",
    "expired": "expired",
}
# order types whose main price is a trigger price; their limit price, if
# any, is the secondary price (as in REST's descr.price / descr.price2)
TRIGGERED_TYPES = (
    "stop-loss",
    "stop-loss-limit",
    "take-profit",
    "take-profit-limit",
    "trailing-stop",
    "trailing-stop-limit",
)
_FRACTION = re.compile(r"\.(\d{6})\d+")


@dataclasses.dataclass
class Order:  # pylint: disable=too-many-instance-attributes
    """A Kraken order, the same whether it came from REST or the
    WebSocket. Times are Unix seconds."""

    id: str
    pair: str  # Kraken pair id; not part of the JSON form
    side: str
    ordertype: str
    price: float | None
    price2: float | None
    volume: float
    vol_exec: float
    status: str
    opentm: float | None
    closetm: float | None

    def to_json(self) -> dict:
        d = dataclasses.asdict(self)
        del d["pair"]
        return d


def parse_time(text: str | None) -> float | None:
    """RFC3339 (as in WebSocket v2 messages, maybe with nanoseconds) ->
    Unix seconds."""
    if not text:
        return None
    text = _FRACTION.sub(r".\1", text.replace("Z", "+00:00"))
    return datetime.datetime.fromisoformat(text).timestamp()


def _num(value: Any) -> float | None:
    """A Kraken number (often a string) or None; relative prices such as
    "+5.0%" and zero both count as no price."""
    if value is None or isinstance(value, bool):
        return None
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    return n or None


def from_rest(txid: str, rec: dict, resolve: Resolver) -> Order | None:
    """An order from REST OpenOrders, ClosedOrders or QueryOrders. None if
    its pair is unknown."""
    descr = rec.get("descr") or {}
    pair = resolve(descr.get("pair", ""))
    if pair is None:
        return None
    status = rec.get("status", "")
    closed = status in CLOSED_STATUSES
    return Order(
        id=txid,
        pair=pair,
        side=descr.get("type", ""),
        ordertype=descr.get("ordertype", ""),
        # closed: the average price of what was executed
        price=_num(rec.get("price")) if closed else _num(descr.get("price")),
        price2=_num(descr.get("price2")),
        volume=_num(rec.get("vol")) or 0.0,
        vol_exec=_num(rec.get("vol_exec")) or 0.0,
        status=status,
        opentm=_num(rec.get("opentm")),
        closetm=_num(rec.get("closetm")) if closed else None,
    )


def merge_ws(old: dict | None, event: dict) -> dict:
    """Fold an executions event into what is known of its order. Kraken
    sends only the changed fields in most events. The time the order was
    first seen and the time it finished are kept as _opentm and _closetm.
    _opentm_rest, when set, is REST's opentm (Unix seconds), which is
    used instead: a snapshot's timestamp may not be when the order was
    created."""
    merged = dict(old or {})
    merged.update(event)
    if "_opentm" not in merged:
        merged["_opentm"] = event.get("timestamp")
    status = WS_STATUS.get(merged.get("order_status", ""), "")
    if status in CLOSED_STATUSES and "_closetm" not in merged:
        merged["_closetm"] = event.get("timestamp")
    return merged


def _ws_trigger_price(rec: dict) -> float | None:
    triggers = rec.get("triggers") or {}
    if triggers.get("price_type", "static") != "static":
        return _num(triggers.get("actual_price"))
    return _num(triggers.get("price")) or _num(rec.get("stop_price"))


def from_ws(rec: dict, resolve: Resolver) -> Order | None:
    """An order from merged executions events (see merge_ws). None if its
    pair is not known."""
    pair = resolve(rec.get("symbol", ""))
    if pair is None:
        return None
    status = WS_STATUS.get(rec.get("order_status", ""), "")
    ordertype = rec.get("order_type", "")
    limit = _num(rec.get("limit_price"))
    if ordertype in TRIGGERED_TYPES:
        price, price2 = _ws_trigger_price(rec), limit
    else:
        price, price2 = limit, None
    closed = status in CLOSED_STATUSES
    if closed:
        price = _num(rec.get("avg_price"))
    return Order(
        id=rec.get("order_id", ""),
        pair=pair,
        side=rec.get("side", ""),
        ordertype=ordertype,
        price=price,
        price2=price2,
        volume=_num(rec.get("order_qty")) or 0.0,
        vol_exec=_num(rec.get("cum_qty")) or 0.0,
        status=status,
        opentm=(
            float(rec["_opentm_rest"])
            if rec.get("_opentm_rest") is not None
            else parse_time(rec.get("_opentm"))
        ),
        closetm=parse_time(rec.get("_closetm")) if closed else None,
    )


def shows_closed(order: Order) -> bool:
    """Finished with something executed: fully or partly filled."""
    return order.status in CLOSED_STATUSES and order.vol_exec > 0


def shows_open(order: Order) -> bool:
    """Open orders with a price; market orders have none."""
    return order.status not in CLOSED_STATUSES and order.price is not None
