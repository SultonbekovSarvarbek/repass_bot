"""How much of a membership is already used: «8 of 12 months», shown when the seller gave the start date."""
from __future__ import annotations

from calendar import monthrange
from datetime import date, timedelta
from typing import Any

DAYS_PER_MONTH = 30.4375
MONTHS_FROM_DAYS = 60  # shorter memberships are counted in days


def with_bonus(end_iso: str, bonus_days: int | None) -> str:
    """The real last day: 1Fit turns the bonus days on after the main membership («Asosiy abonementdan keyin
    faollashtiriladi»), so 271 days left + 60 bonus days give the buyer 331 days."""
    if not bonus_days:
        return end_iso
    return (date.fromisoformat(end_iso) + timedelta(days=bonus_days)).isoformat()


def card_end(listing: dict[str, Any]) -> str:
    """The end date as the 1Fit card shows it («до 22 августа»): a stored listing keeps the real one, bonus included."""
    bonus = listing.get("bonus_days") or 0
    if not bonus:
        return listing["end_date"]
    return (date.fromisoformat(listing["end_date"]) - timedelta(days=bonus)).isoformat()


def add_months(day: date, n: int) -> date:
    """The same day ``n`` months later; the month's last day when it has no such day."""
    y, m = divmod(day.year * 12 + day.month - 1 + n, 12)
    return date(y, m + 1, min(day.day, monthrange(y, m + 1)[1]))


def remaining(end_iso: str, today: date) -> dict[str, Any]:
    """What the buyer actually gets: «7 months» or «45 days» from today to the end date.
    It replaces the tariff name: «12 months» made buyers think they got all 12."""
    return span((date.fromisoformat(end_iso) - today).days)


def span(days: int) -> dict[str, Any]:
    """«7 months» or «45 days» for a number of days."""
    days = max(days, 0)
    if days >= MONTHS_FROM_DAYS:
        return {"n": max(1, round(days / DAYS_PER_MONTH)), "unit": "m"}
    return {"n": days, "unit": "d"}


def usage(start_iso: str | None, end_iso: str, today: date, plan_days: int | None = None) -> dict[str, Any] | None:
    """The tariff gives the start: a 12-month membership ending in May started a year before. A typed start date
    is used only without a tariff (old listings): sellers got it wrong («1 сентября» for a card begun in April)."""
    if plan_days:
        start_iso = (date.fromisoformat(end_iso) - timedelta(days=plan_days)).isoformat()
    if not start_iso:
        return None
    start, end = date.fromisoformat(start_iso), date.fromisoformat(end_iso)
    total_days = (end - start).days
    if total_days <= 0:
        return None
    used_days = min(max((today - start).days, 0), total_days)
    if total_days >= MONTHS_FROM_DAYS:
        unit = "m"
        total = max(1, round(total_days / DAYS_PER_MONTH))
        # «left» is rounded the way ``remaining`` rounds it, so «Осталось 10 мес.» above never meets «осталось 9»
        left = round(max((end - max(today, start)).days, 0) / DAYS_PER_MONTH)
        used = min(total, max(0, total - left))
    else:
        unit, total, used = "d", total_days, used_days
    return {"used": used, "total": total, "unit": unit, "pct": round(used_days * 100 / total_days)}


INSTALLMENT_MIN_MONTHS = 2  # with less time left there is nothing to spread


def installment_months(end_iso: str, today: date) -> int:
    """In how many monthly payments a membership can be paid: one for every month still left; 0 when
    less than two months are left."""
    left = remaining(end_iso, today)
    return left["n"] if left["unit"] == "m" and left["n"] >= INSTALLMENT_MIN_MONTHS else 0


def installment_plan(price: int, end_iso: str, today: date) -> dict[str, int] | None:
    """«3 payments of 766 667»: the price spread evenly over the months left, each payment rounded up to a sum."""
    months = installment_months(end_iso, today)
    return {"months": months, "monthly": -(-price // months)} if months and price > 0 else None
