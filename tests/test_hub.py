from krakenui.hub import QUEUE_SIZE, Hub
from krakenui.orders import Order


def drain(client):
    out = []
    while not client.queue.empty():
        out.append(client.queue.get_nowait())
    return out


def order(oid, pair):
    return Order(
        oid, pair, "buy", "limit", 1.0, None, 1.0, 1.0, "closed", 1.0, 2.0
    )


def test_candles_filtered_by_pair_and_interval():
    hub = Hub()
    a = hub.subscribe("P", 1)
    b = hub.subscribe("P", 5)
    c = hub.subscribe("Q", 1)
    hub.publish_candle("P", 1, {"time": 60})
    assert drain(a) == [("candle", {"time": 60})]
    assert drain(b) == [] and drain(c) == []


def test_orders_filtered_by_pair():
    hub = Hub()
    a = hub.subscribe("P", 1)
    b = hub.subscribe("Q", 1)
    c = hub.subscribe("R", 1)
    hub.publish_orders(
        {"P", "Q"},
        lambda pair: [{"id": "open-" + pair}],
        [order("O1", "P")],
    )
    [(event, data)] = drain(a)
    assert event == "orders"
    assert data["open"] == [{"id": "open-P"}]
    assert [o["id"] for o in data["closed"]] == ["O1"]
    assert drain(b)[0][1] == {"open": [{"id": "open-Q"}], "closed": []}
    assert drain(c) == []


def test_status_sent_to_all_when_changed():
    hub = Hub()
    a = hub.subscribe("P", 1)
    b = hub.subscribe("Q", 5)
    hub.publish_status({"feeds": {"public": "live"}})
    hub.publish_status({"feeds": {"public": "live"}})
    assert len(drain(a)) == 1 and len(drain(b)) == 1


def test_slow_client_dropped():
    hub = Hub()
    slow = hub.subscribe("P", 1)
    for t in range(QUEUE_SIZE + 1):
        hub.publish_candle("P", 1, {"time": t})
    assert slow.dropped
    assert hub.count() == 0


def test_unsubscribe():
    hub = Hub()
    a = hub.subscribe("P", 1)
    hub.unsubscribe(a)
    hub.unsubscribe(a)
    hub.publish_candle("P", 1, {"time": 1})
    assert drain(a) == []
