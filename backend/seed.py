"""Idempotent dataset loader for 120 restaurants and 3,000 dishes."""

import json
from pathlib import Path
from sqlalchemy.orm import Session

from backend.config import PROJECT_ROOT
from backend.constants import CITY_CENTROIDS
from backend.db import get_session_factory
from backend.models import Dish, Restaurant, User
from backend.security import hash_password


def seed_database(db: Session, data_dir: Path | None = None) -> tuple[int, int]:
    """Upsert restaurants and dishes from JSON files idempotently.

    Returns (restaurants_count, dishes_count).
    """
    base = data_dir or (PROJECT_ROOT / "data")
    restaurants_data = json.loads((base / "restaurants.json").read_text(encoding="utf-8"))
    dishes_data = json.loads((base / "dishes.json").read_text(encoding="utf-8"))

    existing_r = {r.id: r for r in db.query(Restaurant).all()}
    for item in restaurants_data:
        r = existing_r.get(item["id"])
        if r is None:
            r = Restaurant(id=item["id"])
            db.add(r)
        r.name = item["name"]
        r.city = item["city"]
        r.cuisine = item["cuisine"]
        r.description = item["description"]
        r.lat = float(item["lat"])
        r.lng = float(item["lng"])
        r.rating = float(item["rating"])
        r.open_hours = item["open_hours"]
        r.is_open = bool(item["is_open"])
        r.price_band = int(item["price_band"])

    db.flush()

    existing_d = {d.id: d for d in db.query(Dish).all()}
    for item in dishes_data:
        d = existing_d.get(item["id"])
        if d is None:
            d = Dish(id=item["id"])
            db.add(d)
        d.restaurant_id = item["restaurant_id"]
        d.name = item["name"]
        d.veg_type = item["veg_type"]
        d.jain_friendly = bool(item["jain_friendly"])
        d.spice_level = int(item["spice_level"])
        d.allergens = list(item.get("allergens") or [])
        d.price = int(item["price"])
        d.prep_minutes = int(item["prep_minutes"])
        d.rating = float(item["rating"])

    db.commit()

    # Ensure deterministic non-eval demo login exists for manual / incognito testing
    demo_email = "demo@twiggy.local"
    if db.query(User).filter(User.email == demo_email).first() is None:
        lat, lng = CITY_CENTROIDS["Bengaluru"]
        db.add(
            User(
                email=demo_email,
                name="Demo Foodie",
                password_hash=hash_password("DemoPass!2026"),
                address="12 MG Road, Bengaluru",
                city="Bengaluru",
                lat=lat,
                lng=lng,
                diet="veg",
                allergens=["peanut"],
                default_budget=500,
                is_eval=False,
            )
        )
        db.commit()

    return len(restaurants_data), len(dishes_data)


def main() -> None:
    SessionLocal = get_session_factory()
    with SessionLocal() as db:
        r_count, d_count = seed_database(db)
        print(f"Seeded {r_count} restaurants and {d_count} dishes successfully.")


if __name__ == "__main__":
    main()
