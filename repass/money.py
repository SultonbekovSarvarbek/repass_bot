"""Commission math and money formatting.

All amounts are whole sums (UZS) stored as integers.
"""
from __future__ import annotations

from dataclasses import dataclass

NBSP = " "


@dataclass(frozen=True)
class Commission:
    price: int
    percent: int
    commission: int
    net: int  # what the seller keeps


def calc_commission(price: int, percent: int) -> Commission:
    """Commission is taken from the actual sale price, rounded half up to 1 sum."""
    if price <= 0:
        raise ValueError("price must be positive")
    if not 0 <= percent <= 100:
        raise ValueError("percent must be 0..100")
    commission = (price * percent + 50) // 100
    return Commission(price=price, percent=percent, commission=commission, net=price - commission)


# Paid month by month, a membership costs the seller's own price plus this sum instead of the percent.
INSTALLMENT_FEE = 200_000


def add_fee(own: int, percent: int) -> int:
    """The price buyers see for a listing whose commission comes on top: the seller's own price + percent."""
    return own + (own * percent + 50) // 100


def fee_inside(price: int, percent: int) -> Commission:
    """A price that already has the commission on top of the seller's own: 2 300 000 at 15% is 2 000 000
    for the seller and 300 000 for Repass. The reverse of ``add_fee``, to the sum."""
    net = (price * 100 + (100 + percent) // 2) // (100 + percent)
    return Commission(price=price, percent=percent, commission=price - net, net=net)


def advised_own(advised: int, percent: int) -> int:
    """The price a seller is advised to name when the commission comes on top: a round sum that, with the
    commission, is no more than the advised price buyers should see. 2 000 000 at 15% -> 1 739 000."""
    return max(1000, fee_inside(advised, percent).net // 1000 * 1000)


def split_price(price: int, percent: int, on_top: bool) -> Commission:
    """What Repass and the seller get out of ``price`` in a safe deal: the commission was put on top of the
    seller's price (listings made since the buyer pays it), or is taken out of it (older listings)."""
    return fee_inside(price, percent) if on_top else calc_commission(price, percent)


def round_k(amount: float) -> int:
    """465 287 -> 465 000: buyers read round sums, the last digits only get in the way."""
    return int(round(amount / 1000) * 1000)


def fmt_money(amount: int) -> str:
    """2000000 -> '2 000 000' (non-breaking spaces so it never wraps)."""
    return f"{amount:,}".replace(",", NBSP)
