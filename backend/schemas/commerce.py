"""Pydantic schemas for commerce REST endpoints."""

from datetime import datetime
from pydantic import BaseModel, Field


class RestaurantSummaryOut(BaseModel):
    id: str
    name: str
    city: str
    cuisine: str
    rating: float
    price_band: int
    open_hours: str
    is_currently_open: bool
    distance_km: float
    travel_minutes: int
    min_eta_minutes: int
    min_dish_price: int | None = None
    safe_dish_count: int


class SearchRestaurantsResponse(BaseModel):
    items: list[RestaurantSummaryOut]
    total: int
    page: int
    page_size: int


class DishOut(BaseModel):
    id: str
    restaurant_id: str
    name: str
    veg_type: str
    jain_friendly: bool
    spice_level: int
    allergens: list[str]
    price: int
    prep_minutes: int
    rating: float
    eta_minutes: int
    is_safe: bool
    safety_reason: str | None = None


class MenuResponse(BaseModel):
    restaurant: RestaurantSummaryOut
    items: list[DishOut]
    total: int
    page: int
    page_size: int


class AddToCartRequest(BaseModel):
    dish_id: str = Field(..., min_length=1, max_length=16)
    quantity: int = Field(..., ge=0, le=50)
    replace_cart: bool = False


class CartItemOut(BaseModel):
    dish_id: str
    name: str
    veg_type: str
    jain_friendly: bool
    spice_level: int
    allergens: list[str]
    unit_price: int
    quantity: int
    line_total: int
    prep_minutes: int


class CartResponse(BaseModel):
    restaurant_id: str | None
    restaurant_name: str | None
    items: list[CartItemOut]
    subtotal: int
    item_count: int
    warnings: list[str] = Field(default_factory=list)


class PreviewOrderResponse(BaseModel):
    confirmation_id: str
    restaurant_id: str
    restaurant_name: str
    items: list[CartItemOut]
    subtotal: int
    delivery_fee: int
    taxes: int
    total_amount: int
    eta_minutes: int
    delivery_address: str
    requires_high_value_confirm: bool
    warnings: list[str]
    expires_at: datetime


class PlaceOrderRequest(BaseModel):
    confirmation_id: str = Field(..., min_length=1, max_length=64)
    high_value_confirmed: bool = False


class OrderOut(BaseModel):
    id: str
    restaurant_id: str
    restaurant_name: str
    status: str
    items: list[CartItemOut]
    subtotal: int
    delivery_fee: int
    taxes: int
    total_amount: int
    eta_minutes: int
    delivery_address: str
    placed_at: datetime
    accepted_at: datetime
    preparing_at: datetime
    out_for_delivery_at: datetime
    delivered_at: datetime
    cancelled_at: datetime | None = None
