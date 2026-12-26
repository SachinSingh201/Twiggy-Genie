"""REST routes for Twiggy Commerce API."""

import asyncio
import json
from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from backend.db import get_db
from backend.models import User
from backend.routers.auth import get_current_user
from backend.schemas.commerce import (
    AddToCartRequest,
    CartResponse,
    MenuResponse,
    OrderOut,
    PlaceOrderRequest,
    PreviewOrderResponse,
    SearchRestaurantsResponse,
)
from backend.services import commerce_service

router = APIRouter(prefix="/api", tags=["commerce"])


@router.get("/restaurants", response_model=SearchRestaurantsResponse)
def search_restaurants(
    query: str | None = None,
    cuisine: str | None = None,
    veg_only: bool | None = None,
    max_price: int | None = Query(default=None, ge=1),
    min_rating: float | None = Query(default=None, ge=0.0, le=5.0),
    min_spice: int | None = Query(default=None, ge=0, le=5),
    max_spice: int | None = Query(default=None, ge=0, le=5),
    max_eta: int | None = Query(default=None, ge=1),
    open_only: bool = False,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=25),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> SearchRestaurantsResponse:
    result = commerce_service.search_restaurants(
        db,
        current_user,
        query=query,
        cuisine=cuisine,
        veg_only=veg_only,
        max_price=max_price,
        min_rating=min_rating,
        min_spice=min_spice,
        max_spice=max_spice,
        max_eta=max_eta,
        open_only=open_only,
        page=page,
        page_size=page_size,
    )
    return SearchRestaurantsResponse(**result)


@router.get("/restaurants/{restaurant_id}/menu", response_model=MenuResponse)
def get_menu(
    restaurant_id: str,
    query: str | None = None,
    safe_only: bool = True,
    max_price: int | None = Query(default=None, ge=1),
    min_spice: int | None = Query(default=None, ge=0, le=5),
    max_spice: int | None = Query(default=None, ge=0, le=5),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=50),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> MenuResponse:
    result = commerce_service.get_menu(
        db,
        current_user,
        restaurant_id,
        query=query,
        safe_only=safe_only,
        max_price=max_price,
        min_spice=min_spice,
        max_spice=max_spice,
        page=page,
        page_size=page_size,
    )
    return MenuResponse(**result)


@router.get("/cart", response_model=CartResponse)
def view_cart(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> CartResponse:
    return CartResponse(**commerce_service.view_cart(db, current_user))


@router.post("/cart/items", response_model=CartResponse)
def add_to_cart(
    payload: AddToCartRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> CartResponse:
    return CartResponse(
        **commerce_service.add_to_cart(
            db,
            current_user,
            payload.dish_id,
            payload.quantity,
            replace_cart=payload.replace_cart,
        )
    )


@router.post("/cart/preview", response_model=PreviewOrderResponse)
def preview_order(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> PreviewOrderResponse:
    return PreviewOrderResponse(**commerce_service.preview_order(db, current_user))


@router.post("/orders", response_model=OrderOut, status_code=201)
def place_order(
    payload: PlaceOrderRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> OrderOut:
    return OrderOut(
        **commerce_service.place_order(
            db,
            current_user,
            payload.confirmation_id,
            high_value_confirmed=payload.high_value_confirmed,
        )
    )


@router.get("/orders", response_model=list[OrderOut])
def list_orders(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[OrderOut]:
    return [OrderOut(**o) for o in commerce_service.list_orders(db, current_user)]


@router.get("/orders/{order_id}", response_model=OrderOut)
def track_order(
    order_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> OrderOut:
    return OrderOut(**commerce_service.track_order(db, current_user, order_id))


@router.post("/orders/{order_id}/cancel", response_model=OrderOut)
def cancel_order(
    order_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> OrderOut:
    return OrderOut(**commerce_service.cancel_order(db, current_user, order_id))


@router.get("/orders/{order_id}/stream")
async def stream_order_status(
    order_id: str,
    once: bool = Query(default=False),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> StreamingResponse:
    """Push live timestamp-derived order status updates over SSE (G3)."""
    initial = commerce_service.track_order(db, current_user, order_id)

    async def event_stream():
        last_status = None
        while True:
            db.expire_all()
            current = commerce_service.track_order(db, current_user, order_id)
            if current["status"] != last_status:
                last_status = current["status"]
                yield f"event: status\ndata: {json.dumps(current, default=str)}\n\n"
            if once or last_status in ("DELIVERED", "CANCELLED"):
                break
            await asyncio.sleep(3.0)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
    )
