"""«Спортпит»: kitchens that cook and deliver their own meal programs, listed in the «Питание» section.

Repass takes no money and no commission for now: a person picks a partner's program and leaves a request, and the bot
sends it to the partner's Telegram chat (and to the admins). The partner calls back, takes the payment and delivers.
The admins keep the partners and their programs in the Mini App; they are stored in ``settings`` (``KEY``).

Our own SportFit programs stay in the code, hidden while ``SPORTFIT_KEY`` is not true; orders already placed keep
working.
"""
from __future__ import annotations

from typing import Any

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


def clean(items: Any) -> list[dict[str, Any]]:
    """The admins' list, checked and tidied as it will be stored; a new partner (no id) gets the next free one."""
    if not isinstance(items, list) or len(items) > PARTNERS_MAX:
        raise PartnerError("bad_request")
    taken = {x.get("id") for x in items if isinstance(x, dict) and isinstance(x.get("id"), int)}
    next_id = max([i for i in taken if not isinstance(i, bool)] or [0]) + 1
    out: list[dict[str, Any]] = []
    seen: set[int] = set()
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
                "price": _number(p.get("price"), PRICE_MAX, "bad_price", pw),
                "about": _text(p.get("about"), 0, PROGRAM_ABOUT_MAX, "too_long", pw),
            })
        active = raw.get("active", True)
        if not isinstance(active, bool):
            raise PartnerError("bad_request", where)
        out.append({
            "id": pid,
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
    return {k: partner[k] for k in ("id", "name", "about", "programs")}


def on_show(items: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """The partners shown: turned on, with at least one program."""
    return [p for p in items or [] if p.get("active") and p.get("programs")]
