"""«Питание»: ready daily meal plans — stage 1, a demand test («fake door»).

Repass shows the programs with test prices and takes requests: no kitchen yet, no money. What it measures:
how many open the section, look at a program, press «Order» and leave a request (``nutrition_events``),
and the requests themselves (``nutrition_leads``). The admins hear of each request and read the funnel
in ``/admin`` → «🥗 Питание». Stages 2–4 (a partner kitchen, payment, instalments) come only after a decision
made by hand on these numbers.

Assumption: the programs live here, in code (like ``clubs.py``), not in a table: four of them, the prices
change with a deploy. Their texts are in the locales (``nutr.p.<code>.*``).
"""
from __future__ import annotations

from dataclasses import dataclass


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

# The optional price test: group «b» sees every price this much lower (NUTRITION_AB=1 in .env).
AB_DISCOUNT = 10
VARIANTS = ("a", "b")

# Tashkent's districts: where to deliver.
DISTRICTS = ("bektemir", "chilanzar", "mirabad", "mirzo_ulugbek", "olmazor", "sergeli", "shaykhantahur",
             "uchtepa", "yakkasaray", "yashnabad", "yangihayot", "yunusabad")
DELIVERY = ("morning", "evening")
PAYMENTS = ("now", "weekly", "installment")  # how they would like to pay: only a preference, nothing is charged

ALLERGIES_MAX = 300
LEADS_PER_DAY = 5  # requests from one person a day: more is a mistake or spam

# The funnel, step by step; the page may report only the middle two, the server records the rest itself.
E_OPENED = "nutrition_section_opened"
E_VIEWED = "nutrition_program_viewed"
E_CLICKED = "nutrition_order_clicked"
E_LEAD = "nutrition_lead_submitted"
E_INSTALLMENT = "nutrition_installment_interest"
E_VARIANT = "nutrition_price_variant"
FUNNEL = (E_OPENED, E_VIEWED, E_CLICKED, E_LEAD)
CLIENT_EVENTS = {"viewed": E_VIEWED, "clicked": E_CLICKED}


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
