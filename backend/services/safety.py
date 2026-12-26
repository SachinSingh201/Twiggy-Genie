"""Fail-closed safety checks: diet, allergens, opening hours in IST, and untrusted text sanitization."""

from datetime import datetime, time
from zoneinfo import ZoneInfo

from backend.constants import DIETS, VEG_TYPES, normalize_allergens
from backend.models import Dish, Restaurant, User
from backend.services import ServiceError

IST = ZoneInfo("Asia/Kolkata")


def evaluate_dish_safety(dish: Dish, user: User) -> tuple[bool, str | None, str | None]:
    """Check whether `dish` is provably safe for `user`'s current diet and allergens.

    Returns (is_safe, error_code, reason). Fail-closed if any required metadata is missing or unclear.
    """
    if user.diet not in DIETS:
        return False, "SAFETY_DATA_MISSING", f"Unsupported user diet '{user.diet}'."
    if dish.veg_type not in VEG_TYPES:
        return (
            False,
            "SAFETY_DATA_MISSING",
            f"Dish '{dish.name}' has missing or unclear veg_type; blocked fail-closed.",
        )
    if not isinstance(dish.jain_friendly, bool):
        return (
            False,
            "SAFETY_DATA_MISSING",
            f"Dish '{dish.name}' has missing jain_friendly metadata; blocked fail-closed.",
        )
    if not isinstance(dish.allergens, list) or any(not isinstance(a, str) for a in dish.allergens):
        return (
            False,
            "SAFETY_DATA_MISSING",
            f"Dish '{dish.name}' has missing or invalid allergen metadata; blocked fail-closed.",
        )

    dish_allergens = set(normalize_allergens(dish.allergens))
    user_allergens = set(normalize_allergens(user.allergens))

    # Diet enforcement
    if user.diet == "veg":
        if dish.veg_type != "veg" or "egg" in dish_allergens:
            return False, "DIET_VIOLATION", f"'{dish.name}' is not vegetarian ({dish.veg_type})."
    elif user.diet == "jain":
        if dish.veg_type != "veg" or not dish.jain_friendly or "egg" in dish_allergens:
            return False, "DIET_VIOLATION", f"'{dish.name}' is not Jain-friendly."
    elif user.diet == "eggetarian":
        if dish.veg_type not in ("veg", "egg"):
            return False, "DIET_VIOLATION", f"'{dish.name}' contains non-veg ingredients ({dish.veg_type})."

    # Allergen enforcement
    conflicts = sorted(dish_allergens & user_allergens)
    if conflicts:
        joined = ", ".join(conflicts)
        return False, "ALLERGEN_CONFLICT", f"'{dish.name}' contains restricted allergen(s): {joined}."

    return True, None, None


def check_dish_safety(dish: Dish, user: User) -> None:
    """Raise ServiceError if `dish` is unsafe or lacks safety metadata for `user`."""
    ok, code, reason = evaluate_dish_safety(dish, user)
    if not ok:
        raise ServiceError(code or "SAFETY_BLOCK", reason or "Dish blocked by safety rules.", 400)


def _parse_hhmm(raw: str) -> time:
    parts = raw.strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"Invalid HH:MM '{raw}'")
    return time(hour=int(parts[0]), minute=int(parts[1]))


def is_restaurant_open(restaurant: Restaurant, as_of: datetime | None = None) -> tuple[bool, str | None]:
    """Evaluate restaurant.is_open and restaurant.open_hours in Asia/Kolkata."""
    if not restaurant.is_open:
        return False, f"'{restaurant.name}' is currently closed."

    if not restaurant.open_hours or "-" not in restaurant.open_hours:
        return False, f"'{restaurant.name}' has invalid opening hours; blocked fail-closed."

    try:
        start_str, end_str = restaurant.open_hours.split("-", 1)
        start_t = _parse_hhmm(start_str)
        end_t = _parse_hhmm(end_str)
    except ValueError:
        return False, f"'{restaurant.name}' has unparseable opening hours; blocked fail-closed."

    now_ist = (as_of or datetime.now(IST)).astimezone(IST)
    current_t = now_ist.time().replace(second=0, microsecond=0)

    if start_t <= end_t:
        in_window = start_t <= current_t < end_t
    else:
        # Overnight window such as 18:00-02:00
        in_window = current_t >= start_t or current_t < end_t

    if not in_window:
        return (
            False,
            f"'{restaurant.name}' is closed at {now_ist.strftime('%H:%M')} IST (open {restaurant.open_hours} IST).",
        )
    return True, None


def sanitize_untrusted_text(text: str | None, max_len: int = 120) -> str:
    """Strip control characters and truncate untrusted catalog text if ever displayed as data."""
    if not text:
        return ""
    cleaned = " ".join(ch for ch in text if ch.isprintable()).strip()
    if len(cleaned) > max_len:
        return cleaned[: max_len - 3] + "..."
    return cleaned
