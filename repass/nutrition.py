"""«Питание»: ready daily meal plans, sold by Repass.

A person picks a program and the days, fills in the delivery (who, where, from which day) and pays:
at once through Payme (its own cash desk, ``NUTRITION_PAYME_*``); no instalments (the Uzum Nasiya ones were
dropped: orders made with them before keep the status ``nasiya`` until an admin closes them). The order (a row of ``nutrition_leads``; the old requests of the
demand test stay there with the status ``new``) is delivered every day from its start; a paid order can be
frozen (its days move to the end) and given to another person once; the admins confirm both.
The funnel (``nutrition_events``) still counts every step, now up to the payment.

The trial: three days of any program for one price (``TRIAL_DAYS``, ``TRIAL_PRICE``), once a person. Auto-renewal
(``renew`` on the order; on by default for the trial): on the last day the person is reminded (``REMIND_AT``), at
``RENEW_AT`` the next ``RENEW_DAYS`` of the same program are ordered from the day after — paid from the card saved
at Payme (``payme_subscribe``) or by a link. Turning it off stops the next periods only; the paid days go on.

Assumption: the programs live here, in code (like ``clubs.py``), not in a table: four of them, the prices
change with a deploy. Their texts are in the locales (``nutr.p.<code>.*``).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta


@dataclass(frozen=True)
class Program:
    code: str
    kcal: int
    meals: int
    price_per_day: int  # сум, the test price of one day


# Test prices: Tashkent's market (Spot.uz review, January 2025), to check against the kitchens before stage 2.
PROGRAMS: dict[str, Program] = {p.code: p for p in (
    Program("ofis", 1200, 3, 90_000),
    Program("balans", 1800, 4, 140_000),
    Program("sport", 2500, 5, 190_000),
    Program("massa", 3200, 5, 230_000),
)}

# How many days, and the discount for them (percent).
DAYS: dict[int, int] = {3: 0, 7: 5, 14: 10}

# The trial: three days of any program for one low price, to taste it before a subscription. One a person (the
# cancelled ones aside), paid at once, no freeze or change of hands. Orders are marked ``trial`` (the old one-day
# trials too): three days are also an ordinary term, so the days alone do not tell.
TRIAL_DAYS = 3
TRIAL_PRICE = 99_000  # сум, whatever the program and the price group
TRIAL_TAKEN = ("unpaid", "nasiya", "active", "refunded")  # these trials count as taken: no second one

# Auto-renewal: an order with ``renew`` on gets a new one when its last day comes — RENEW_DAYS of the same
# program, delivery and address, from the next day, at the price of those days (with their discount). The person
# hears of it at REMIND_AT on that last day and may turn it off until RENEW_AT (the cut-off for tomorrow), when
# the saved card is charged (Payme's Subscribe API) — or, without a card, a payment link is sent. Turning it off
# stops the next periods only: the days paid for are delivered to their end and not returned.
RENEW_DAYS = 7
REMIND_AT = (12, 0)
RENEW_AT = (20, 0)

# The optional price test: group «b» sees every price this much lower (NUTRITION_AB=1 in .env).
AB_DISCOUNT = 10
VARIANTS = ("a", "b")

# Tashkent's districts: where to deliver.
DISTRICTS = ("bektemir", "chilanzar", "mirabad", "mirzo_ulugbek", "olmazor", "sergeli", "shaykhantahur",
             "uchtepa", "yakkasaray", "yashnabad", "yangihayot", "yunusabad")
DELIVERY = ("morning", "evening")
# The photos (illustrations) under static/nutrition/<code>/1.jpg…: each program's dishes, and the section's cover.
# Their names are nutr.dish.<code>.<n> in the texts.
PHOTOS = {"ofis": 3, "balans": 4, "sport": 5, "massa": 5, "cover": 4}
# How the order is paid: Payme at once, nothing else. «nasiya» (Uzum Nasiya instalments) was taken away: old
# orders may still have it. The demand test's requests kept «now», «weekly», «installment»: their texts stay.
PAYMENTS = ("payme",)

# An order's life: unpaid (waits for Payme) or nasiya (waits for the operator) → active → cancelled / refunded.
# «finished» is not stored: an active order whose last day has passed.
UNPAID, NASIYA, ACTIVE, CANCELLED, REFUNDED, FINISHED = "unpaid", "nasiya", "active", "cancelled", "refunded", "finished"
OPEN = (UNPAID, NASIYA)          # not paid yet: the person or an admin may cancel it
ORDER_STATUSES = (UNPAID, NASIYA, ACTIVE, CANCELLED, REFUNDED)

CUTOFF_HOUR = 20       # Tashkent time: a start, a freeze or a change for tomorrow is asked for before 20:00 today
START_CHOICES = 14     # the days a person may start from, the earliest first
ADDRESS_MAX = 200
# The delivery point is picked on a map: Tashkent and the towns around it, nothing farther.
AREA = (40.9, 41.65, 68.9, 69.9)  # south, north, west, east


def map_url(lat: float, lng: float) -> str:
    """The point on Yandex Maps (what couriers in Tashkent use); opens the app on a phone."""
    return f"https://yandex.uz/maps/?pt={lng:.6f},{lat:.6f}&z=17&l=map"

ALLERGIES_MAX = 300
LEADS_PER_DAY = 5  # requests from one person a day: more is a mistake or spam

# The funnel, step by step; the page may report only the middle two, the server records the rest itself.
E_OPENED = "nutrition_section_opened"
E_VIEWED = "nutrition_program_viewed"
E_CLICKED = "nutrition_order_clicked"
E_LEAD = "nutrition_lead_submitted"   # an order placed (the demand test's requests were counted here too)
E_PAID = "nutrition_order_paid"
E_INSTALLMENT = "nutrition_installment_interest"
E_VARIANT = "nutrition_price_variant"
FUNNEL = (E_OPENED, E_VIEWED, E_CLICKED, E_LEAD, E_PAID)
CLIENT_EVENTS = {"viewed": E_VIEWED, "clicked": E_CLICKED}


def is_trial(order: dict) -> bool:
    return bool(order.get("trial"))


def round_k(value: float) -> int:
    """To the thousand: prices in сум are never shown with hundreds."""
    return int(round(value / 1000) * 1000)


def price(program: Program, days: int, variant: str = "a") -> dict[str, int]:
    """What the person sees: the day's price, the full price of the days, the discount and the total."""
    per_day = program.price_per_day
    if variant == "b":
        per_day = round_k(per_day * (100 - AB_DISCOUNT) / 100)
    full = per_day * days
    discount = DAYS[days]
    total = round_k(full * (100 - discount) / 100)
    return {"per_day": per_day, "full": full, "discount": discount, "total": total}


def trial_price(program: Program, variant: str = "a") -> dict[str, int]:
    """The trial: TRIAL_DAYS for TRIAL_PRICE; «full» is what those days cost at the ordinary price."""
    full = price(program, TRIAL_DAYS, variant)["full"]
    return {"per_day": round_k(TRIAL_PRICE / TRIAL_DAYS), "full": full,
            "discount": max(0, round((full - TRIAL_PRICE) * 100 / full)), "total": TRIAL_PRICE}


# ------------------------------------------------------------------ days
TZ_OFFSET = timedelta(hours=5)  # Tashkent, no daylight saving


def local_now(now: datetime | None = None) -> datetime:
    """Tashkent's wall clock (naive)."""
    from datetime import timezone
    now = now or datetime.now(timezone.utc)
    return now.astimezone(timezone.utc).replace(tzinfo=None) + TZ_OFFSET


def earliest_day(now: datetime | None = None) -> date:
    """The first day a start, a freeze or a change may concern: tomorrow, or the day after once it is 20:00."""
    t = local_now(now)
    return t.date() + timedelta(days=1 if t.hour < CUTOFF_HOUR else 2)


def start_choices(now: datetime | None = None) -> list[date]:
    first = earliest_day(now)
    return [first + timedelta(days=i) for i in range(START_CHOICES)]


def frozen_dates(freezes: list[tuple[date, int]]) -> set[date]:
    return {start + timedelta(days=i) for start, n in freezes for i in range(n)}


def schedule(start: date, days: int, freezes: list[tuple[date, int]] = ()) -> list[date]:
    """The delivery days: every day from the start, the frozen ones skipped, until ``days`` are delivered."""
    off, out, d = frozen_dates(list(freezes)), [], start
    while len(out) < days:
        if d not in off:
            out.append(d)
        d += timedelta(days=1)
    return out


def days_left(dates: list[date], from_day: date) -> list[date]:
    """The delivery days that may still change (from ``from_day`` on)."""
    return [d for d in dates if d >= from_day]


def freezes_of(changes: list[dict]) -> list[tuple[date, int]]:
    """The confirmed freezes of an order, from its ``nutrition_changes``."""
    return [(date.fromisoformat(c["payload"]["from"]), int(c["payload"]["days"]))
            for c in changes if c["kind"] == "freeze" and c["status"] == "approved"]


def order_state(order: dict, changes: list[dict], now: datetime | None = None) -> dict:
    """Everything the person and the admins read about an order: its status (with «finished»), its delivery days,
    what is left, the freezes, the request waiting for an admin, and what may be asked now."""
    today, earliest = local_now(now).date(), earliest_day(now)
    status = order["status"]
    freezes = freezes_of(changes)
    dates = schedule(date.fromisoformat(order["start_date"]), order["days"], freezes) if order.get("start_date") else []
    if status == ACTIVE and dates and dates[-1] < today:
        status = FINISHED
    left = days_left(dates, earliest) if status == ACTIVE else []
    pending = next((c for c in changes if c["status"] == "pending"), None)
    return {
        "status": status,
        "start": dates[0] if dates else None,
        "end": dates[-1] if dates else None,
        "delivered": sum(1 for d in dates if d < today) if status in (ACTIVE, FINISHED) else 0,
        "left": left,                      # the days a freeze may still take
        "freezes": [(f, f + timedelta(days=n - 1), n) for f, n in freezes],
        "pending": pending,
        "can_cancel": status in OPEN and not pending,
        "can_freeze": status == ACTIVE and bool(left) and not pending and not is_trial(order),
        "can_transfer": status == ACTIVE and not order.get("transferred") and bool(left) and not pending
                        and not is_trial(order),
        # auto-renewal: on, and not renewed yet (the next order not made); it may be turned on or off until RENEW_AT
        # of the last day
        "renew": bool(order.get("renew")) and status == ACTIVE and not order.get("renewed_to"),
        "can_renew": status == ACTIVE and not order.get("renewed_to") and bool(dates)
                     and not renew_closed(dates[-1], now),
    }


def renew_closed(last: date, now: datetime | None = None) -> bool:
    """Past RENEW_AT of the order's last day: the next period is decided."""
    t = local_now(now)
    return t.date() > last or (t.date() == last and (t.hour, t.minute) >= RENEW_AT)


def renewal_start(state: dict) -> date:
    """The first day of the order that renews this one: the day after its last."""
    return state["end"] + timedelta(days=1)


def freeze_problem(state: dict, start: date, days: int) -> str | None:
    """Why this freeze cannot be asked for (a locale key's tail), or None. Soft rules: any number of the days
    left, from a delivery day not earlier than ``earliest_day``."""
    if not state["can_freeze"]:
        return "not_now"
    if start not in state["left"]:
        return "from"
    if not 1 <= days <= len([d for d in state["left"] if d >= start]):
        return "days"
    return None
