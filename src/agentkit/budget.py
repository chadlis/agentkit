"""The budget, `budget.json` of the working directory (`docs/design.md`, section 5): dev runs per cycle, held-out readings per Configuration, and the ceiling of one live invocation with the prices it is counted at, or the caps of a model or adapter without a price."""

import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic

from agentkit import evaluator
from agentkit.adapters import RunStopped
from agentkit.cases import DEV

BUDGET_FILE = Path("budget.json")
KEYS = ("reason", "dev_runs", "held_out_readings", "live", "prices")
TOTAL_READINGS = "held_out_total_readings"
CEILING_KEYS = ("calls", "tokens", "usd")
PRICE_KEYS = ("input_usd_per_mtok", "output_usd_per_mtok", "as_of", "source")
# Optional: the cache prices read with the others, recorded and checked; the meter counts every cache token at `CACHE_PRICE_FACTOR` times the input price.
CACHE_PRICE_KEYS = ("cache_write_usd_per_mtok", "cache_read_usd_per_mtok")
# The multiple of the input price `live.Meter` counts a cache token at (`live.CACHE_PRICE_FACTOR`): a cache price above it would be under-counted.
CACHE_PRICE_FACTOR = 1.25
# Optional: by model id or adapter name, the caps of a model or adapter with no known price.
UNPRICED = "unpriced"
CAP_KEYS = ("max_calls", "max_tokens", "max_seconds")
DURATION_CEILING = "duration_ceiling"
CEILING_REASONS = ("call_ceiling", "token_ceiling", "cost_ceiling", DURATION_CEILING)
# The adapters that call a model with a public price: budgeted by their model id only, so that an unpriced entry never lifts the spend ceiling off every model they can call.
MODEL_ADAPTERS = ("live", "live-tools")
# The refusal of a budgeted run whose model and adapter have neither a price nor an unpriced entry.
NO_PRICE_OR_CAP = "no_price_or_cap"


class BudgetError(ValueError):
    """`budget.json` is missing or malformed, or holds no price for a live model: invalid input."""


class BudgetRefused(Exception):
    """The run would exceed a limit of the budget: it is recorded `refused` and starts nothing."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


class CeilingReached(RunStopped):
    """A live invocation reached its ceiling before a call; the harness closes the run `failed` with `reason`."""

    def __init__(self, reason: str):
        super().__init__(reason, f"the live ceiling is reached: {reason}")


@dataclass(frozen=True)
class Ceiling:
    calls: int
    tokens: int
    usd: float


@dataclass(frozen=True)
class Price:
    input_usd_per_mtok: float
    output_usd_per_mtok: float


@dataclass(frozen=True)
class Terms:
    """What one budgeted invocation is counted against, from the budget entry named `entry`: the `ceiling` of calls and tokens (and spend, when `price` is known), and the `seconds` an unpriced entry may cap. An unpriced entry's `ceiling` is its caps within the live ceiling; its `usd` is not counted."""

    entry: str
    ceiling: Ceiling
    price: Price | None
    seconds: float | None
    # Whether a token-based bound applies to the entry: a price (its spend and the live ceiling's tokens) or an unpriced `max_tokens`. An unpriced entry that caps only calls or seconds has none, so an adapter may leave tokens it cannot know uncounted (the external adapter).
    token_cap: bool = True


@dataclass(frozen=True)
class Budget:
    dev_runs: int
    held_out_readings: int
    live: Ceiling
    prices: dict
    held_out_total_readings: int | None = None
    unpriced: dict = field(default_factory=dict)

    def protected_total(self) -> int:
        """A protected read requires a committed total, even when dev uses a legacy budget."""
        if self.held_out_total_readings is None:
            raise BudgetError(f"{BUDGET_FILE}: protected readings require {TOTAL_READINGS}")
        return self.held_out_total_readings

    def price(self, model: str) -> Price:
        """The price of `model`; a model with no price refuses the run."""
        if model not in self.prices:
            raise BudgetError(f"{BUDGET_FILE} holds no price for the model {model!r}")
        entry = self.prices[model]
        return Price(entry["input_usd_per_mtok"], entry["output_usd_per_mtok"])

    def terms(self, *names: str | None) -> Terms | None:
        """The terms of the first of `names` (a model id, then an adapter name) that has a price or an unpriced entry; None when none has."""
        for name in names:
            if name in self.prices:
                return Terms(name, self.live, self.price(name), None)
            if name in self.unpriced:
                caps = self.unpriced[name]
                ceiling = Ceiling(min(self.live.calls, caps.get("max_calls", self.live.calls)), min(self.live.tokens, caps.get("max_tokens", self.live.tokens)), self.live.usd)
                return Terms(name, ceiling, None, caps.get("max_seconds"), "max_tokens" in caps)
        return None


class Allowance:
    """The calls, tokens and seconds one invocation spends under its `terms`, counted over every attempt, failed ones included. `check` before each attempt; `spend` what each attempt used.

    The seconds run from the first `check`. A spend whose tokens are unknown (`None`) leaves no tokens: the next `check` stops at the token ceiling, which is never under-counted."""

    def __init__(self, terms: Terms):
        self.terms = terms
        self.calls = 0
        self.tokens = 0
        self.tokens_known = True
        self._started: float | None = None

    def check(self, tokens_bound: int = 0) -> None:
        """Raises `CeilingReached` when no attempt may start: the calls, the tokens (or fewer than `tokens_bound`, the most the attempt may use, when the caller knows it) or the seconds are spent.

        Without a bound, the attempt's tokens are counted after it: the last attempt may pass the token ceiling by its own tokens."""
        if self._started is None:
            self._started = monotonic()
        if self.calls >= self.terms.ceiling.calls:
            raise CeilingReached("call_ceiling")
        if self.tokens_left() <= 0 or tokens_bound > self.tokens_left():
            raise CeilingReached("token_ceiling")
        if self.terms.seconds is not None and monotonic() - self._started >= self.terms.seconds:
            raise CeilingReached(DURATION_CEILING)

    def seconds_left(self) -> float | None:
        """The seconds left of the duration cap, from the first `check`; None without one."""
        if self.terms.seconds is None:
            return None
        return self.terms.seconds - (monotonic() - self._started if self._started is not None else 0.0)

    def tokens_left(self) -> int:
        return self.terms.ceiling.tokens - self.tokens if self.tokens_known else 0

    def spend(self, calls: int = 0, tokens: int | None = 0) -> None:
        self.calls += calls
        if tokens is None:
            self.tokens_known = False
        else:
            self.tokens += tokens


def _count(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _positive(value) -> bool:
    return _amount(value) and value > 0


def _amount(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0


def load(path: Path = BUDGET_FILE) -> Budget:
    try:
        content = path.read_bytes()
    except OSError as error:
        raise BudgetError(f"{path}: {error}") from error
    return parse(content, path)


def parse(content: bytes, path: Path | str) -> Budget:
    """Validate budget bytes read from a working directory or a committed Git object."""
    try:
        data = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise BudgetError(f"{path}: {error}") from error
    if not isinstance(data, dict) or data.keys() - {TOTAL_READINGS, UNPRICED} != set(KEYS) or not isinstance(data["reason"], str):
        raise BudgetError(f"{path}: the budget is an object of {', '.join(KEYS)} with optional {TOTAL_READINGS} and {UNPRICED}")
    if not all(_count(data[key]) for key in ("dev_runs", "held_out_readings")) or (TOTAL_READINGS in data and not _count(data[TOTAL_READINGS])):
        raise BudgetError(f"{path}: dev_runs and the held-out limits are non-negative integers")
    live = data["live"]
    if not isinstance(live, dict) or set(live) != set(CEILING_KEYS) or not _count(live["calls"]) or not _count(live["tokens"]) or not _amount(live["usd"]):
        raise BudgetError(f"{path}: live is {{calls, tokens, usd}}, non-negative")
    prices = data["prices"]
    for model, entry in prices.items() if isinstance(prices, dict) else [(None, None)]:
        if (
            not isinstance(entry, dict) or not set(PRICE_KEYS) <= set(entry) <= set(PRICE_KEYS + CACHE_PRICE_KEYS)
            or not _positive(entry["input_usd_per_mtok"]) or not _positive(entry["output_usd_per_mtok"])
            or not isinstance(entry["as_of"], str) or not isinstance(entry["source"], str)
        ):
            raise BudgetError(f"{path}: the price of {model!r} is {{{', '.join(PRICE_KEYS)}}} and optionally {', '.join(CACHE_PRICE_KEYS)}, with prices above 0 so that the spend ceiling binds")
        for key in CACHE_PRICE_KEYS:
            if key in entry and not (_positive(entry[key]) and entry[key] <= CACHE_PRICE_FACTOR * entry["input_usd_per_mtok"]):
                raise BudgetError(f"{path}: the {key} of {model!r} is above 0 and at most {CACHE_PRICE_FACTOR} times its input price, the rate the live ceiling counts a cache token at")
    unpriced = data.get(UNPRICED, {})
    for name, entry in unpriced.items() if isinstance(unpriced, dict) else [(None, None)]:
        if not isinstance(entry, dict) or not set(entry) <= {"reason", *CAP_KEYS} or not isinstance(entry.get("reason"), str) or not set(CAP_KEYS) & set(entry):
            raise BudgetError(f"{path}: the unpriced entry of {name!r} is {{reason}} with at least one of {', '.join(CAP_KEYS)}, and no amount")
        if not all(_count(entry[key]) and entry[key] > 0 for key in ("max_calls", "max_tokens") if key in entry) or ("max_seconds" in entry and not _positive(entry["max_seconds"])):
            raise BudgetError(f"{path}: the caps of {name!r} are above 0: max_calls and max_tokens integers, max_seconds a finite number")
        if name in prices:
            raise BudgetError(f"{path}: {name!r} has both a price and an unpriced entry")
        if name in MODEL_ADAPTERS:
            raise BudgetError(f"{path}: {name!r} calls models with a public price and is budgeted by its model id only: give the model an unpriced entry, not the adapter")
    return Budget(data["dev_runs"], data["held_out_readings"], Ceiling(live["calls"], live["tokens"], live["usd"]), prices, data.get(TOTAL_READINGS), unpriced)


def check_run(budget: Budget, records: list[dict], partition: str, configuration: dict | None, is_live: bool, terms: Terms | None = None, names: tuple = ()) -> None:
    """Raises `BudgetRefused` when the run would exceed a limit; a `refused` record spends nothing. A live run needs `terms`: a price or an unpriced entry for one of its `names`."""
    spent = [record for record in records if record["set"] == partition and record["status"] != "refused"]
    if partition == DEV and len(spent) >= budget.dev_runs:
        raise BudgetRefused("dev_runs", f"the {budget.dev_runs} dev runs of the cycle are spent")
    if partition == evaluator.HELD_OUT:
        total_readings = budget.protected_total()
        readings = [record for record in spent if record["configuration"] == configuration]
        if len(readings) >= budget.held_out_readings:
            raise BudgetRefused("held_out_readings", f"this Configuration has had its {budget.held_out_readings} held-out readings")
        if len(spent) >= total_readings:
            raise BudgetRefused(TOTAL_READINGS, f"the {total_readings} held-out readings are spent")
    if is_live and 0 in (budget.live.calls, budget.live.tokens, budget.live.usd):
        raise BudgetRefused("live", "the live ceiling of the budget is 0")
    if is_live and terms is None:
        named = " or ".join(repr(name) for name in names if name is not None) or "this adapter"
        raise BudgetRefused(NO_PRICE_OR_CAP, f"{BUDGET_FILE} holds no price and no unpriced entry for {named}: give a price, or an unpriced entry with at least one of {', '.join(CAP_KEYS)}")
