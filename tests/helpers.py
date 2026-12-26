"""Shared test helpers."""

import json
import os

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")

PAIRS = {
    "XBTUSD": "XXBTZUSD",
    "XBT/USD": "XXBTZUSD",
    "BTC/USD": "XXBTZUSD",
    "XXBTZUSD": "XXBTZUSD",
    "ETHUSD": "XETHZUSD",
    "ETH/USD": "XETHZUSD",
    "XETHZUSD": "XETHZUSD",
}


def resolve(name):
    return PAIRS.get(name)


def fixture(name):
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as f:
        return json.load(f)
