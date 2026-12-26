"""Domain constants, city coordinates, diet/allergen normalization, and fee rules."""

DIETS = ("veg", "jain", "eggetarian", "nonveg")
VEG_TYPES = ("veg", "egg", "nonveg")
ORDER_STATUSES = (
    "PLACED",
    "ACCEPTED",
    "PREPARING",
    "OUT_FOR_DELIVERY",
    "DELIVERED",
    "CANCELLED",
)
CANCELLABLE_STATUSES = ("PLACED", "ACCEPTED")

CANONICAL_ALLERGENS = (
    "dairy",
    "gluten",
    "soy",
    "peanut",
    "tree_nut",
    "egg",
    "shellfish",
)

ALLERGEN_ALIASES: dict[str, str] = {
    "dairy": "dairy",
    "milk": "dairy",
    "lactose": "dairy",
    "gluten": "gluten",
    "wheat": "gluten",
    "soy": "soy",
    "soya": "soy",
    "peanut": "peanut",
    "peanuts": "peanut",
    "groundnut": "peanut",
    "groundnuts": "peanut",
    "tree_nut": "tree_nut",
    "tree_nuts": "tree_nut",
    "treenut": "tree_nut",
    "treenuts": "tree_nut",
    "tree nut": "tree_nut",
    "tree nuts": "tree_nut",
    "nuts": "tree_nut",
    "nut": "tree_nut",
    "cashew": "tree_nut",
    "almond": "tree_nut",
    "egg": "egg",
    "eggs": "egg",
    "shellfish": "shellfish",
    "prawn": "shellfish",
    "prawns": "shellfish",
    "shrimp": "shellfish",
}

# Mean coordinates of the 20 seeded restaurants per city in data/restaurants.json.
CITY_CENTROIDS: dict[str, tuple[float, float]] = {
    "Bengaluru": (12.96801, 77.58710),
    "Chennai": (13.06893, 80.27467),
    "Delhi": (28.62248, 77.21457),
    "Hyderabad": (17.38923, 78.48036),
    "Mumbai": (19.05897, 72.87822),
    "Pune": (18.51159, 73.87447),
}

CITY_ALIASES: dict[str, str] = {
    "bengaluru": "Bengaluru",
    "bangalore": "Bengaluru",
    "chennai": "Chennai",
    "madras": "Chennai",
    "delhi": "Delhi",
    "new delhi": "Delhi",
    "hyderabad": "Hyderabad",
    "mumbai": "Mumbai",
    "bombay": "Mumbai",
    "pune": "Pune",
}

HIGH_VALUE_THRESHOLD_INR = 2000
CONFIRMATION_TTL_MINUTES = 5
SESSION_TTL_HOURS = 72
DEFAULT_TOKEN_TTL_DAYS = 30


def normalize_city(raw_city: str) -> str:
    """Normalize city name or raise ValueError if unsupported."""
    key = raw_city.strip().lower()
    if key in CITY_ALIASES:
        return CITY_ALIASES[key]
    supported = ", ".join(sorted(CITY_CENTROIDS))
    raise ValueError(f"Unsupported city '{raw_city}'. Choose from: {supported}")


def normalize_allergens(raw_allergens: list[str] | None) -> list[str]:
    """Normalize user allergen strings while preserving unknown tokens fail-closed."""
    if not raw_allergens:
        return []
    result: list[str] = []
    seen: set[str] = set()
    for item in raw_allergens:
        cleaned = item.strip().lower()
        if not cleaned:
            continue
        canonical = ALLERGEN_ALIASES.get(cleaned, cleaned.replace(" ", "_"))
        if canonical not in seen:
            seen.add(canonical)
            result.append(canonical)
    return result
