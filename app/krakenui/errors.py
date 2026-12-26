class APIError(Exception):
    """Kraken answered with one or more errors, e.g.
    "EGeneral:Permission denied". errors holds them as Kraken sent them."""

    def __init__(self, message: str, errors: list[str] | None = None):
        super().__init__(f"API error: {message}")
        self.errors = errors if errors is not None else [message]


class NotConnectedError(Exception):
    """Kept from baibaibot."""

    def __init__(self):
        super().__init__("Not connected to API server")


class RateLimitedError(APIError):
    """Kraken's call counter is full: back off and use stored data."""

    def __init__(self, retry_in: float):
        super().__init__(
            f"rate limited, retrying in {retry_in:.0f}s",
            ["EAPI:Rate limit exceeded"],
        )
        self.retry_in = retry_in


class UnreachableError(Exception):
    """Kraken could not be reached: network failure or timeout."""


class KeyPermissionError(Exception):
    """The API key lacks a permission the app needs. problems holds the
    problem codes (see keycheck.PROBLEMS)."""

    def __init__(self, problems: list[str]):
        super().__init__("API key problem: " + ", ".join(problems))
        self.problems = problems
