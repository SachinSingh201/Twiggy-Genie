"""REST routes and FastAPI auth dependencies for users, tokens, and evals."""

from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Request, Response
from sqlalchemy.orm import Session

from backend.config import get_settings
from backend.db import get_db
from backend.models import User
from backend.schemas.auth import (
    AuthResponse,
    CreatedTokenResponse,
    CreateTokenRequest,
    EvalTokenRequest,
    EvalTokenResponse,
    LoginRequest,
    ProfileUpdateRequest,
    SignupRequest,
    TokenMetadataOut,
    UserProfileOut,
)
from backend.security import constant_time_equals, rate_limiter
from backend.services import ServiceError, auth_service

SESSION_COOKIE_NAME = "twiggy_session"

router = APIRouter(prefix="/api", tags=["auth"])


def _user_to_out(user: User) -> UserProfileOut:
    return UserProfileOut(
        id=user.id,
        email=user.email,
        name=user.name,
        address=user.address,
        city=user.city,
        lat=user.lat,
        lng=user.lng,
        diet=user.diet,
        allergens=list(user.allergens or []),
        default_budget=user.default_budget,
        is_eval=user.is_eval,
        created_at=user.created_at,
    )


def _set_session_cookie(response: Response, raw_session: str) -> None:
    settings = get_settings()
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=raw_session,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
        path="/",
        max_age=72 * 3600,
    )


import ipaddress

def _is_trusted_proxy_ip(host: str) -> bool:
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_private or ip.is_loopback
    except ValueError:
        return False


def _client_ip(request: Request) -> str:
    peer = request.client.host if request.client else "unknown"
    # Only read X-Forwarded-For when the direct TCP peer is a trusted private/loopback proxy,
    # and take the rightmost IP appended by the proxy (clients can only spoof leftmost entries).
    if _is_trusted_proxy_ip(peer):
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            return forwarded.split(",")[-1].strip()
    return peer


def _enforce_rate_limit(request: Request, bucket: str, limit: int) -> None:
    key = f"{bucket}:{_client_ip(request)}"
    if not rate_limiter.allow(key, limit=limit, window_seconds=60):
        raise HTTPException(
            status_code=429,
            detail={"code": "RATE_LIMITED", "message": "Too many requests. Please slow down."},
        )


def get_current_user(
    request: Request,
    db: Session = Depends(get_db),
    authorization: str | None = Header(default=None),
    session_cookie: str | None = Cookie(default=None, alias=SESSION_COOKIE_NAME),
    x_csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
) -> User:
    """Authenticate via Bearer token OR HttpOnly session cookie (with CSRF check on mutations)."""
    if authorization and authorization.lower().startswith("bearer "):
        raw_token = authorization[7:].strip()
        return auth_service.authenticate_bearer_token(db, raw_token)

    if session_cookie:
        user, web_session = auth_service.authenticate_web_session(db, session_cookie)
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            if not x_csrf_token or not constant_time_equals(x_csrf_token, web_session.csrf_token):
                raise HTTPException(
                    status_code=403,
                    detail={"code": "CSRF_FAILED", "message": "Missing or invalid CSRF token."},
                )
        return user

    raise HTTPException(
        status_code=401,
        detail={"code": "UNAUTHENTICATED", "message": "Authentication required."},
    )


@router.post("/auth/signup", response_model=AuthResponse, status_code=201)
def signup(
    payload: SignupRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
) -> AuthResponse:
    _enforce_rate_limit(request, "auth", get_settings().auth_rate_limit_per_min)
    user, raw_session, csrf_token = auth_service.signup_user(db, payload)
    _set_session_cookie(response, raw_session)
    return AuthResponse(user=_user_to_out(user), csrf_token=csrf_token)


@router.post("/auth/login", response_model=AuthResponse)
def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
) -> AuthResponse:
    _enforce_rate_limit(request, "auth", get_settings().auth_rate_limit_per_min)
    user, raw_session, csrf_token = auth_service.login_user(db, payload)
    _set_session_cookie(response, raw_session)
    return AuthResponse(user=_user_to_out(user), csrf_token=csrf_token)


@router.post("/auth/logout")
def logout(
    response: Response,
    db: Session = Depends(get_db),
    session_cookie: str | None = Cookie(default=None, alias=SESSION_COOKIE_NAME),
) -> dict[str, bool]:
    auth_service.logout_session(db, session_cookie)
    response.delete_cookie(SESSION_COOKIE_NAME, path="/")
    return {"ok": True}


@router.get("/auth/session", response_model=AuthResponse)
def get_web_session(
    db: Session = Depends(get_db),
    session_cookie: str | None = Cookie(default=None, alias=SESSION_COOKIE_NAME),
) -> AuthResponse:
    """Restore user profile and session-bound CSRF token on page reload."""
    if not session_cookie:
        raise HTTPException(
            status_code=401,
            detail={"code": "UNAUTHENTICATED", "message": "No active web session."},
        )
    user, web_session = auth_service.authenticate_web_session(db, session_cookie)
    return AuthResponse(user=_user_to_out(user), csrf_token=web_session.csrf_token)


@router.get("/profile", response_model=UserProfileOut)
def get_profile(current_user: User = Depends(get_current_user)) -> UserProfileOut:
    return _user_to_out(current_user)


@router.patch("/profile", response_model=UserProfileOut)
def update_profile(
    payload: ProfileUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> UserProfileOut:
    updated = auth_service.update_user_profile(db, current_user, payload)
    return _user_to_out(updated)


@router.post("/tokens", response_model=CreatedTokenResponse, status_code=201)
def create_token(
    payload: CreateTokenRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> CreatedTokenResponse:
    record, raw = auth_service.create_api_token(db, current_user, payload)
    return CreatedTokenResponse(
        id=record.id,
        name=record.name,
        token=raw,
        expires_at=record.expires_at,
    )


@router.get("/tokens", response_model=list[TokenMetadataOut])
def list_tokens(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[TokenMetadataOut]:
    records = auth_service.list_api_tokens(db, current_user)
    return [
        TokenMetadataOut(
            id=r.id,
            name=r.name,
            expires_at=r.expires_at,
            revoked_at=r.revoked_at,
            last_used_at=r.last_used_at,
            created_at=r.created_at,
        )
        for r in records
    ]


@router.delete("/tokens/{token_id}", response_model=TokenMetadataOut)
def revoke_token(
    token_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> TokenMetadataOut:
    r = auth_service.revoke_api_token(db, current_user, token_id)
    return TokenMetadataOut(
        id=r.id,
        name=r.name,
        expires_at=r.expires_at,
        revoked_at=r.revoked_at,
        last_used_at=r.last_used_at,
        created_at=r.created_at,
    )


@router.post("/eval/token", response_model=EvalTokenResponse, status_code=201)
def issue_eval_token(
    payload: EvalTokenRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> EvalTokenResponse:
    _enforce_rate_limit(request, "eval_token", get_settings().eval_rate_limit_per_min)
    user, raw_token, token_record = auth_service.create_eval_user_and_token(db, payload)
    return EvalTokenResponse(
        token=raw_token,
        user_id=user.id,
        city=user.city,
        diet=user.diet,
        allergens=list(user.allergens or []),
        budget=user.default_budget,
        expires_at=token_record.expires_at,
    )
