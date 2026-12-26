"""Authentication, web sessions, CSRF, MCP bearer tokens, and profile services."""

import secrets
import uuid
from datetime import timedelta
from sqlalchemy.orm import Session

from backend.constants import (
    CITY_CENTROIDS,
    DEFAULT_TOKEN_TTL_DAYS,
    SESSION_TTL_HOURS,
)
from backend.models import ApiToken, User, WebSession, utcnow
from backend.schemas.auth import (
    CreateTokenRequest,
    EvalTokenRequest,
    LoginRequest,
    ProfileUpdateRequest,
    SignupRequest,
)
from backend.security import (
    ensure_utc,
    generate_token,
    hash_password,
    hash_token,
    verify_password,
)
from backend.services import ServiceError


def _create_web_session(db: Session, user: User) -> tuple[str, str]:
    raw_session, token_hash = generate_token("twgs")
    csrf_token = secrets.token_urlsafe(24)
    session = WebSession(
        user_id=user.id,
        token_hash=token_hash,
        csrf_token=csrf_token,
        expires_at=utcnow() + timedelta(hours=SESSION_TTL_HOURS),
    )
    db.add(session)
    db.commit()
    return raw_session, csrf_token


def signup_user(db: Session, req: SignupRequest) -> tuple[User, str, str]:
    """Create a new user account and start an authenticated web session."""
    existing = db.query(User).filter(User.email == req.email).first()
    if existing is not None:
        raise ServiceError("EMAIL_TAKEN", "An account with this email already exists.", 409)

    lat, lng = CITY_CENTROIDS[req.city]
    user = User(
        email=req.email,
        name=req.name.strip(),
        password_hash=hash_password(req.password),
        address=req.address.strip(),
        city=req.city,
        lat=lat,
        lng=lng,
        diet=req.diet,
        allergens=req.allergens,
        default_budget=req.default_budget,
        is_eval=False,
    )
    db.add(user)
    db.flush()
    raw_session, csrf_token = _create_web_session(db, user)
    db.refresh(user)
    return user, raw_session, csrf_token


def login_user(db: Session, req: LoginRequest) -> tuple[User, str, str]:
    """Verify email/password and create a new web session."""
    user = db.query(User).filter(User.email == req.email).first()
    if user is None or not verify_password(req.password, user.password_hash):
        raise ServiceError("INVALID_CREDENTIALS", "Invalid email or password.", 401)
    raw_session, csrf_token = _create_web_session(db, user)
    return user, raw_session, csrf_token


def logout_session(db: Session, raw_session_token: str | None) -> None:
    """Revoke the current web session if present."""
    if not raw_session_token:
        return
    token_hash = hash_token(raw_session_token)
    session = db.query(WebSession).filter(WebSession.token_hash == token_hash).first()
    if session is not None and session.revoked_at is None:
        session.revoked_at = utcnow()
        db.commit()


def authenticate_web_session(db: Session, raw_session_token: str) -> tuple[User, WebSession]:
    """Resolve an active, non-expired web session to (User, WebSession)."""
    token_hash = hash_token(raw_session_token)
    session = db.query(WebSession).filter(WebSession.token_hash == token_hash).first()
    if session is None or session.revoked_at is not None:
        raise ServiceError("UNAUTHENTICATED", "Invalid or expired session.", 401)
    if ensure_utc(session.expires_at) <= utcnow():
        raise ServiceError("SESSION_EXPIRED", "Session has expired. Please log in again.", 401)
    user = db.query(User).filter(User.id == session.user_id).first()
    if user is None:
        raise ServiceError("UNAUTHENTICATED", "User no longer exists.", 401)
    return user, session


def authenticate_bearer_token(db: Session, raw_token: str) -> User:
    """Resolve an active, non-expired MCP bearer token to its owning User."""
    if not raw_token or not raw_token.strip():
        raise ServiceError("UNAUTHENTICATED", "Missing bearer token.", 401)
    token_hash = hash_token(raw_token.strip())
    record = db.query(ApiToken).filter(ApiToken.token_hash == token_hash).first()
    if record is None or record.revoked_at is not None:
        raise ServiceError("INVALID_TOKEN", "Invalid or revoked bearer token.", 401)
    now = utcnow()
    if ensure_utc(record.expires_at) <= now:
        raise ServiceError("TOKEN_EXPIRED", "Bearer token has expired.", 401)
    user = db.query(User).filter(User.id == record.user_id).first()
    if user is None:
        raise ServiceError("UNAUTHENTICATED", "Token owner not found.", 401)
    record.last_used_at = now
    db.commit()
    return user


def update_user_profile(db: Session, user: User, req: ProfileUpdateRequest) -> User:
    """Update authenticated user's profile fields."""
    if req.name is not None:
        user.name = req.name.strip()
    if req.address is not None:
        user.address = req.address.strip()
    if req.city is not None:
        user.city = req.city
        if req.lat is None and req.lng is None:
            user.lat, user.lng = CITY_CENTROIDS[req.city]
    if req.lat is not None:
        user.lat = req.lat
    if req.lng is not None:
        user.lng = req.lng
    if req.diet is not None:
        user.diet = req.diet
    if req.allergens is not None:
        user.allergens = req.allergens
    if req.default_budget is not None:
        user.default_budget = req.default_budget
    db.commit()
    db.refresh(user)
    return user


def create_api_token(db: Session, user: User, req: CreateTokenRequest) -> tuple[ApiToken, str]:
    """Mint a random per-user bearer token and store only its SHA-256 hash."""
    raw, token_hash = generate_token("twg")
    record = ApiToken(
        user_id=user.id,
        name=req.name.strip(),
        token_hash=token_hash,
        expires_at=utcnow() + timedelta(days=req.ttl_days),
    )
    db.add(record)
    db.commit()
    db.refresh(record)
    return record, raw


def list_api_tokens(db: Session, user: User) -> list[ApiToken]:
    """List bearer token metadata belonging strictly to the current user."""
    return (
        db.query(ApiToken)
        .filter(ApiToken.user_id == user.id)
        .order_by(ApiToken.created_at.desc())
        .all()
    )


def revoke_api_token(db: Session, user: User, token_id: str) -> ApiToken:
    """Revoke a bearer token owned by the current user."""
    record = (
        db.query(ApiToken)
        .filter(ApiToken.id == token_id, ApiToken.user_id == user.id)
        .first()
    )
    if record is None:
        raise ServiceError("TOKEN_NOT_FOUND", "Token not found.", 404)
    if record.revoked_at is None:
        record.revoked_at = utcnow()
        db.commit()
        db.refresh(record)
    return record


def create_eval_user_and_token(db: Session, req: EvalTokenRequest) -> tuple[User, str, ApiToken]:
    """Create a fresh isolated eval user in the requested city and return a bearer token."""
    lat, lng = CITY_CENTROIDS[req.city]
    short_id = uuid.uuid4().hex[:12]
    user = User(
        email=f"eval-{short_id}@eval.twiggy.local",
        name=f"Eval User {short_id[:6]}",
        password_hash=hash_password(secrets.token_urlsafe(24)),
        address=f"Central {req.city} (Eval Default)",
        city=req.city,
        lat=lat,
        lng=lng,
        diet=req.diet,
        allergens=req.allergens,
        default_budget=req.budget,
        is_eval=True,
    )
    db.add(user)
    db.flush()

    raw, token_hash = generate_token("twg_eval")
    token_record = ApiToken(
        user_id=user.id,
        name="eval-token",
        token_hash=token_hash,
        expires_at=utcnow() + timedelta(days=DEFAULT_TOKEN_TTL_DAYS),
    )
    db.add(token_record)
    db.commit()
    db.refresh(user)
    db.refresh(token_record)
    return user, raw, token_record
