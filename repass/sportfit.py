"""SportFit: the catalogue of the meal subscriptions — the programs, their 14-day menu and the extras.

Everything shown about a program comes from here, nothing is typed into the page:

* ``DEFAULTS``: the programs (internal codes kept: ``ofis``, ``balans``, ``sport``, ``massa`` are in the orders
  already; ``fitness``, ``muscle``, ``mass_pro`` are new), their calories and macros, the meals, the day's price and
  whether they are on sale. «Мышечная масса» and «Масса PRO» have no approved recipes yet: off sale.
* the menu: ``data/sportfit_14d.json`` (the kitchen's file: 14 days, the dishes, the grams of every ingredient, the
  calories, macros, fibre and allergens of each portion). «Фитнес» is «Баланс» with the second snack of «Спорт»
  (the file's ``optional_extra``). Uzbek names of the dishes and ingredients: ``data/sportfit_uz.json``.
* what an admin changed (the Mini App's «Программы и цены»): the prices, on sale or not, and a new menu file —
  kept in ``settings`` and laid over the defaults at start (``load``) and at once when saved.

``PROGRAMS`` is the live dict: ``nutrition.PROGRAMS`` is this very object, so a price set by an admin is what the
next order costs.
"""
from __future__ import annotations

import copy
import json
import logging
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

DATA = Path(__file__).parent / "data"
MENU_FILE = DATA / "sportfit_14d.json"
# A dish's illustration, by its recipe id (D01_lunch.webp): AI-made examples of serving, shown only where the file is.
PHOTO_DIR = Path(__file__).parent / "webapp" / "static" / "nutrition" / "sportfit"
_photos: set[str] | None = None


def photos() -> set[str]:
    """The recipe ids that have an illustration (read once: the files come with the code)."""
    global _photos
    if _photos is None:
        _photos = {f.stem for f in PHOTO_DIR.glob("*.webp")} if PHOTO_DIR.is_dir() else set()
    return _photos
UZ_FILE = DATA / "sportfit_uz.json"
SETTINGS_KEY = "sportfit"          # {"prices": {code: сум}, "active": {code: bool}}
MENU_KEY = "sportfit_menu"         # a menu file an admin uploaded, whole

PRICE_STEP = 100                    # a day's price is a multiple of this: the totals with 5% / 10% off stay whole sums
PRICE_MIN, PRICE_MAX = 10_000, 5_000_000

# The fresh fruit and berries among the file's ingredients (dried fruit apart): «Фрукты и ягоды — N г» of a day.
FRESH_FRUIT = ("banana", "apple", "pear", "orange", "kiwi", "berry", "blue", "grape", "pom", "pers")
SLOTS = ("breakfast", "snack1", "lunch", "snack2", "dinner")  # the order of a day's meals on the page
# The questionnaire's restrictions → the file's allergen flags (an allergen the file names, by ingredient).
ALLERGEN_GROUPS: dict[str, tuple[str, ...]] = {
    "dairy": ("молоко",),
    "fish": ("рыба",),
    "nuts": ("грецкий орех", "миндаль"),
    "eggs": ("яйцо",),
    "gluten": ("пшеница", "овёс"),  # oats: often cross-contaminated, so they count
}


@dataclass(frozen=True)
class Program:
    code: str
    kcal: int
    meals: int
    price_per_day: int  # сум
    protein: int = 0    # g a day
    fat: int = 0
    carbs: int = 0
    fruit_g: int = 0    # fresh fruit and berries, g a day on average
    fiber: int = 0
    active: bool = True  # on sale: off — shown as «в разработке», not sold
    menu: str | None = None  # the file's plan id; «balance+snack2» for «Фитнес»; None: no approved menu yet
    workday: bool = False    # «Офис»: breakfast, lunch and a snack, no dinner — never a whole day's food
    photo: str = ""          # the card's illustration (food/cards/<photo>.jpg)
    preliminary: bool = False  # the price is a first estimate


# The programs, in the order shown. Calories and macros: the brief (they agree with the file's averages; with a
# menu they are taken from it, see _derive).
DEFAULTS: tuple[Program, ...] = (
    Program("ofis", 1200, 3, 125_000, 70, 40, 147, 174, menu="office", workday=True, photo="ofis"),
    Program("balans", 1800, 4, 150_000, 105, 58, 223, 184, menu="balance", photo="balans"),
    Program("fitness", 2150, 5, 175_000, 126, 66, 274, menu="balance+snack2", photo="balans", preliminary=True),
    Program("sport", 2500, 5, 200_000, 144, 80, 313, 261, menu="sport", photo="sport"),
    Program("muscle", 2800, 5, 225_000, 165, 88, 337, active=False, photo="sport", preliminary=True),
    Program("massa", 3200, 5, 250_000, 168, 103, 414, 309, menu="sport_plus", photo="massa"),
    Program("mass_pro", 3500, 6, 285_000, 190, 108, 442, active=False, photo="massa", preliminary=True),
)
PROGRAMS: dict[str, Program] = {}

# Extras to add to a day (a portion of chicken, a fruit box…): the place for them is here; none is sold until its
# grams, macros and price are approved (price None or active False: not offered).
EXTRAS: tuple[dict[str, Any], ...] = (
    {"code": "chicken", "kcal": None, "protein": None, "fat": None, "carbs": None, "price": None, "active": False},
    {"code": "beef", "kcal": None, "protein": None, "fat": None, "carbs": None, "price": None, "active": False},
    {"code": "fish", "kcal": None, "protein": None, "fat": None, "carbs": None, "price": None, "active": False},
    {"code": "rice", "kcal": None, "protein": None, "fat": None, "carbs": None, "price": None, "active": False},
    {"code": "fruit_box", "kcal": None, "protein": None, "fat": None, "carbs": None, "price": None, "active": False},
    {"code": "nut_mix", "kcal": None, "protein": None, "fat": None, "carbs": None, "price": None, "active": False},
    {"code": "protein_snack", "kcal": None, "protein": None, "fat": None, "carbs": None, "price": None, "active": False},
    {"code": "vegetables", "kcal": None, "protein": None, "fat": None, "carbs": None, "price": None, "active": False},
)


def extras_on_sale() -> list[dict[str, Any]]:
    return [x for x in EXTRAS if x["active"] and x["price"] and x["kcal"] is not None]


def with_extras(program: Program, codes: list[str], days: int) -> dict[str, int]:
    """A day of ``program`` with the extras ``codes`` (each once a day): its calories, macros and the price of
    the days, extras included. Only extras on sale count."""
    sale = {x["code"]: x for x in extras_on_sale()}
    chosen = [sale[c] for c in codes if c in sale]
    day = {"kcal": program.kcal, "protein": program.protein, "fat": program.fat, "carbs": program.carbs}
    for x in chosen:
        for k in day:
            day[k] += x[k] or 0
    day["extras_per_day"] = sum(x["price"] for x in chosen)
    day["extras_total"] = day["extras_per_day"] * days
    return day


# ------------------------------------------------------------------ the menu
@dataclass
class Menu:
    data: dict[str, Any]
    uz: dict[str, Any] = field(default_factory=dict)

    @property
    def halal_verified(self) -> bool:
        return self.data.get("halal_verification_status") == "verified"

    @property
    def allergens_verified(self) -> bool:
        return bool(self.data.get("allergen_labels_verified"))

    def plan(self, plan_id: str) -> dict[str, Any] | None:
        return next((p for p in self.data["plans"] if p["id"] == plan_id), None)

    def days(self, menu: str | None) -> list[dict[str, Any]]:
        """The 14 days of a program's menu as the file has them: [{day, portions: [{recipe_id, ingredients_g,
        estimated}]}]; «balance+snack2»: «Баланс» with the extra snack of each day added."""
        if not menu:
            return []
        if menu == "balance+snack2":
            base, extra = self.plan("balance"), self.data.get("optional_extra") or {}
            if not base or not extra:
                return []
            by_day = {d["day"]: d for d in extra.get("days", [])}
            source = self.plan(extra.get("portion_plan_id", "sport"))
            out = []
            for d in base["days"]:
                portions = list(d["portions"])
                snack = by_day.get(d["day"])
                if snack and source:
                    sday = next((x for x in source["days"] if x["day"] == d["day"]), None)
                    p = next((x for x in (sday or {}).get("portions", []) if x["recipe_id"] == snack["recipe_id"]), None)
                    if p:
                        portions.append(p)
                out.append({"day": d["day"], "portions": portions})
            return out
        plan = self.plan(menu)
        return [{"day": d["day"], "portions": d["portions"]} for d in plan["days"]] if plan else []

    def ingredient_name(self, iid: str, lang: str) -> str:
        if lang == "uz" and iid in self.uz.get("ingredients", {}):
            return self.uz["ingredients"][iid]
        return self.data["ingredients"].get(iid, {}).get("name", iid)

    def recipe_name(self, rid: str, lang: str) -> str:
        if lang == "uz" and rid in self.uz.get("recipes", {}):
            return self.uz["recipes"][rid]
        return self.data["recipes"].get(rid, {}).get("name", rid)

    def allergen_name(self, flag: str, lang: str) -> str:
        return self.uz.get("allergens", {}).get(flag, flag) if lang == "uz" else flag

    def portion_allergens(self, portion: dict[str, Any]) -> list[str]:
        """By ingredient (the recipe's own list may lag behind a changed portion)."""
        ing = self.data["ingredients"]
        flags = {a for iid in portion["ingredients_g"] for a in ing.get(iid, {}).get("allergen_flags", [])}
        flags |= set(self.data["recipes"].get(portion["recipe_id"], {}).get("allergen_flags", []))
        return sorted(flags)


def _sum(portions: list[dict[str, Any]], key: str) -> float:
    return sum(p["estimated"].get(key, 0) for p in portions)


def _fruit(portions: list[dict[str, Any]]) -> float:
    return sum(g for p in portions for iid, g in p["ingredients_g"].items() if iid in FRESH_FRUIT)


def day_view(menu: Menu, day: dict[str, Any], lang: str) -> dict[str, Any]:
    """One day of a program for the page: its totals (summed before rounding) and its dishes."""
    portions = sorted(day["portions"], key=lambda p: SLOTS.index(menu.data["recipes"].get(p["recipe_id"], {}).get("slot", "dinner"))
                      if menu.data["recipes"].get(p["recipe_id"], {}).get("slot") in SLOTS else len(SLOTS))
    dishes = []
    for p in portions:
        rec = menu.data["recipes"].get(p["recipe_id"], {})
        e = p["estimated"]
        dishes.append({
            "id": p["recipe_id"], "slot": rec.get("slot", ""), "name": menu.recipe_name(p["recipe_id"], lang),
            "photo": p["recipe_id"] in photos(), "protein1": round(e.get("protein_g", 0), 1),
            "weight": round(e.get("component_mass_g", 0)), "kcal": round(e.get("kcal", 0)),
            "protein": round(e.get("protein_g", 0)), "fat": round(e.get("fat_g", 0)),
            "carbs": round(e.get("carbohydrate_total_g", 0)), "fiber": round(e.get("fiber_g", 0)),
            "ingredients": [{"name": menu.ingredient_name(iid, lang), "g": g} for iid, g in p["ingredients_g"].items()
                            if iid != "water"],
            "allergens": [menu.allergen_name(a, lang) for a in menu.portion_allergens(p)],
            "allergen_keys": menu.portion_allergens(p),
        })
    keys = sorted({a for d in dishes for a in d["allergen_keys"]})
    # the day's totals as the kitchen computed them (before rounding the dishes); summed only for a made-up day (Fitness)
    est = day.get("estimated") or {}
    total = lambda key: est[key] if key in est else _sum(portions, key)  # noqa: E731
    return {"day": day["day"], "meals": len(dishes),
            "kcal": round(total("kcal")), "protein": round(total("protein_g")),
            "fat": round(total("fat_g")), "carbs": round(total("carbohydrate_total_g")),
            "fiber": round(total("fiber_g")), "fruit_g": round(_fruit(portions)),
            "allergens": [menu.allergen_name(a, lang) for a in keys], "allergen_keys": keys, "dishes": dishes}


def menu_view(code: str, lang: str) -> dict[str, Any] | None:
    """A program's 14 days for the page; None: no approved menu."""
    p = PROGRAMS.get(code)
    if not p or not p.menu:
        return None
    days = [day_view(MENU, d, lang) for d in MENU.days(p.menu)]
    if not days:
        return None
    return {"code": code, "days": days, "halal_verified": MENU.halal_verified, "allergens_verified": MENU.allergens_verified,
            "groups": {g: list(flags) for g, flags in ALLERGEN_GROUPS.items()},  # the filter: a group → the flags
            "notes": MENU.data.get("usage_notes", []) if lang == "ru" else []}


def days_with(code: str, group: str) -> int:
    """How many of a program's menu days have an allergen of ``group`` (the questionnaire's restriction)."""
    p = PROGRAMS.get(code)
    flags = set(ALLERGEN_GROUPS.get(group, ()))
    if not p or not p.menu or not flags:
        return 0
    return sum(1 for d in MENU.days(p.menu) if flags & {a for x in d["portions"] for a in MENU.portion_allergens(x)})


def _derive(p: Program, menu: Menu) -> Program:
    """Calories, macros, fruit and fibre from the menu's 14 days (their average), the brief's figures without one.
    The calories shown: the plan's target, or the average to the ten (Фитнес: ~2 150)."""
    days = menu.days(p.menu)
    if not days:
        return p
    n = len(days)
    avg = lambda key: sum(_sum(d["portions"], key) for d in days) / n  # noqa: E731
    plan = menu.plan(p.menu) if p.menu and "+" not in p.menu else None
    kcal = int(plan["target_kcal_per_set"]) if plan and plan.get("target_kcal_per_set") else int(round(avg("kcal"), -1))
    return replace(p, kcal=kcal, protein=round(avg("protein_g")), fat=round(avg("fat_g")),
                   carbs=round(avg("carbohydrate_total_g")), fiber=round(avg("fiber_g")),
                   fruit_g=round(sum(_fruit(d["portions"]) for d in days) / n),
                   meals=max(len(d["portions"]) for d in days))


def check_menu(data: Any) -> str | None:
    """A menu file an admin uploads: None if it may be used, else what is wrong (in Russian: admins read it)."""
    try:
        if not isinstance(data, dict):
            return "это не объект JSON"
        recipes, ingredients = data["recipes"], data["ingredients"]
        plans = {p["id"]: p for p in data["plans"]}
        for need in ("office", "balance", "sport", "sport_plus"):
            if need not in plans:
                return f"нет программы {need}"
        for p in plans.values():
            if len(p["days"]) != 14:
                return f"в программе {p['id']} не 14 дней"
            for d in p["days"]:
                for x in d["portions"]:
                    if x["recipe_id"] not in recipes:
                        return f"нет блюда {x['recipe_id']} (программа {p['id']}, день {d['day']})"
                    for iid in x["ingredients_g"]:
                        if iid not in ingredients:
                            return f"нет ингредиента {iid} (блюдо {x['recipe_id']})"
                    for k in ("kcal", "protein_g", "fat_g", "carbohydrate_total_g"):
                        float(x["estimated"][k])
    except (KeyError, TypeError, ValueError) as e:
        return f"не хватает поля или неверное значение: {e}"
    return None


def _read(path: Path) -> dict[str, Any]:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


MENU = Menu(_read(MENU_FILE), _read(UZ_FILE))


def apply(overrides: dict[str, Any] | None = None, menu: dict[str, Any] | None = None) -> None:
    """Lay an admin's changes over the defaults; the live dict is changed in place."""
    global MENU
    if menu is not None:
        MENU = Menu(menu, MENU.uz)
    o = overrides or {}
    prices, active = o.get("prices") or {}, o.get("active") or {}
    built = {}
    for p in DEFAULTS:
        q = _derive(p, MENU)
        if isinstance(prices.get(p.code), int):
            q = replace(q, price_per_day=prices[p.code])
        if p.code in active and isinstance(active[p.code], bool):
            # nothing without a menu goes on sale
            q = replace(q, active=active[p.code] and bool(MENU.days(q.menu)))
        built[p.code] = q
    PROGRAMS.clear()
    PROGRAMS.update(built)


async def load(repo) -> None:
    """At start: the admin's prices, on-sale switches and uploaded menu, if any."""
    menu = await repo.get_setting(MENU_KEY)
    if menu is not None and check_menu(menu):
        log.warning("the uploaded SportFit menu is not valid any more, the bundled one is used")
        menu = None
    apply(await repo.get_setting(SETTINGS_KEY), copy.deepcopy(menu) if menu is not None else _read(MENU_FILE))


apply()
