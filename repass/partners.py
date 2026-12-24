"""«Спортпит»: kitchens that cook and deliver their own meal programs, listed in the «Питание» section.

Repass takes no money and no commission for now. Two kinds of partners:

* an ordinary one: a person picks a program and leaves a request, the bot sends it to the partner's Telegram chat (and
  to the admins); the partner calls back, takes the payment and delivers;
* one with a ``code`` (``BRANDS``: its logo, videos and offers are in the code): a person orders here — the program, the
  days, the address — and pays through the partner's own Payme cash desk (``<CODE>_PAYME_*`` in .env), so the money
  goes straight to the partner. Without the desk the partner takes the money and marks the order paid. The partner sees
  the orders in its own panel (``webapp/partner_panel.py``, partner.repass.uz); the admins make its accounts.

The admins keep the partners and their programs in the Mini App; they are stored in ``settings`` (``KEY``).

Our own SportFit programs stay in the code, hidden while ``SPORTFIT_KEY`` is not true; orders already placed keep
working.
"""
from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from typing import Any

from . import nutrition as nutr

KEY = "sportpit_partners"
SPORTFIT_KEY = "sportfit_shown"

PARTNERS_MAX = 30
PROGRAMS_MAX = 12
NAME_MIN, NAME_MAX = 2, 60
ABOUT_MAX = 400
PROGRAM_ABOUT_MAX = 200
CONTACT_MAX = 60
KCAL_MAX = 6000
PRICE_MAX = 5_000_000  # сум a day
COMMENT_MAX = 300
ADDRESS_MAX = 200
LEADS_PER_DAY = 5
# A paid order is held like a gym membership: its days may be frozen, given to another person, or sold.
FREEZE_DAYS_MAX = 30     # frozen days an order may have in all
SALE_PRICE_MIN = 1_000   # сум a day; at most what the day cost
ANSWER_HOURS, PAY_HOURS = 24, 48  # the seller's yes or no; the buyer's money, once the seller agreed
SHOWN_KEY = "sportpit_shown"  # the codes already put on show by ``seed``: one the admins turned off stays off
SEEDED_KEY = "sportpit_seeded"  # the codes already added by ``seed``: a partner the admins removed does not come back

# A partner's offers by the number of days: ``percent`` off (``once`` a person), ``cashback`` in сум (the partner
# gives it back itself, nothing is taken off here), ``gift`` more days of delivery for free.
BRANDS: dict[str, dict[str, Any]] = {
    "freshbox": {
        "logo": "logo.jpg",
        "cover": "cover.jpg",  # the kitchen's own photos: the big one, and one dish a program, in the programs' order
        "dishes": tuple(f"dish{n}.jpg" for n in range(1, 7)),
        "videos": ("balance", "kitchen"),  # static/partners/<code>/<name>.mp4 and .jpg; titles: sp.video.<code>.<name>
        # short silent loops of single dishes, cut from the kitchen's reels: dishes/<name>.mp4 and .jpg, titled the same way
        "clips": ("syrniki", "bowl", "bulgur", "curd", "arugula",
                  "soup", "beef", "egg", "oatmeal", "chicken"),
        "deals": {2: {"percent": 10, "once": True}, 10: {"cashback": 50_000}, 15: {}, 20: {"gift": 1}},
        "start": {
            "name": "Fresh Box", "phone": "+998200300202", "instagram": "freshbox_tashkent",
            "about": "Готовые рационы с доставкой по Ташкенту: 5 приёмов пищи в день, рассчитанный КБЖУ. "
                     "Для снижения веса, набора массы, формы и энергии.",
            "programs": [{"name": f"Fresh Balance {name}", "kcal": lo, "kcal_to": hi, "price": price, "about": ""}
                         for name, lo, hi, price in (("Light", 800, 0, 115_000), ("Balance", 900, 1000, 140_000),
                                                     ("Comfort", 1100, 1200, 150_000), ("Daily", 1500, 1600, 170_000),
                                                     ("Energy+", 1800, 2000, 190_000), ("Fit Pro", 2500, 2600, 220_000))],
        },
    },
}

# An order's life: unpaid → active (paid) → refunded, or unpaid → cancelled. «finished» is not stored: the days are over.
UNPAID, ACTIVE, FINISHED, CANCELLED, REFUNDED = "unpaid", "active", "finished", "cancelled", "refunded"

# The sale of an order's remaining days: open → asked (a buyer) → agreed (the seller said yes: the deliveries stand still
# until the operator has the money) → sold (the order is the buyer's); a sale that fell through is open again; ended: over.
OPEN, ASKED, AGREED, SOLD, ENDED = "open", "asked", "agreed", "sold", "ended"
SALE_LIVE = (OPEN, ASKED, AGREED)


class PartnerError(ValueError):
    """``code``: what is wrong; ``where``: the partner (and program) it is in, as «2» or «2.3», counted from 1."""

    def __init__(self, code: str, where: str = ""):
        super().__init__(code)
        self.code, self.where = code, where


def _text(value: Any, lo: int, hi: int, code: str, where: str) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise PartnerError(code, where)
    value = " ".join(value.split()) if hi <= NAME_MAX else value.strip()
    if not lo <= len(value) <= hi:
        raise PartnerError(code, where)
    return value


def _number(value: Any, hi: int, code: str, where: str) -> int:
    """A whole number from 0 (not given) to ``hi``."""
    if value in (None, ""):
        return 0
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= hi:
        raise PartnerError(code, where)
    return value


def _chat(value: Any, where: str) -> int | None:
    """The partner's Telegram chat for the requests: a person's id or a group's (negative)."""
    if value in (None, ""):
        return None
    if isinstance(value, str):
        value = value.strip()
        if not value.lstrip("-").isdigit():
            raise PartnerError("bad_chat", where)
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or value == 0 or abs(value) >= 10 ** 15:
        raise PartnerError("bad_chat", where)
    return value


def _instagram(value: Any, where: str) -> str:
    """The name alone, whatever was pasted: «@name» or a link to the profile."""
    value = _text(value, 0, 200, "bad_instagram", where)
    value = re.sub(r"^(https?://)?(www\.)?instagram\.com/", "", value).lstrip("@").split("?")[0].strip("/")
    if value and not re.fullmatch(r"[A-Za-z0-9._]{1,30}", value):
        raise PartnerError("bad_instagram", where)
    return value


def clean(items: Any, last_id: int = 0) -> list[dict[str, Any]]:
    """The admins' list, checked and tidied as it will be stored; a new partner (no id) gets the next free one, never
    one used before (``last_id``): the orders and accounts of a removed partner must not go to a new one."""
    if not isinstance(items, list) or len(items) > PARTNERS_MAX:
        raise PartnerError("bad_request")
    taken = {x.get("id") for x in items if isinstance(x, dict) and isinstance(x.get("id"), int)}
    next_id = max([i for i in taken if not isinstance(i, bool)] + [last_id]) + 1
    out: list[dict[str, Any]] = []
    seen: set[int] = set()
    codes: set[str] = set()
    for n, raw in enumerate(items, 1):
        where = str(n)
        if not isinstance(raw, dict):
            raise PartnerError("bad_request", where)
        pid = raw.get("id")
        if isinstance(pid, bool) or not isinstance(pid, int) or pid < 1 or pid in seen:
            pid, next_id = next_id, next_id + 1
        seen.add(pid)
        programs = raw.get("programs") or []
        if not isinstance(programs, list) or len(programs) > PROGRAMS_MAX:
            raise PartnerError("too_many_programs", where)
        progs = []
        for k, p in enumerate(programs, 1):
            pw = f"{n}.{k}"
            if not isinstance(p, dict):
                raise PartnerError("bad_request", pw)
            progs.append({
                "name": _text(p.get("name"), NAME_MIN, NAME_MAX, "bad_program_name", pw),
                "kcal": _number(p.get("kcal"), KCAL_MAX, "bad_kcal", pw),
                "kcal_to": _number(p.get("kcal_to"), KCAL_MAX, "bad_kcal", pw),
                "price": _number(p.get("price"), PRICE_MAX, "bad_price", pw),
                "about": _text(p.get("about"), 0, PROGRAM_ABOUT_MAX, "too_long", pw),
            })
        active = raw.get("active", True)
        if not isinstance(active, bool):
            raise PartnerError("bad_request", where)
        code = raw.get("code")
        code = code if isinstance(code, str) and code in BRANDS and code not in codes else ""
        codes.add(code)
        out.append({
            "id": pid,
            "code": code,
            "phone": _text(raw.get("phone"), 0, CONTACT_MAX, "too_long", where),
            "instagram": _instagram(raw.get("instagram"), where),
            "name": _text(raw.get("name"), NAME_MIN, NAME_MAX, "bad_name", where),
            "about": _text(raw.get("about"), 0, ABOUT_MAX, "too_long", where),
            "contact": _text(raw.get("contact"), 0, CONTACT_MAX, "too_long", where),
            "chat_id": _chat(raw.get("chat_id"), where),
            "active": active,
            "programs": progs,
        })
    return out


def public(partner: dict[str, Any]) -> dict[str, Any]:
    """What a person sees: never the chat the requests go to."""
    view = {k: partner[k] for k in ("id", "name", "about", "programs")}
    view.update(phone=partner.get("phone") or "", instagram=partner.get("instagram") or "", **media(partner))
    view["orders"] = bool(brand(partner))  # ordered and paid here, not a request
    return view


def brand(partner: dict[str, Any]) -> dict[str, Any] | None:
    return BRANDS.get(partner.get("code") or "")


def media(partner: dict[str, Any]) -> dict[str, Any]:
    """The logo, the photos and the videos, as paths on the server."""
    b = brand(partner)
    if not b:
        return {"logo": None, "cover": None, "dishes": [], "videos": [], "clips": []}
    base = f"/partners/{partner['code']}/"
    return {"logo": base + b["logo"], "cover": base + b["cover"], "dishes": [base + d for d in b["dishes"]],
            "videos": [{"name": v, "src": f"{base}{v}.mp4", "poster": f"{base}{v}.jpg"} for v in b["videos"]],
            "clips": [{"name": c, "src": f"{base}dishes/{c}.mp4", "poster": f"{base}dishes/{c}.jpg"} for c in b["clips"]]}


def quote(partner: dict[str, Any], price: int, days: int, trial_used: bool) -> dict[str, int]:
    """What ``days`` cost, with the partner's offer for them. Prices are whole сум, nothing is rounded up."""
    deal = brand(partner)["deals"][days]
    full = price * days
    percent = 0 if deal.get("once") and trial_used else deal.get("percent", 0)
    total = full * (100 - percent) // 100
    return {"days": days, "full": full, "percent": percent, "total": total, "saved": full - total,
            "cashback": deal.get("cashback", 0), "gift_days": deal.get("gift", 0)}


# ------------------------------------------------------------------ an order's days
def freezes(order: dict[str, Any]) -> list[dict[str, Any]]:
    """[{from, days, kind}]: «freeze», asked by the person, or «hold», while the days were being sold."""
    return json.loads(order.get("freezes") or "[]")


def held_from(order: dict[str, Any]) -> date | None:
    """The deliveries stand still from this day on, for as long as the sale is not settled."""
    return date.fromisoformat(order["held_from"]) if order.get("held_from") else None


def hold_days(order: dict[str, Any], now: datetime | None = None) -> int:
    """How many days the hold has taken by now: the first delivery after it is never earlier than ``earliest_day``."""
    return max(0, (nutr.earliest_day(now) - held_from(order)).days) if order.get("held_from") else 0


def dates(order: dict[str, Any], now: datetime | None = None) -> list[date]:
    """Every delivery day, the frozen ones moved to the end."""
    off = [(date.fromisoformat(f["from"]), f["days"]) for f in freezes(order)]
    if n := hold_days(order, now):
        off.append((held_from(order), n))
    return nutr.schedule(date.fromisoformat(order["start_date"]), order["days"] + order["gift_days"], off)


def last_day(order: dict[str, Any], now: datetime | None = None) -> date:
    return dates(order, now)[-1]


def delivers(order: dict[str, Any], day: date, now: datetime | None = None) -> bool:
    held = held_from(order)
    return not (held and day >= held) and day in dates(order, now)


def left(order: dict[str, Any], now: datetime | None = None) -> list[date]:
    """The days that may still be frozen, given away or sold."""
    return nutr.days_left(dates(order, now), nutr.earliest_day(now)) if order["status"] == ACTIVE else []


def freeze_left(order: dict[str, Any]) -> int:
    used = nutr.frozen_dates([(date.fromisoformat(f["from"]), f["days"]) for f in freezes(order) if f["kind"] == "freeze"])
    return max(0, FREEZE_DAYS_MAX - len(used))


def freeze_problem(order: dict[str, Any], start: date, days: int, now: datetime | None = None) -> str | None:
    """Why these days cannot be frozen: «not_now», «from» or «days»."""
    if order["percent"] or order.get("held_from") or not left(order, now) or not freeze_left(order):
        return "not_now"
    if start not in left(order, now):
        return "from"
    return None if 1 <= days <= freeze_left(order) else "days"


def unfrozen(order: dict[str, Any], now: datetime | None = None) -> list[dict[str, Any]] | None:
    """The freezes with every day still ahead taken off; None: there is none ahead."""
    first, was, out = nutr.earliest_day(now), freezes(order), []
    for f in was:
        n = min(f["days"], max(0, (first - date.fromisoformat(f["from"])).days)) if f["kind"] == "freeze" else f["days"]
        if n:
            out.append({**f, "days": n})
    return out if out != was else None


PERSON = ("name", "phone", "district", "address", "lat", "lng", "comment")


def moves(order: dict[str, Any]) -> list[dict[str, Any]]:
    """Who had the order before: [{until, how, name, phone, ...}]; «until» is the new person's first day."""
    return json.loads(order.get("moves") or "[]")


def resold(order: dict[str, Any]) -> bool:
    return any(m["how"] == "sale" for m in moves(order))


def person_on(order: dict[str, Any], day: date) -> dict[str, Any]:
    """The order with the person who gets the food that day: tomorrow's may be cooked for the one before already."""
    m = next((m for m in moves(order) if day < date.fromisoformat(m["until"])), None)
    return {**order, **{k: m[k] for k in PERSON}} if m else order


def order_status(order: dict[str, Any], today: date) -> str:
    return FINISHED if order["status"] == ACTIVE and last_day(order) < today else order["status"]


async def seed(repo: Any) -> None:
    """The partners made in the code are added once, on show at once. One added turned off by the first version is put
    on show once; after that the switch is the admins'."""
    done = await repo.get_setting(SEEDED_KEY) or []
    items = await repo.get_setting(KEY) or []
    for code, b in BRANDS.items():
        if code in done:
            continue
        if not any(p.get("code") == code for p in items):
            items = clean([*items, {**b["start"], "code": code, "active": True}], await repo.partner_last_id())
            await repo.set_setting(KEY, items)
        done = [*done, code]
        await repo.set_setting(SEEDED_KEY, done)
    shown = await repo.get_setting(SHOWN_KEY) or []
    if set(BRANDS) - set(shown):
        await repo.set_setting(KEY, [{**p, "active": True} if p.get("code") in BRANDS and p["code"] not in shown else p for p in items])
        await repo.set_setting(SHOWN_KEY, sorted(BRANDS))


def on_show(items: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """The partners shown: turned on, with at least one program."""
    return [p for p in items or [] if p.get("active") and p.get("programs")]
