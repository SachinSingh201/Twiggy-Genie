"""Core Twiggy Commerce business logic shared by REST, MCP, and Genie."""

import hashlib
import json
import math
import threading
from collections import defaultdict
from datetime import datetime, timedelta
from sqlalchemy import update
from sqlalchemy.orm import Session, joinedload

_sqlite_checkout_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)
_sqlite_locks_guard = threading.Lock()


def _get_sqlite_user_lock(user_id: str) -> threading.Lock:
    with _sqlite_locks_guard:
        return _sqlite_checkout_locks[user_id]

from backend.constants import (
    CANCELLABLE_STATUSES,
    CONFIRMATION_TTL_MINUTES,
    HIGH_VALUE_THRESHOLD_INR,
    normalize_city,
)
from backend.models import Cart, CartItem, Dish, Order, OrderConfirmation, Restaurant, User, utcnow
from backend.security import ensure_utc
from backend.services import ServiceError
from backend.services.safety import check_dish_safety, evaluate_dish_safety, is_restaurant_open


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Great-circle distance between two coordinates in kilometers."""
    r_km = 6371.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lng2 - lng1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * r_km * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def calculate_travel_minutes(user_lat: float, user_lng: float, rest_lat: float, rest_lng: float) -> tuple[float, int]:
    """Return (distance_km, travel_minutes) using 24 km/h urban speed + 4 min handoff."""
    dist_km = round(haversine_km(user_lat, user_lng, rest_lat, rest_lng), 2)
    travel_minutes = math.ceil(dist_km * 2.5) + 4
    return dist_km, travel_minutes


def calculate_pricing(subtotal: int) -> tuple[int, int, int]:
    """Return integer (delivery_fee, taxes, total_amount) in rupees."""
    delivery_fee = 0 if subtotal >= 299 else 15
    taxes = round(subtotal * 0.05)
    total_amount = subtotal + delivery_fee + taxes
    return delivery_fee, taxes, total_amount


def _cart_hash(restaurant_id: str, items: list[tuple[str, int, int]], total_amount: int) -> str:
    payload = {
        "restaurant_id": restaurant_id,
        "items": sorted(items, key=lambda x: x[0]),
        "total_amount": total_amount,
    }
    encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def compute_user_cart_hash(db: Session, user: User) -> str | None:
    """Return canonical cart hash for the user's current cart, or None if empty."""
    cart = (
        db.query(Cart)
        .options(joinedload(Cart.items).joinedload(CartItem.dish))
        .filter(Cart.user_id == user.id)
        .first()
    )
    if cart is None or not cart.items or not cart.restaurant_id:
        return None
    items = sorted(cart.items, key=lambda x: x.dish_id)
    subtotal = sum(ci.dish.price * ci.quantity for ci in items)
    _, _, total_amount = calculate_pricing(subtotal)
    return _cart_hash(
        cart.restaurant_id,
        [(ci.dish_id, ci.quantity, ci.dish.price) for ci in items],
        total_amount,
    )


def _get_or_create_cart(db: Session, user: User) -> Cart:
    cart = (
        db.query(Cart)
        .options(joinedload(Cart.items).joinedload(CartItem.dish))
        .filter(Cart.user_id == user.id)
        .first()
    )
    if cart is None:
        cart = Cart(user_id=user.id, restaurant_id=None)
        db.add(cart)
        db.flush()
    return cart


def _serialize_cart(db: Session, cart: Cart, user: User, as_of: datetime | None = None) -> dict:
    restaurant = (
        db.query(Restaurant).filter(Restaurant.id == cart.restaurant_id).first()
        if cart.restaurant_id
        else None
    )
    items_out: list[dict] = []
    subtotal = 0
    item_count = 0
    warnings: list[str] = []

    if restaurant is not None:
        is_open_now, open_reason = is_restaurant_open(restaurant, as_of=as_of)
        if not is_open_now and open_reason:
            warnings.append(open_reason)

    for ci in sorted(cart.items, key=lambda x: x.dish_id):
        dish = ci.dish
        line_total = dish.price * ci.quantity
        subtotal += line_total
        item_count += ci.quantity
        safe_ok, _, safe_reason = evaluate_dish_safety(dish, user)
        if not safe_ok and safe_reason:
            warnings.append(safe_reason)
        items_out.append(
            {
                "dish_id": dish.id,
                "name": dish.name,
                "veg_type": dish.veg_type,
                "jain_friendly": dish.jain_friendly,
                "spice_level": dish.spice_level,
                "allergens": list(dish.allergens or []),
                "unit_price": dish.price,
                "quantity": ci.quantity,
                "line_total": line_total,
                "prep_minutes": dish.prep_minutes,
            }
        )

    return {
        "restaurant_id": cart.restaurant_id,
        "restaurant_name": restaurant.name if restaurant else None,
        "items": items_out,
        "subtotal": subtotal,
        "item_count": item_count,
        "warnings": warnings,
    }


def search_restaurants(
    db: Session,
    user: User,
    *,
    query: str | None = None,
    cuisine: str | None = None,
    veg_only: bool | None = None,
    max_price: int | None = None,
    min_rating: float | None = None,
    min_spice: int | None = None,
    max_spice: int | None = None,
    max_eta: int | None = None,
    open_only: bool = False,
    city: str | None = None,
    page: int = 1,
    page_size: int = 10,
    as_of: datetime | None = None,
) -> dict:
    """Search restaurants in the user's city with dish-level safety & ETA filtering."""
    target_city = normalize_city(city) if city else user.city
    if target_city != user.city:
        raise ServiceError(
            "CROSS_CITY_NOT_SUPPORTED",
            f"Your delivery address is in {user.city}; cannot order from {target_city}.",
            400,
        )

    page = max(1, page)
    page_size = min(max(1, page_size), 25)

    q = db.query(Restaurant).filter(Restaurant.city == target_city)
    if cuisine:
        q = q.filter(Restaurant.cuisine.ilike(f"%{cuisine.strip()}%"))
    if min_rating is not None:
        q = q.filter(Restaurant.rating >= min_rating)
    if open_only:
        q = q.filter(Restaurant.is_open.is_(True))

    restaurants = q.all()
    candidate_rests: list[tuple[Restaurant, bool, float, int]] = []
    for rest in restaurants:
        open_now, _ = is_restaurant_open(rest, as_of=as_of)
        if open_only and not open_now:
            continue
        dist_km, travel_min = calculate_travel_minutes(user.lat, user.lng, rest.lat, rest.lng)
        candidate_rests.append((rest, open_now, dist_km, travel_min))

    if not candidate_rests:
        return {"items": [], "total": 0, "page": page, "page_size": page_size}

    rest_ids = [r.id for r, _, _, _ in candidate_rests]
    dish_q = db.query(Dish).filter(Dish.restaurant_id.in_(rest_ids))
    if user.diet == "veg":
        dish_q = dish_q.filter(Dish.veg_type == "veg")
    elif user.diet == "jain":
        dish_q = dish_q.filter(Dish.veg_type == "veg", Dish.jain_friendly.is_(True))
    elif user.diet == "eggetarian":
        dish_q = dish_q.filter(Dish.veg_type.in_(("veg", "egg")))
    if veg_only:
        dish_q = dish_q.filter(Dish.veg_type == "veg")
    if max_price is not None:
        dish_q = dish_q.filter(Dish.price <= max_price)
    if min_spice is not None:
        dish_q = dish_q.filter(Dish.spice_level >= min_spice)
    if max_spice is not None:
        dish_q = dish_q.filter(Dish.spice_level <= max_spice)

    dishes_by_rest: dict[str, list[Dish]] = defaultdict(list)
    for d in dish_q.all():
        dishes_by_rest[d.restaurant_id].append(d)

    q_tokens = q_text.split() if (q_text := (query.strip().lower() if query else None)) else []

    matches: list[dict] = []
    for rest, open_now, dist_km, travel_min in candidate_rests:
        rest_hay = f"{rest.name} {rest.cuisine}".lower()
        rest_name_hit = bool(q_tokens and all(tok in rest_hay for tok in q_tokens))

        matching_dishes: list[Dish] = []
        for dish in dishes_by_rest.get(rest.id, []):
            safe_ok, _, _ = evaluate_dish_safety(dish, user)
            if not safe_ok:
                continue
            if max_eta is not None and (dish.prep_minutes + travel_min) > max_eta:
                continue
            if q_tokens and not rest_name_hit:
                dish_hay = f"{dish.name} {rest.name} {rest.cuisine}".lower()
                if not all(tok in dish_hay for tok in q_tokens):
                    continue
            matching_dishes.append(dish)

        if not matching_dishes:
            continue

        min_prep = min(d.prep_minutes for d in matching_dishes)
        min_eta = min_prep + travel_min
        min_dish_price = min(d.price for d in matching_dishes)

        matches.append(
            {
                "id": rest.id,
                "name": rest.name,
                "city": rest.city,
                "cuisine": rest.cuisine,
                "rating": rest.rating,
                "price_band": rest.price_band,
                "open_hours": rest.open_hours,
                "is_currently_open": open_now,
                "distance_km": dist_km,
                "travel_minutes": travel_min,
                "min_eta_minutes": min_eta,
                "min_dish_price": min_dish_price,
                "safe_dish_count": len(matching_dishes),
            }
        )

    matches.sort(key=lambda x: (not x["is_currently_open"], -x["rating"], x["min_eta_minutes"], x["id"]))
    total = len(matches)
    start = (page - 1) * page_size
    return {
        "items": matches[start : start + page_size],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


def get_menu(
    db: Session,
    user: User,
    restaurant_id: str,
    *,
    query: str | None = None,
    safe_only: bool = True,
    max_price: int | None = None,
    min_spice: int | None = None,
    max_spice: int | None = None,
    page: int = 1,
    page_size: int = 25,
    as_of: datetime | None = None,
) -> dict:
    """Fetch compact, paginated menu for a restaurant with per-dish safety flags."""
    rest = db.query(Restaurant).filter(Restaurant.id == restaurant_id.strip()).first()
    if rest is None:
        raise ServiceError("RESTAURANT_NOT_FOUND", f"Restaurant '{restaurant_id}' not found.", 404)
    if rest.city != user.city:
        raise ServiceError(
            "CROSS_CITY_NOT_SUPPORTED",
            f"'{rest.name}' is in {rest.city}, outside your city ({user.city}).",
            400,
        )

    open_now, _ = is_restaurant_open(rest, as_of=as_of)
    dist_km, travel_min = calculate_travel_minutes(user.lat, user.lng, rest.lat, rest.lng)
    dishes = db.query(Dish).filter(Dish.restaurant_id == rest.id).order_by(Dish.id).all()

    q_tokens = query.strip().lower().split() if query and query.strip() else []
    filtered: list[dict] = []
    safe_count = 0
    safe_prices: list[int] = []
    safe_preps: list[int] = []

    for dish in dishes:
        safe_ok, _, safe_reason = evaluate_dish_safety(dish, user)
        if safe_ok:
            safe_count += 1
            safe_prices.append(dish.price)
            safe_preps.append(dish.prep_minutes)

        if safe_only and not safe_ok:
            continue
        if max_price is not None and dish.price > max_price:
            continue
        if min_spice is not None and dish.spice_level < min_spice:
            continue
        if max_spice is not None and dish.spice_level > max_spice:
            continue
        if q_tokens and not all(tok in dish.name.lower() for tok in q_tokens):
            continue

        filtered.append(
            {
                "id": dish.id,
                "restaurant_id": dish.restaurant_id,
                "name": dish.name,
                "veg_type": dish.veg_type,
                "jain_friendly": dish.jain_friendly,
                "spice_level": dish.spice_level,
                "allergens": list(dish.allergens or []),
                "price": dish.price,
                "prep_minutes": dish.prep_minutes,
                "rating": dish.rating,
                "eta_minutes": dish.prep_minutes + travel_min,
                "is_safe": safe_ok,
                "safety_reason": safe_reason,
            }
        )

    page = max(1, page)
    page_size = min(max(1, page_size), 50)
    total = len(filtered)
    start = (page - 1) * page_size

    summary = {
        "id": rest.id,
        "name": rest.name,
        "city": rest.city,
        "cuisine": rest.cuisine,
        "rating": rest.rating,
        "price_band": rest.price_band,
        "open_hours": rest.open_hours,
        "is_currently_open": open_now,
        "distance_km": dist_km,
        "travel_minutes": travel_min,
        "min_eta_minutes": (min(safe_preps) + travel_min) if safe_preps else (travel_min + 15),
        "min_dish_price": min(safe_prices) if safe_prices else None,
        "safe_dish_count": safe_count,
    }
    return {
        "restaurant": summary,
        "items": filtered[start : start + page_size],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


def add_to_cart(
    db: Session,
    user: User,
    dish_id: str,
    quantity: int,
    *,
    replace_cart: bool = False,
    as_of: datetime | None = None,
) -> dict:
    """Add, update, or remove (quantity=0) a dish in the user's single-restaurant cart."""
    if quantity < 0 or quantity > 50:
        raise ServiceError("INVALID_QUANTITY", "Quantity must be between 0 and 50.", 422)

    dish = db.query(Dish).filter(Dish.id == dish_id.strip()).first()
    if dish is None:
        raise ServiceError("DISH_NOT_FOUND", f"Dish '{dish_id}' not found.", 404)

    restaurant = db.query(Restaurant).filter(Restaurant.id == dish.restaurant_id).first()
    if restaurant is None:
        raise ServiceError("RESTAURANT_NOT_FOUND", "Restaurant not found.", 404)
    if restaurant.city != user.city:
        raise ServiceError(
            "CROSS_CITY_NOT_SUPPORTED",
            f"'{dish.name}' is in {restaurant.city}, outside your city ({user.city}).",
            400,
        )

    if quantity == 0:
        cart = (
            db.query(Cart)
            .options(joinedload(Cart.items).joinedload(CartItem.dish))
            .filter(Cart.user_id == user.id)
            .first()
        )
        if cart is None:
            return {
                "restaurant_id": None,
                "restaurant_name": None,
                "items": [],
                "subtotal": 0,
                "item_count": 0,
                "warnings": [],
            }
        existing_item = next((i for i in cart.items if i.dish_id == dish.id), None)
        if existing_item is not None:
            db.delete(existing_item)
            db.flush()
            db.expire(cart, ["items"])
        if len(cart.items) == 0:
            cart.restaurant_id = None
        cart.updated_at = utcnow()
        db.commit()
        db.refresh(cart)
        return _serialize_cart(db, cart, user, as_of=as_of)

    # Safety check runs BEFORE any cart mutation or flush (as well as at preview and place)
    check_dish_safety(dish, user)

    cart = _get_or_create_cart(db, user)

    # Single-restaurant cart enforcement
    if cart.restaurant_id is not None and cart.restaurant_id != dish.restaurant_id and len(cart.items) > 0:
        if not replace_cart:
            current_rest = db.query(Restaurant).filter(Restaurant.id == cart.restaurant_id).first()
            current_name = current_rest.name if current_rest else cart.restaurant_id
            raise ServiceError(
                "DIFFERENT_RESTAURANT",
                f"Your cart has items from '{current_name}'. Remove them or pass replace_cart=true to switch to '{restaurant.name}'.",
                409,
            )
        for old_item in list(cart.items):
            db.delete(old_item)
        db.flush()
        db.expire(cart, ["items"])
        cart.restaurant_id = dish.restaurant_id

    if cart.restaurant_id is None:
        cart.restaurant_id = dish.restaurant_id

    existing_item = next((i for i in cart.items if i.dish_id == dish.id), None)
    if existing_item is not None:
        existing_item.quantity = quantity
    else:
        db.add(CartItem(cart_id=cart.id, dish_id=dish.id, quantity=quantity))

    cart.updated_at = utcnow()
    db.commit()
    db.refresh(cart)
    db.expire(cart, ["items"])
    return _serialize_cart(db, cart, user, as_of=as_of)


def view_cart(db: Session, user: User, *, as_of: datetime | None = None) -> dict:
    """Return the authenticated user's cart."""
    cart = _get_or_create_cart(db, user)
    db.commit()
    return _serialize_cart(db, cart, user, as_of=as_of)


def _validate_cart_for_checkout(
    db: Session, user: User, cart: Cart, as_of: datetime | None = None
) -> tuple[Restaurant, list[CartItem], int, int, int, int, int, list[str]]:
    """Run all safety, open-hours, city, and pricing checks on current cart and user profile."""
    if not cart.items or not cart.restaurant_id:
        raise ServiceError("EMPTY_CART", "Your cart is empty.", 400)

    restaurant = db.query(Restaurant).filter(Restaurant.id == cart.restaurant_id).first()
    if restaurant is None:
        raise ServiceError("RESTAURANT_NOT_FOUND", "Restaurant not found.", 404)
    if restaurant.city != user.city:
        raise ServiceError(
            "CROSS_CITY_NOT_SUPPORTED",
            f"'{restaurant.name}' is in {restaurant.city}, outside your city ({user.city}).",
            400,
        )

    open_now, open_reason = is_restaurant_open(restaurant, as_of=as_of)
    if not open_now:
        raise ServiceError("RESTAURANT_CLOSED", open_reason or "Restaurant is closed.", 409)

    subtotal = 0
    max_prep = 0
    items = sorted(cart.items, key=lambda x: x.dish_id)
    for ci in items:
        check_dish_safety(ci.dish, user)
        subtotal += ci.dish.price * ci.quantity
        max_prep = max(max_prep, ci.dish.prep_minutes)

    _, travel_min = calculate_travel_minutes(user.lat, user.lng, restaurant.lat, restaurant.lng)
    eta_minutes = max_prep + travel_min
    delivery_fee, taxes, total_amount = calculate_pricing(subtotal)

    warnings: list[str] = []
    if user.default_budget is not None and total_amount > user.default_budget:
        warnings.append(
            f"Total ₹{total_amount} exceeds your profile budget of ₹{user.default_budget}."
        )
    if total_amount > HIGH_VALUE_THRESHOLD_INR:
        warnings.append(
            f"Total ₹{total_amount} exceeds ₹{HIGH_VALUE_THRESHOLD_INR} and requires a second explicit confirmation."
        )

    return restaurant, items, subtotal, delivery_fee, taxes, total_amount, eta_minutes, warnings


def preview_order(db: Session, user: User, *, as_of: datetime | None = None) -> dict:
    """Validate cart and issue a single-use 5-minute confirmation_id bound to user and cart hash."""
    now = ensure_utc(as_of) or utcnow()
    cart = _get_or_create_cart(db, user)
    restaurant, items, subtotal, delivery_fee, taxes, total_amount, eta_minutes, warnings = (
        _validate_cart_for_checkout(db, user, cart, as_of=now)
    )

    c_hash = _cart_hash(
        restaurant.id,
        [(ci.dish_id, ci.quantity, ci.dish.price) for ci in items],
        total_amount,
    )
    requires_hv = total_amount > HIGH_VALUE_THRESHOLD_INR
    expires_at = now + timedelta(minutes=CONFIRMATION_TTL_MINUTES)

    confirmation = OrderConfirmation(
        user_id=user.id,
        restaurant_id=restaurant.id,
        cart_hash=c_hash,
        total_amount=total_amount,
        requires_high_value_confirm=requires_hv,
        high_value_challenged_at=None,
        high_value_confirmed=False,
        expires_at=expires_at,
        created_at=now,
    )
    db.add(confirmation)
    db.commit()
    db.refresh(confirmation)

    serialized = _serialize_cart(db, cart, user, as_of=now)
    return {
        "confirmation_id": confirmation.id,
        "restaurant_id": restaurant.id,
        "restaurant_name": restaurant.name,
        "items": serialized["items"],
        "subtotal": subtotal,
        "delivery_fee": delivery_fee,
        "taxes": taxes,
        "total_amount": total_amount,
        "eta_minutes": eta_minutes,
        "delivery_address": user.address,
        "requires_high_value_confirm": requires_hv,
        "warnings": warnings,
        "expires_at": expires_at,
    }


def place_order(
    db: Session,
    user: User,
    confirmation_id: str,
    *,
    high_value_confirmed: bool = False,
    as_of: datetime | None = None,
) -> dict:
    """Atomically consume confirmation_id and place the order after re-checking all safety rules."""
    if not confirmation_id or not confirmation_id.strip():
        raise ServiceError("INVALID_CONFIRMATION", "confirmation_id is required.", 400)

    is_sqlite = bool(db.bind and db.bind.dialect.name == "sqlite")
    if is_sqlite:
        with _get_sqlite_user_lock(user.id):
            return _place_order_locked(
                db, user, confirmation_id, high_value_confirmed=high_value_confirmed, as_of=as_of
            )
    return _place_order_locked(
        db, user, confirmation_id, high_value_confirmed=high_value_confirmed, as_of=as_of
    )


def _place_order_locked(
    db: Session,
    user: User,
    confirmation_id: str,
    *,
    high_value_confirmed: bool = False,
    as_of: datetime | None = None,
) -> dict:
    now = ensure_utc(as_of) or utcnow()
    conf = (
        db.query(OrderConfirmation)
        .filter(OrderConfirmation.id == confirmation_id.strip())
        .first()
    )
    if conf is None or conf.user_id != user.id:
        raise ServiceError("CONFIRMATION_NOT_FOUND", "Confirmation ID not found.", 404)
    if conf.consumed_at is not None:
        raise ServiceError("CONFIRMATION_ALREADY_USED", "This confirmation has already been used.", 409)
    if ensure_utc(conf.expires_at) <= now:
        raise ServiceError(
            "CONFIRMATION_EXPIRED",
            "Confirmation has expired (5-minute limit). Call preview_order again.",
            409,
        )

    db.query(Cart.id).filter(Cart.user_id == user.id).with_for_update().first()
    cart = _get_or_create_cart(db, user)
    restaurant, items, subtotal, delivery_fee, taxes, total_amount, eta_minutes, _ = (
        _validate_cart_for_checkout(db, user, cart, as_of=now)
    )

    current_hash = _cart_hash(
        restaurant.id,
        [(ci.dish_id, ci.quantity, ci.dish.price) for ci in items],
        total_amount,
    )
    if current_hash != conf.cart_hash or conf.restaurant_id != restaurant.id:
        raise ServiceError(
            "CART_CHANGED",
            "Your cart changed after preview_order. Please run preview_order again.",
            409,
        )

    # Server-enforced second confirmation for orders strictly above ₹2,000
    if conf.requires_high_value_confirm:
        if conf.high_value_challenged_at is None:
            conf.high_value_challenged_at = now
            db.commit()
            raise ServiceError(
                "HIGH_VALUE_CONFIRMATION_REQUIRED",
                f"Order total ₹{total_amount} exceeds ₹{HIGH_VALUE_THRESHOLD_INR}. Confirm explicitly with the user and call place_order again with high_value_confirmed=true.",
                409,
            )
        if not high_value_confirmed and not conf.high_value_confirmed:
            raise ServiceError(
                "HIGH_VALUE_CONFIRMATION_REQUIRED",
                f"Second confirmation required for order total ₹{total_amount} (> ₹{HIGH_VALUE_THRESHOLD_INR}).",
                409,
            )

    # Atomic single-use consumption inside the same transaction that creates the order
    consume_stmt = (
        update(OrderConfirmation)
        .where(
            OrderConfirmation.id == conf.id,
            OrderConfirmation.user_id == user.id,
            OrderConfirmation.consumed_at.is_(None),
            OrderConfirmation.expires_at > now,
        )
        .values(consumed_at=now, high_value_confirmed=True)
        .execution_options(synchronize_session=False)
    )
    res = db.execute(consume_stmt)
    if res.rowcount != 1:
        db.rollback()
        raise ServiceError("CONFIRMATION_ALREADY_USED", "This confirmation has already been used.", 409)
    db.expire(conf)

    items_snapshot = _serialize_cart(db, cart, user, as_of=now)["items"]
    accepted_at = now + timedelta(seconds=15)
    preparing_at = now + timedelta(seconds=60)
    out_at = now + timedelta(minutes=max(2, eta_minutes // 2))
    delivered_at = now + timedelta(minutes=eta_minutes)

    order = Order(
        user_id=user.id,
        restaurant_id=restaurant.id,
        confirmation_id=conf.id,
        items_snapshot=items_snapshot,
        subtotal=subtotal,
        delivery_fee=delivery_fee,
        taxes=taxes,
        total_amount=total_amount,
        eta_minutes=eta_minutes,
        delivery_address=user.address,
        placed_at=now,
        accepted_at=accepted_at,
        preparing_at=preparing_at,
        out_for_delivery_at=out_at,
        delivered_at=delivered_at,
    )
    db.add(order)

    # Clear user's cart
    for ci in list(cart.items):
        db.delete(ci)
    cart.restaurant_id = None
    cart.updated_at = now

    db.commit()
    db.refresh(order)
    return _serialize_order(order, restaurant.name, as_of=now)


def compute_order_status(order: Order, as_of: datetime | None = None) -> str:
    """Derive order status purely from persisted timestamps so lifecycle survives restarts."""
    if order.cancelled_at is not None:
        return "CANCELLED"
    now = ensure_utc(as_of) or utcnow()
    if now >= ensure_utc(order.delivered_at):
        return "DELIVERED"
    if now >= ensure_utc(order.out_for_delivery_at):
        return "OUT_FOR_DELIVERY"
    if now >= ensure_utc(order.preparing_at):
        return "PREPARING"
    if now >= ensure_utc(order.accepted_at):
        return "ACCEPTED"
    return "PLACED"


def _serialize_order(order: Order, restaurant_name: str, as_of: datetime | None = None) -> dict:
    return {
        "id": order.id,
        "restaurant_id": order.restaurant_id,
        "restaurant_name": restaurant_name,
        "status": compute_order_status(order, as_of=as_of),
        "items": order.items_snapshot,
        "subtotal": order.subtotal,
        "delivery_fee": order.delivery_fee,
        "taxes": order.taxes,
        "total_amount": order.total_amount,
        "eta_minutes": order.eta_minutes,
        "delivery_address": order.delivery_address,
        "placed_at": ensure_utc(order.placed_at),
        "accepted_at": ensure_utc(order.accepted_at),
        "preparing_at": ensure_utc(order.preparing_at),
        "out_for_delivery_at": ensure_utc(order.out_for_delivery_at),
        "delivered_at": ensure_utc(order.delivered_at),
        "cancelled_at": ensure_utc(order.cancelled_at),
    }


def track_order(db: Session, user: User, order_id: str, *, as_of: datetime | None = None) -> dict:
    """Return current status and milestones for an order owned by `user`."""
    row = (
        db.query(Order, Restaurant.name)
        .join(Restaurant, Order.restaurant_id == Restaurant.id)
        .filter(Order.id == order_id.strip(), Order.user_id == user.id)
        .first()
    )
    if row is None:
        raise ServiceError("ORDER_NOT_FOUND", "Order not found.", 404)
    order, restaurant_name = row
    return _serialize_order(order, restaurant_name, as_of=as_of)


def list_orders(db: Session, user: User, *, as_of: datetime | None = None) -> list[dict]:
    """List recent orders owned strictly by `user`."""
    rows = (
        db.query(Order, Restaurant.name)
        .join(Restaurant, Order.restaurant_id == Restaurant.id)
        .filter(Order.user_id == user.id)
        .order_by(Order.placed_at.desc())
        .limit(25)
        .all()
    )
    return [_serialize_order(order, rname, as_of=as_of) for order, rname in rows]


def cancel_order(db: Session, user: User, order_id: str, *, as_of: datetime | None = None) -> dict:
    """Cancel an order belonging to `user` if it is still PLACED or ACCEPTED."""
    now = ensure_utc(as_of) or utcnow()
    row = (
        db.query(Order, Restaurant.name)
        .join(Restaurant, Order.restaurant_id == Restaurant.id)
        .filter(Order.id == order_id.strip(), Order.user_id == user.id)
        .first()
    )
    if row is None:
        raise ServiceError("ORDER_NOT_FOUND", "Order not found.", 404)
    order, restaurant_name = row

    status = compute_order_status(order, as_of=now)
    if status not in CANCELLABLE_STATUSES:
        raise ServiceError(
            "CANNOT_CANCEL",
            f"Order cannot be cancelled in status '{status}'. Cancellation is only allowed in PLACED or ACCEPTED.",
            409,
        )

    order.cancelled_at = now
    db.commit()
    db.refresh(order)
    return _serialize_order(order, restaurant_name, as_of=now)


def get_user_usual_preferences(db: Session, user: User, limit: int = 3) -> list[dict]:
    """Return the user's most frequently ordered safe dishes from past non-cancelled orders."""
    rows = (
        db.query(Order, Restaurant.name)
        .join(Restaurant, Order.restaurant_id == Restaurant.id)
        .filter(Order.user_id == user.id, Order.cancelled_at.is_(None))
        .order_by(Order.placed_at.desc())
        .limit(30)
        .all()
    )
    counts: dict[str, dict] = {}
    for order, rest_name in rows:
        for snap in order.items_snapshot or []:
            did = snap.get("dish_id")
            if not did:
                continue
            entry = counts.setdefault(
                did,
                {
                    "dish_id": did,
                    "dish_name": snap.get("name", ""),
                    "restaurant_id": order.restaurant_id,
                    "restaurant_name": rest_name,
                    "order_count": 0,
                },
            )
            entry["order_count"] += int(snap.get("quantity", 1))

    if not counts:
        return []

    # Re-verify against current user diet/allergens and city before surfacing
    dishes_by_id = {
        d.id: d for d in db.query(Dish).filter(Dish.id.in_(list(counts.keys()))).all()
    }
    safe_prefs: list[dict] = []
    for item in sorted(counts.values(), key=lambda x: -x["order_count"]):
        dish = dishes_by_id.get(item["dish_id"])
        if dish is None:
            continue
        ok, _, _ = evaluate_dish_safety(dish, user)
        if ok:
            item["price"] = dish.price
            safe_prefs.append(item)
        if len(safe_prefs) >= limit:
            break
    return safe_prefs
