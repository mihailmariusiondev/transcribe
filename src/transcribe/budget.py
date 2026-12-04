"""Cloudflare Workers AI spend ledger: the kill switch the provider itself does not have.

Neurons per UTC day live in ``STATE_DIR/cloudflare-ledger.json``. Cloudflare gives a free daily allowance and bills
the rest, so the paid spend of a month is the sum over its days of the neurons above that allowance.
"""

from __future__ import annotations

from datetime import UTC, datetime
import json
import math

from transcribe import paths
from transcribe.durable import atomic_text_write, exclusive_file_lock

NEURONS_PER_SECOND = 46.63 / 60  # whisper-large-v3-turbo, Cloudflare pricing page
USD_PER_NEURON = 0.011 / 1000


def _file():
    return paths.STATE_DIR / "cloudflare-ledger.json"


def _read() -> dict:
    try:
        data = json.loads(_file().read_text())
    except FileNotFoundError:
        data = {}
    if not isinstance(data, dict):
        raise ValueError("Cloudflare ledger must contain an object")
    days, blocked = data.get("days", {}), data.get("blocked_day")
    if not isinstance(days, dict) or any(
        type(n) not in (int, float) or not math.isfinite(n) or n < 0 for n in days.values()
    ) or (blocked is not None and not isinstance(blocked, str)):
        raise ValueError("Cloudflare ledger contains invalid usage")
    return {"days": days, "blocked_day": blocked}


def _update(change) -> None:
    with exclusive_file_lock(_file().with_suffix(".lock"), blocking=True):
        ledger = _read()
        if change(ledger) is False:
            return
        month = _today()[:7]
        ledger["days"] = {day: n for day, n in ledger["days"].items() if day.startswith(month)}
        atomic_text_write(_file(), json.dumps(ledger, sort_keys=True))


def _today() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


def _paid_neurons(days: dict, free: float, month: str) -> float:
    return sum(max(0.0, n - free) for day, n in days.items() if day.startswith(month))


def quote(ledger: dict, day: str, neurons: float, *, cap_usd: float, free: float) -> float | None:
    """Additional USD, or None when the next upload exceeds the available budget."""
    if ledger["blocked_day"] == day:
        return None
    today = ledger["days"].get(day, 0.0)
    paid = max(0.0, today + neurons - free) - max(0.0, today - free)
    spent = _paid_neurons(ledger["days"], free, day[:7])
    return paid * USD_PER_NEURON if (spent + paid) * USD_PER_NEURON <= cap_usd else None


def estimate_neurons(seconds: float) -> int:
    # Pricing rounds the rate, so reserve to the next whole Neuron.
    return math.ceil(seconds * NEURONS_PER_SECOND)


def allows(neurons: float, *, cap_usd: float, free: float) -> bool:
    return quote(_read(), _today(), neurons, cap_usd=cap_usd, free=free) is not None


def reserve(neurons: float, *, cap_usd: float, free: float) -> str | None:
    """Record an upload before sending, so concurrent callers and killed clients cannot lose it."""
    day = None

    def charge(ledger: dict) -> bool:
        nonlocal day
        today = _today()
        if quote(ledger, today, neurons, cap_usd=cap_usd, free=free) is None:
            return False
        ledger["days"][today] = ledger["days"].get(today, 0.0) + neurons
        day = today
        return True

    _update(charge)
    return day


def adjust(day: str, difference: float, *, blocked: bool = False) -> None:
    def reconcile(ledger: dict) -> None:
        ledger["days"][day] = max(0.0, ledger["days"].get(day, 0.0) + difference)
        if blocked and day == _today():
            ledger["blocked_day"] = day

    _update(reconcile)


def projection() -> tuple[dict, str]:
    return _read(), _today()


def record(neurons: float) -> None:
    def add(ledger: dict) -> None:
        ledger["days"][_today()] = ledger["days"].get(_today(), 0.0) + neurons

    _update(add)


def summary(*, cap_usd: float, free: float) -> dict:
    ledger, day = projection()
    return {
        "neurons_today": round(ledger["days"].get(day, 0.0), 2),
        "free_neurons_per_day": free,
        "paid_usd_this_month": round(_paid_neurons(ledger["days"], free, day[:7]) * USD_PER_NEURON, 4),
        "monthly_cap_usd": cap_usd,
        "blocked_today": ledger["blocked_day"] == day,
    }
