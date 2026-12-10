"""Authentication API endpoints."""

import json
from collections.abc import AsyncGenerator
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import Response
from pydantic import BaseModel, EmailStr, Field, model_validator
from sqlalchemy import func, select
from sqlalchemy.exc import MultipleResultsFound
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from openshelf_os_server.documentation import (
    MessageResponse,
    response_docs,
    stream_docs,
)
from openshelf_os_server.errors import api_error, error_detail
from openshelf_os_server.sse import EventSourceResponse

from ..core.auth import AuthService
from ..core.device_pin import device_pin_matches
from ..core.event_log import latest_robot_event_seq
from ..core.logging_config import get_logger
from ..core.login import (
    credential_backoff_key,
    login_backoff,
    resolve_identifier,
    resolve_login_barcode,
    resolve_scan_token,
    scan_token_frames,
    verify_pin_or_dummy,
)
from ..database.models import User
from ..database.session import get_db
from ..settings import RECOVERY_SYSTEM_USER_EMAIL, get_settings
from .auth_deps import get_current_user

logger = get_logger(__name__)

router = APIRouter(prefix="/api/auth", tags=["auth"])


class LoginRequest(BaseModel):
    """Login request model."""

    email: EmailStr | None = None
    identifier: str | None = Field(default=None, min_length=1, max_length=255)
    scan_token: str | None = Field(default=None, min_length=1, max_length=4096)
    pin: str

    @model_validator(mode="after")
    def validate_identity(self) -> "LoginRequest":
        provided = sum(
            value is not None
            for value in (self.email, self.identifier, self.scan_token)
        )
        if provided != 1:
            raise ValueError("Provide exactly one of email, identifier, or scan_token")
        return self


class TokenResponse(BaseModel):
    """Token response model."""

    access_token: str = Field(
        description="Send as `Authorization: Bearer <access_token>` until it expires"
    )
    refresh_token: str = Field(
        description="Exchange at `POST /api/auth/refresh` for a new access token; valid 7 days from login by default and not rotated by refresh"
    )
    token_type: str = "bearer"
    expires_in: int = Field(
        description="Access-token lifetime in seconds from issuance (1800 by default); renew before it elapses or on a `401` `token_invalid`"
    )


class UserResponse(BaseModel):
    """User response model."""

    id: int
    email: str
    first_name: str
    last_name: str
    role: str
    permissions: list[str]
    access_level: str | None = None
    is_active: bool


class RefreshRequest(BaseModel):
    """Refresh token request."""

    refresh_token: str


class LoginExperienceResponse(BaseModel):
    """Lock-screen experience selected from the active user count."""

    mode: Literal["cards", "identifier"]
    active_user_count: int


class PublicUserResponse(BaseModel):
    """Public user information for the small-account card experience."""

    email: str
    firstName: str
    lastName: str
    role: dict[str, str]
    accessLevel: dict[str, str] | None = None


async def _active_public_user_count(db: AsyncSession) -> int:
    count = await db.scalar(
        select(func.count(User.id)).where(User.is_active, ~User.is_system)
    )
    return int(count or 0)


@router.get(
    "/experience",
    response_model=LoginExperienceResponse,
    summary="Read the automatic lock-screen experience",
    responses=response_docs(),
)
async def get_login_experience(
    db: AsyncSession = Depends(get_db),  # noqa: B008
) -> LoginExperienceResponse:
    """Use cards for up to three active users and identifier entry for four or more."""
    active_user_count = await _active_public_user_count(db)
    return LoginExperienceResponse(
        mode="cards" if active_user_count <= 3 else "identifier",
        active_user_count=active_user_count,
    )


@router.get(
    "/users",
    response_model=list[PublicUserResponse],
    summary="List users for the small-account card login experience",
    responses=response_docs(errors=(404,)),
)
async def get_public_users(
    db: AsyncSession = Depends(get_db),  # noqa: B008
) -> list[PublicUserResponse]:
    """Return active non-system users only while the card experience applies."""
    result = await db.execute(
        select(User)
        .options(selectinload(User.role), selectinload(User.access_level))
        .where(User.is_active, ~User.is_system)
        .order_by(User.id)
    )
    users = list(result.scalars().all())
    if len(users) > 3:
        raise api_error(status.HTTP_404_NOT_FOUND, "not_found", "")

    return [
        PublicUserResponse(
            email=user.email,
            firstName=user.first_name,
            lastName=user.last_name,
            role={"name": user.role.name},
            accessLevel={"name": user.access_level.name} if user.access_level else None,
        )
        for user in users
    ]


@router.get(
    "/scans",
    summary="Stream signed login scan tokens",
    responses=response_docs(
        existing=stream_docs(
            "text/event-stream",
            "Short-lived signed login scan tokens encoded as JSON in SSE data frames.",
            None,
        ),
    ),
    response_class=Response,
)
async def stream_login_scans() -> EventSourceResponse:
    """Stream short-lived signed tokens for new scanner events without exposing barcodes."""
    settings = get_settings()
    auth_service = AuthService(
        settings.auth.jwt_secret or "", settings.auth.jwt_algorithm
    )
    start_seq = await latest_robot_event_seq()

    async def event_generator() -> AsyncGenerator[dict[str, str], None]:
        async for frame in scan_token_frames(auth_service, start_seq):
            yield {"data": json.dumps(frame)}

    return EventSourceResponse(
        event_generator(),
        ping=15,
        send_timeout=30,
        headers={"Cache-Control": "no-cache"},
    )


@router.post(
    "/login/json",
    response_model=TokenResponse,
    summary="Log in with an identity and PIN, including the rotating device PIN",
    responses=response_docs(errors=(401, 429, 503)),
)
async def login_json(
    payload: LoginRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),  # noqa: B008
) -> TokenResponse:
    """Log in with an identity and PIN, including the rotating device PIN.

    Exchanges email, name, assigned barcode, or scan token plus PIN for an access token and a
    refresh token. Send the access token as `Authorization: Bearer <access_token>` on every
    request; it expires after `expires_in` seconds. Wrong credentials return `401` with code
    `login_failed` and a `Retry-After` header; further attempts on the same credential within
    that delay return `429` `login_rate_limited`. The delay grows with each failure, up to 60
    seconds, so an integration should not retry a failed login in a loop.
    The `pin` field also accepts the rotating device PIN, the fleet recovery PIN that changes
    every minute. It is consulted only after the account's own PIN fails for an identifier that
    resolved to a user, and it authenticates as the hidden recovery service account, which
    never appears in the identity listings. A device PIN login with no active recovery account
    returns `503` with code `recovery_user_missing`.
    """
    settings = get_settings()
    auth_service = AuthService(
        settings.auth.jwt_secret or "", settings.auth.jwt_algorithm
    )

    user: User | None
    if payload.scan_token is not None:
        barcode = await resolve_scan_token(db, auth_service, payload.scan_token)
        backoff_key = credential_backoff_key(
            barcode if barcode is not None else payload.scan_token
        )
        user = await resolve_login_barcode(db, barcode) if barcode is not None else None
    else:
        identifier = (
            str(payload.email)
            if payload.email is not None
            else payload.identifier or ""
        )
        backoff_key = credential_backoff_key(identifier)
        user = await resolve_identifier(db, identifier)

    retry_after = login_backoff.retry_after(backoff_key)
    if retry_after > 0:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=error_detail("", "login_rate_limited"),
            headers={"Retry-After": str(retry_after)},
        )

    used_device_pin = False
    # Verify the operator's own PIN first: when it succeeds the rotating device
    # PIN is never consulted, so an operator whose 4-digit PIN equals the
    # current window PIN still authenticates as themselves.
    if not verify_pin_or_dummy(auth_service, payload.pin, user) or user is None:
        # Break-glass: consult the device PIN only after the operator PIN
        # failed, and only when the identifier resolved to a user row, so
        # guessing with unknown or varying identifiers never reaches the
        # device-PIN path and keeps accumulating record_failure on the
        # per-identifier bucket.
        if user is not None and device_pin_matches(payload.pin):
            # The rotating device PIN authenticates as the hidden recovery
            # service account, because that account never appears in the
            # identity listings a regular user can pick from.
            try:
                # ambiguous="error" on purpose: the person-facing login above
                # takes the duplicate-tolerant default, while picking one of
                # two recovery rows at random would authenticate the wrong
                # account.
                user = await resolve_identifier(
                    db, RECOVERY_SYSTEM_USER_EMAIL, ambiguous="error"
                )
            except MultipleResultsFound as exc:
                # Both case variants of the reserved address survived the
                # startup repair (it skips an ambiguous pair and leaves the
                # rows untouched), so the recovery account is unusable on
                # this device: answer the documented 503 with the exception
                # chained, instead of letting the lookup crash into an
                # unhandled 500.
                logger.warning(
                    "recovery_user_ambiguous_on_device_pin_login", exc_info=exc
                )
                raise api_error(
                    status.HTTP_503_SERVICE_UNAVAILABLE, "recovery_user_missing", ""
                ) from exc
            if user is None or user.is_system is not True:
                logger.warning("recovery_user_missing_on_device_pin_login")
                raise api_error(
                    status.HTTP_503_SERVICE_UNAVAILABLE, "recovery_user_missing", ""
                )
            used_device_pin = True
        else:
            retry_after = login_backoff.record_failure(backoff_key)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=error_detail("", "login_failed"),
                headers={"Retry-After": str(retry_after)},
            )

    login_backoff.record_success(backoff_key)
    request.state.authenticated_user_id = user.id
    if used_device_pin:
        logger.info("device_pin_login", user_id=user.id)

    access_token = auth_service.create_access_token(
        user_id=user.id,
        email=user.email,
        role=user.role.name,
        permissions=user.role.permissions,
        access_level=user.access_level.name if user.access_level else None,
        expires_minutes=settings.auth.jwt_expire_minutes,
    )

    refresh_token = auth_service.create_refresh_token(
        user_id=user.id,
        email=user.email,
        expires_days=settings.auth.jwt_refresh_expire_days,
    )

    return TokenResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_in=settings.auth.jwt_expire_minutes * 60,
    )


@router.post(
    "/refresh",
    response_model=TokenResponse,
    summary="Refresh a user access token",
    responses=response_docs(errors=(401,)),
)
async def refresh_token(
    request: RefreshRequest,
    db: AsyncSession = Depends(get_db),  # noqa: B008
) -> TokenResponse:
    """Refresh a user access token.

    Exchanges a valid refresh token for a new access token using the current user
    role/access settings. Call it before the access token's `expires_in` elapses or after a
    request returns `401` `token_invalid`, then retry that request. Returns the same refresh
    token, not a rotated one, so its lifetime (7 days from login by default) is not extended.
    An expired or invalid refresh token returns `401` `refresh_token_invalid`, and an inactive
    or absent user `401` `unauthorized`; log in again with `POST /api/auth/login/json`.
    """
    settings = get_settings()
    auth_service = AuthService(
        settings.auth.jwt_secret or "", settings.auth.jwt_algorithm
    )

    payload = auth_service.decode_token(request.refresh_token)
    if payload is None or payload.get("type") != "refresh":
        raise api_error(status.HTTP_401_UNAUTHORIZED, "refresh_token_invalid", "")

    result = await db.execute(
        select(User)
        .options(selectinload(User.role), selectinload(User.access_level))
        .filter_by(id=payload.get("user_id"), is_active=True)
    )
    user = result.scalar_one_or_none()

    if user is None:
        raise api_error(status.HTTP_401_UNAUTHORIZED, "account_inactive")

    access_token = auth_service.create_access_token(
        user_id=user.id,
        email=user.email,
        role=user.role.name,
        permissions=user.role.permissions,
        access_level=user.access_level.name if user.access_level else None,
        expires_minutes=settings.auth.jwt_expire_minutes,
    )

    return TokenResponse(
        access_token=access_token,
        refresh_token=request.refresh_token,
        expires_in=settings.auth.jwt_expire_minutes * 60,
    )


@router.post(
    "/logout",
    summary="Acknowledge user logout",
    responses=response_docs(model=MessageResponse, errors=(401,)),
)
async def logout(
    current_user: User = Depends(get_current_user),  # noqa: B008
) -> dict:
    """Acknowledge user logout.

    Returns a logout acknowledgment for the authenticated user. Tokens are not revoked or
    blacklisted by this endpoint; the client must discard its access and refresh tokens.
    """
    return {"message": "Logged out successfully"}


@router.get(
    "/me",
    response_model=UserResponse,
    summary="Read the authenticated user",
    responses=response_docs(errors=(401,)),
)
async def get_current_user_info(
    current_user: User = Depends(get_current_user),  # noqa: B008
) -> UserResponse:
    """Read the authenticated user.

    Returns the active user, current role permissions, and optional access level. This is
    the account selected by authentication, including the configured development auto-user
    when that fallback is active.
    """
    return UserResponse(
        id=int(current_user.id),
        email=str(current_user.email),
        first_name=str(current_user.first_name),
        last_name=str(current_user.last_name),
        role=current_user.role.name,
        permissions=current_user.role.permissions,
        access_level=current_user.access_level.name
        if current_user.access_level
        else None,
        is_active=bool(current_user.is_active),
    )
