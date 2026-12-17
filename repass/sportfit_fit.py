"""«Подобрать питание для меня»: a first estimate of a person's daily energy and protein, and the SportFit program
nearest to it. Only an estimate — a nutritionist is to check the figures below before they are trusted; every
coefficient is here, at the top, for them to change.

The method:
1. Resting energy (BMR): Mifflin–St Jeor —  10·weight + 6.25·height − 5·age + 5 (men) / −161 (women).
2. Everyday life without the training: BMR × the activity factor of the job and the day (``DAILY_PAL``; sedentary
   1.2 … heavy physical work 1.7). The training is not in these factors.
3. The training, apart (so it is never counted twice): the sessions a week × their hours × (MET − 1) × weight, as a
   daily average. (MET − 1: the resting part is in the BMR already.)
4. The goal: −15% to lose weight, −10% to lose fat keeping the muscle, +10% to gain muscle, 0 to keep. Never below
   the BMR.
5. Protein: grams a kilogram by the goal and whether the person trains (``PROTEIN``); with a BMI over 30 the weight
   of a BMI of 27 is used, not the whole weight.
6. The program: of those on sale for a whole day (never «Офис» — it has no dinner), the nearest in calories, if it is
   within ``MATCH_LIMIT``; else none fits: a person is offered an individual choice. «Только на рабочий день»: «Офис»,
   with the share of the day's need it covers.

Not given automatically: under 18, with medical contraindications, with food restrictions or allergies (the menu has
milk, fish, nuts, eggs and wheat on most days) — the need is still estimated, the choice is left to a person.
Nothing is stored: the answers stay on the page; the server computes and forgets.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .sportfit import ALLERGEN_GROUPS, PROGRAMS, days_with

SEX = ("male", "female")
AGE = (14, 100)        # asked; under ADULT no program is given
ADULT = 18
HEIGHT = (120, 230)    # cm
WEIGHT = (35, 250)     # kg

GOALS = ("lose", "maintain", "gain", "recomp", "form")
GOAL_ADJUST = {"lose": -0.15, "maintain": 0.0, "gain": 0.10, "recomp": -0.10, "form": 0.0}

# The kind of training: MET (Compendium of Physical Activities, typical values for an hour of it).
SPORTS = {"none": 0.0, "fitness": 5.5, "gym": 5.0, "bodybuilding": 6.0, "crossfit": 8.0, "running": 9.0,
          "football": 7.0, "swimming": 7.0, "martial": 7.5, "other": 6.0}
SESSIONS = {"0": 0.0, "1-2": 1.5, "3-4": 3.5, "5-6": 5.5, "7": 7.0}     # a week
DURATION = {"lt30": 0.4, "30-60": 0.75, "60-90": 1.25, "gt90": 1.75}   # hours a session
DAILY_PAL = {"sedentary": 1.2, "moderate": 1.35, "active": 1.5, "heavy": 1.7}  # life without the training

# Protein, g a kg: (no training, training)
PROTEIN = {"lose": (1.2, 1.8), "maintain": (1.0, 1.4), "gain": (1.4, 1.8), "recomp": (1.4, 2.0), "form": (1.2, 1.6)}
PROTEIN_BMI_CAP = 30.0   # above it, protein is counted on the weight of PROTEIN_BMI_REF
PROTEIN_BMI_REF = 27.0

RESTRICTIONS = ("dairy", "fish", "nuts", "eggs", "gluten", "other", "medical")
FORMATS = ("day", "workday")
MATCH_LIMIT = 0.12       # a program further than 12% from the need does not fit
KCAL_ROUND = 10


class FitError(ValueError):
    def __init__(self, field: str):
        super().__init__(field)
        self.field = field


@dataclass(frozen=True)
class Answers:
    sex: str
    age: int
    height: int
    weight: float
    goal: str
    sport: str
    sessions: str
    duration: str
    daily: str
    restrictions: tuple[str, ...]
    format: str

    @classmethod
    def parse(cls, body: dict[str, Any]) -> "Answers":
        def num(key: str, lo: float, hi: float, kind=int):
            v = body.get(key)
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= hi:
                raise FitError(key)
            return kind(v)

        def one(key: str, allowed) -> str:
            v = body.get(key)
            if v not in allowed:
                raise FitError(key)
            return v

        r = body.get("restrictions") or []
        if not isinstance(r, list) or any(x not in RESTRICTIONS for x in r):
            raise FitError("restrictions")
        return cls(sex=one("sex", SEX), age=num("age", *AGE), height=num("height", *HEIGHT),
                   weight=num("weight", *WEIGHT, kind=float), goal=one("goal", GOALS), sport=one("sport", SPORTS),
                   sessions=one("sessions", SESSIONS), duration=one("duration", DURATION), daily=one("daily", DAILY_PAL),
                   restrictions=tuple(dict.fromkeys(r)), format=one("format", FORMATS))


def bmr(a: Answers) -> float:
    return 10 * a.weight + 6.25 * a.height - 5 * a.age + (5 if a.sex == "male" else -161)


def trains(a: Answers) -> bool:
    return a.sport != "none" and SESSIONS[a.sessions] > 0


def training_kcal(a: Answers) -> float:
    """The training's own energy, a day on average (not in DAILY_PAL)."""
    if not trains(a):
        return 0.0
    return (SPORTS[a.sport] - 1) * a.weight * DURATION[a.duration] * SESSIONS[a.sessions] / 7


def need(a: Answers) -> dict[str, int]:
    base = bmr(a)
    tdee = base * DAILY_PAL[a.daily] + training_kcal(a)
    kcal = max(base, tdee * (1 + GOAL_ADJUST[a.goal]))
    bmi = a.weight / (a.height / 100) ** 2
    weight = PROTEIN_BMI_REF * (a.height / 100) ** 2 if bmi > PROTEIN_BMI_CAP else a.weight
    protein = PROTEIN[a.goal][1 if trains(a) else 0] * weight
    return {"bmr": round(base), "tdee": round(tdee), "kcal": int(round(kcal / KCAL_ROUND) * KCAL_ROUND),
            "protein": round(protein), "training": round(training_kcal(a)), "bmi": round(bmi, 1)}


def _program(code: str) -> dict[str, Any]:
    p = PROGRAMS[code]
    return {"code": p.code, "kcal": p.kcal, "protein": p.protein, "fat": p.fat, "carbs": p.carbs, "meals": p.meals}


def recommend(a: Answers) -> dict[str, Any]:
    """{status, need, program?, kcal_match?, protein_match?, alternatives, restrictions}: status «ok» — a program;
    «none» — nothing on sale is near the need; «minor», «medical», «restrictions» — no automatic choice."""
    n = need(a)
    out: dict[str, Any] = {"need": n, "program": None, "alternatives": []}
    if a.age < ADULT:
        return {**out, "status": "minor"}
    if "medical" in a.restrictions:
        return {**out, "status": "medical"}
    on_sale = [p for p in PROGRAMS.values() if p.active]
    if a.format == "workday":
        office = next((p for p in on_sale if p.workday), None)
        if not office:
            return {**out, "status": "none"}
        pick, share = office, office.kcal / n["kcal"]
    else:
        full = sorted((p for p in on_sale if not p.workday), key=lambda p: abs(p.kcal - n["kcal"]))
        if not full or abs(full[0].kcal - n["kcal"]) / n["kcal"] > MATCH_LIMIT:
            soon = [p.code for p in PROGRAMS.values() if not p.active and not p.workday
                    and abs(p.kcal - n["kcal"]) / n["kcal"] <= MATCH_LIMIT]
            return {**out, "status": "none", "soon": soon}
        pick, share = full[0], None
        out["alternatives"] = [p.code for p in full[1:3] if abs(p.kcal - n["kcal"]) / n["kcal"] <= MATCH_LIMIT * 2]
    out.update(program=_program(pick.code),
               kcal_match=round(100 - abs(pick.kcal - n["kcal"]) * 100 / n["kcal"]) if share is None else None,
               day_share=round(share * 100) if share is not None else None,
               protein_match=round(pick.protein * 100 / n["protein"]) if n["protein"] else None)
    food = [r for r in a.restrictions if r in ALLERGEN_GROUPS or r == "other"]
    if food:  # the need and the nearest program are shown, the choice is a person's
        out["restrictions"] = {r: days_with(pick.code, r) for r in food if r in ALLERGEN_GROUPS}
        return {**out, "status": "restrictions"}
    return {**out, "status": "ok"}
