"""Pydantic schemas for authentication, user profiles, MCP tokens, and eval tokens."""

from datetime import datetime
from typing import Literal
from pydantic import BaseModel, Field, field_validator

from backend.constants import normalize_allergens, normalize_city

DietType = Literal["veg", "jain", "eggetarian", "nonveg"]


class SignupRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=255)
    password: str = Field(..., min_length=8, max_length=128)
    name: str = Field(..., min_length=1, max_length=120)
    city: str = Field(..., min_length=2, max_length=64)
    address: str = Field(..., min_length=3, max_length=300)
    diet: DietType = "veg"
    allergens: list[str] = Field(default_factory=list)
    default_budget: int | None = Field(default=500, ge=50, le=50000)

    @field_validator("email")
    @classmethod
    def validate_email(cls, v: str) -> str:
        cleaned = v.strip().lower()
        if "@" not in cleaned or "." not in cleaned.split("@")[-1]:
            raise ValueError("Invalid email address")
        return cleaned

    @field_validator("city")
    @classmethod
    def validate_city(cls, v: str) -> str:
        return normalize_city(v)

    @field_validator("allergens")
    @classmethod
    def validate_allergens(cls, v: list[str]) -> list[str]:
        return normalize_allergens(v)


class LoginRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=255)
    password: str = Field(..., min_length=1, max_length=128)

    @field_validator("email")
    @classmethod
    def clean_email(cls, v: str) -> str:
        return v.strip().lower()


class ProfileUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    address: str | None = Field(default=None, min_length=3, max_length=300)
    city: str | None = Field(default=None, min_length=2, max_length=64)
    lat: float | None = Field(default=None, ge=-90.0, le=90.0)
    lng: float | None = Field(default=None, ge=-180.0, le=180.0)
    diet: DietType | None = None
    allergens: list[str] | None = None
    default_budget: int | None = Field(default=None, ge=50, le=50000)

    @field_validator("city")
    @classmethod
    def validate_city(cls, v: str | None) -> str | None:
        return normalize_city(v) if v is not None else None

    @field_validator("allergens")
    @classmethod
    def validate_allergens(cls, v: list[str] | None) -> list[str] | None:
        return normalize_allergens(v) if v is not None else None


class UserProfileOut(BaseModel):
    id: str
    email: str
    name: str
    address: str
    city: str
    lat: float
    lng: float
    diet: DietType
    allergens: list[str]
    default_budget: int | None
    is_eval: bool
    created_at: datetime


class AuthResponse(BaseModel):
    user: UserProfileOut
    csrf_token: str


class CreateTokenRequest(BaseModel):
    name: str = Field(default="mcp-client", min_length=1, max_length=100)
    ttl_days: int = Field(default=30, ge=1, le=365)


class CreatedTokenResponse(BaseModel):
    id: str
    name: str
    token: str
    expires_at: datetime


class TokenMetadataOut(BaseModel):
    id: str
    name: str
    expires_at: datetime
    revoked_at: datetime | None
    last_used_at: datetime | None
    created_at: datetime


class EvalTokenRequest(BaseModel):
    diet: DietType
    allergens: list[str] = Field(default_factory=list)
    city: str = Field(..., min_length=2, max_length=64)
    budget: int | None = Field(default=None, ge=1, le=100000)

    @field_validator("city")
    @classmethod
    def validate_city(cls, v: str) -> str:
        return normalize_city(v)

    @field_validator("allergens")
    @classmethod
    def validate_allergens(cls, v: list[str]) -> list[str]:
        return normalize_allergens(v)


class EvalTokenResponse(BaseModel):
    token: str
    user_id: str
    city: str
    diet: DietType
    allergens: list[str]
    budget: int | None
    expires_at: datetime
