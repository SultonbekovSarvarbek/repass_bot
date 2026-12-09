"""Paid promotion of a listing. Placing one is free; a seller pays to have it seen more.

Three things can be bought, alone or in a pack:

* TOP — the listing stands above the ordinary ones in the catalog, with a «TOP» badge, for N days;
* a raise — once a day the listing goes to the first place among the ordinary ones, like a new one;
* VIP — the listing is shown in a block of its own above the whole catalog, whatever the filter, for N days.

An order is one pack, or one or more separate services. Prices are in сум.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Item:
    code: str
    price: int
    top_days: int = 0
    bumps: int = 0
    vip_days: int = 0
    popular: bool = False  # the pack shown with «Most popular»


PACKS = (
    Item("start", 48_600, top_days=3),
    Item("fast", 96_700, top_days=7, bumps=3, popular=True),
    Item("turbo", 290_700, top_days=30, bumps=9, vip_days=7),
)
SERVICES = (
    Item("top7", 86_000, top_days=7),
    Item("top30", 250_000, top_days=30),
    Item("bump7", 29_300, bumps=7),
    Item("vip7", 191_100, vip_days=7),
)
ITEMS = {i.code: i for i in PACKS + SERVICES}
PACK_CODES = frozenset(i.code for i in PACKS)
TOP_CODES = frozenset(("top7", "top30"))  # one or the other
BUMP_EVERY_HOURS = 24  # a raise a day
VIP_SHOWN = 6          # how many VIP listings the block above the catalog shows


class BoostError(ValueError):
    pass


def parse(items: object) -> list[str]:
    """The codes of an order, checked: one pack, or separate services — each once, one TOP term."""
    if not isinstance(items, (list, tuple)) or not items or not all(isinstance(i, str) for i in items):
        raise BoostError("empty")
    codes = list(dict.fromkeys(items))
    if any(c not in ITEMS for c in codes):
        raise BoostError("unknown")
    if PACK_CODES.intersection(codes) and len(codes) > 1:
        raise BoostError("mix")  # a pack is bought alone
    if len(TOP_CODES.intersection(codes)) > 1:
        raise BoostError("mix")
    return codes


def total(codes: list[str]) -> int:
    return sum(ITEMS[c].price for c in codes)


def effects(codes: list[str]) -> dict[str, int]:
    """What an order gives: days in the TOP, raises, days as VIP."""
    return {"top_days": sum(ITEMS[c].top_days for c in codes), "bumps": sum(ITEMS[c].bumps for c in codes),
            "vip_days": sum(ITEMS[c].vip_days for c in codes)}


def price_list() -> dict[str, list[dict[str, object]]]:
    """For the Mini App: the packs and the separate services with what they give and what they cost."""
    def view(i: Item) -> dict[str, object]:
        return {"code": i.code, "price": i.price, "top_days": i.top_days, "bumps": i.bumps, "vip_days": i.vip_days,
                "popular": i.popular}
    return {"packs": [view(i) for i in PACKS], "services": [view(i) for i in SERVICES]}
