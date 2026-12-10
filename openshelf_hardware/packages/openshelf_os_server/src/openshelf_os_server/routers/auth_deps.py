"""Authentication dependencies for FastAPI routes."""

import hashlib
import hmac
import os
import time
from collections.abc import Callable

from fastapi import Depends, HTTPException, Query, Request, WebSocket, status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from openshelf_os_server.errors import api_error, error_detail, request_correlation_id

from ..core.auth import AuthService
from ..core.logging_config import get_logger
from ..core.permissions import has_permission
from ..database.models import Item, Role, User
from ..database.session import AsyncSessionLocal, get_db
from ..settings import RECOVERY_SYSTEM_USER_EMAIL, get_settings

# Retain the existing header extraction behavior while documenting JSON login
# accurately: this API does not implement an OAuth password grant.
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/auth/login/json", auto_error=False)
oauth2_scheme.scheme_name = "UserBearer"
RELAY_SERVICE_TOKEN_SHA256_ENV = "OPSHELF_RELAY_SERVICE_TOKEN_SHA256"
# Prefix of every token the relay mints (`opshelf_relay.security`), so a rejected
# bearer can be told apart from a stale user JWT without trusting anything else in it.
RELAY_SERVICE_TOKEN_PREFIX = "os_service."
# A console portal polls several routes a second; one line per reason per window is
# enough to name the cause without flooding the log.
RELAY_REJECTION_LOG_INTERVAL_SECONDS = 60.0
_relay_rejection_last_logged: dict[str, float] = {}

# The dev fallback can fail on every request once the database lacks the
# configured identity, so log the reason once per process instead of per request.
logger = get_logger(__name__)
_did_report_missing_dev_auto_user = False


def get_token_from_request(
    bearer_token: str | None = Depends(oauth2_scheme),
    query_token: str | None = Query(
        None,
        alias="token",
        description="User access token for streaming/image clients. A bearer header takes precedence. Relay service credentials are header-only.",
    ),
) -> str | None:
    """Extract token from Authorization header or query parameter."""
    if bearer_token is not None:
        return bearer_token
    return query_token


async def get_current_user_optional(
    token: str | None = Depends(get_token_from_request),
    db: AsyncSession = Depends(get_db),  # noqa: B008
) -> User | None:
    """Get current user if authenticated, otherwise None (for dev mode)."""
    settings = get_settings()

    # First try to get user from token if provided
    if token is not None:
        auth_service = AuthService(
            settings.auth.jwt_secret or "", settings.auth.jwt_algorithm
        )

        payload = auth_service.decode_token(token)
        if payload is not None and payload.get("type") == "access":
            result = await db.execute(
                select(User)
                .options(selectinload(User.role), selectinload(User.access_level))
                .filter_by(id=payload.get("user_id"), is_active=True)
            )
            user = result.scalar_one_or_none()
            if user is not None:
                return user
        # A presented token that no longer resolves (expired, foreign, deactivated user)
        # must surface as 401 so the client refreshes or locks, never as the dev user.
        return None

    if settings.auth.dev_mode and settings.auth.dev_auto_user:
        result = await db.execute(
            select(User)
            .options(selectinload(User.role), selectinload(User.access_level))
            .filter_by(email=settings.auth.dev_auto_user, is_active=True)
        )
        user = result.scalar_one_or_none()
        if user is not None:
            return user

    return None


async def get_current_user(
    token: str | None = Depends(get_token_from_request),
    db: AsyncSession = Depends(get_db),  # noqa: B008
) -> User:
    """Get current authenticated user or raise 401."""
    settings = get_settings()

    # Check if auth is disabled
    if token is None and (not settings.auth.enabled or not settings.auth.require_auth):
        user = await get_current_user_optional(token, db)
        if user is not None:
            return user

        if settings.auth.dev_mode and settings.auth.dev_auto_user:
            global _did_report_missing_dev_auto_user
            if _did_report_missing_dev_auto_user is False:
                _did_report_missing_dev_auto_user = True
                logger.warning(
                    "dev_auto_user_not_found",
                    email=settings.auth.dev_auto_user,
                    action="answering 503 for unauthenticated requests",
                )
            raise api_error(status.HTTP_503_SERVICE_UNAVAILABLE, "dev_user_missing", "")

    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=error_detail("", "unauthorized"),
            headers={"WWW-Authenticate": "Bearer"},
        )

    auth_service = AuthService(
        settings.auth.jwt_secret or "", settings.auth.jwt_algorithm
    )

    payload = auth_service.decode_token(token)
    if payload is None or payload.get("type") != "access":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=error_detail("", "token_invalid"),
            headers={"WWW-Authenticate": "Bearer"},
        )

    result = await db.execute(
        select(User)
        .options(selectinload(User.role), selectinload(User.access_level))
        .filter_by(id=payload.get("user_id"), is_active=True)
    )
    user = result.scalar_one_or_none()

    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=error_detail("", "account_inactive"),
            headers={"WWW-Authenticate": "Bearer"},
        )

    return user


async def get_current_user_for_stream(
    token: str | None = Depends(get_token_from_request),
) -> User:
    """Authenticate a long-lived response without parking a pooled connection on it.

    `Depends(get_current_user)` hands the endpoint a session that FastAPI closes only
    once the response body is finished, because a dependency with `yield` exits through
    the request exit stack after streaming ends. That is fine for a JSON reply and wrong
    for a stream: an MJPEG view or an SSE session kept open by the dev UI pins an
    aiosqlite connection out of the five-connection pool for the whole view, and the
    bounded uvicorn shutdown drain (`timeout_graceful_shutdown`) abandons that request
    with the connection still checked out. The garbage collector then finalizes it once
    its worker thread is gone, which logs
    "The garbage collector is trying to clean up non-checked-in connection ... which
    will be dropped, as it cannot be safely terminated", and streams can starve the
    pool for every other request.

    Looking the user up in a session owned by this dependency closes it before the body
    starts streaming, so a stream holds no connection at all. The returned user carries
    its `role` and `access_level` already loaded (see the eager loads in
    `get_current_user`) and sessions never commit, so the attributes stay readable after
    close; long-lived routes authenticate on it and never pass it to the database.
    """
    async with AsyncSessionLocal() as db:
        return await get_current_user(token=token, db=db)


def relay_service_token_hash_problem() -> str | None:
    """Name what is wrong with the configured relay token digest, or None when it is usable.

    Docker compose passes the variable through as `${...:-}`, so a value lost from the
    device `.env` arrives as an empty string rather than being absent.
    """
    expected_digest = os.getenv(RELAY_SERVICE_TOKEN_SHA256_ENV, "")
    if expected_digest == "":
        return "hash_not_configured"
    if len(expected_digest) != 64 or any(
        char not in "0123456789abcdef" for char in expected_digest
    ):
        return "hash_malformed"
    return None


def report_relay_service_token_configuration() -> None:
    """Warn once at startup when the relay credential cannot be verified.

    Without a usable digest every relay request is refused with a plain 401, and the
    console portal only reports that robot authentication is unavailable.
    """
    problem = relay_service_token_hash_problem()
    if problem is not None:
        logger.warning(
            "relay_service_token_hash_unusable",
            reason=problem,
            env_var=RELAY_SERVICE_TOKEN_SHA256_ENV,
            impact="relay and console access to this robot will be refused",
        )


def _report_relay_service_token_rejection(request: Request, reason: str) -> None:
    now = time.monotonic()
    last_logged = _relay_rejection_last_logged.get(reason)
    if (
        last_logged is not None
        and now - last_logged < RELAY_REJECTION_LOG_INTERVAL_SECONDS
    ):
        return
    _relay_rejection_last_logged[reason] = now
    logger.warning(
        "relay_service_token_rejected",
        reason=reason,
        correlation_id=request_correlation_id(request),
        env_var=RELAY_SERVICE_TOKEN_SHA256_ENV,
    )


def _is_relay_service_token(request: Request, token: str) -> bool:
    """Validate a relay service bearer token without accepting it from query parameters.

    A relay-style token that fails is logged with the reason (never the token or a
    digest); the caller still answers with the generic user-token 401.
    """
    authorization = request.headers.get("Authorization", "")
    scheme, separator, header_token = authorization.partition(" ")
    if separator == "" or scheme.lower() != "bearer" or header_token != token:
        return False

    problem = relay_service_token_hash_problem()
    if problem is None:
        actual_digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        expected_digest = os.getenv(RELAY_SERVICE_TOKEN_SHA256_ENV, "")
        if hmac.compare_digest(actual_digest, expected_digest):
            return True
        problem = "mismatch"

    if token.startswith(RELAY_SERVICE_TOKEN_PREFIX):
        _report_relay_service_token_rejection(request, problem)
    return False


async def _get_relay_system_user(db: AsyncSession) -> User:
    result = await db.execute(
        select(User)
        .join(Role, User.role_id == Role.id)
        .options(selectinload(User.role), selectinload(User.access_level))
        .where(
            User.is_system.is_(True),
            User.is_active.is_(True),
            Role.name == "admin",
            # The recovery account is a break-glass operator login, never a relay
            # service identity; it must not win the lowest-id match when the
            # developer row is recreated with a higher id.
            User.email != RECOVERY_SYSTEM_USER_EMAIL,
        )
        .order_by(User.id)
    )
    user = result.scalars().first()
    if user is None:
        raise api_error(
            status.HTTP_503_SERVICE_UNAVAILABLE, "relay_identity_unavailable", ""
        )
    return user


async def get_relay_or_current_user(
    request: Request,
    token: str | None = Depends(get_token_from_request),
    db: AsyncSession = Depends(get_db),  # noqa: B008
) -> User:
    """Authenticate either the scoped relay service credential or a normal user JWT."""
    request.state.relay_service_authenticated = False
    if token is not None and _is_relay_service_token(request, token):
        request.state.relay_service_authenticated = True
        return await _get_relay_system_user(db)
    return await get_current_user(token, db)


async def get_relay_or_current_user_for_stream(
    request: Request,
    token: str | None = Depends(get_token_from_request),
) -> User:
    """Authenticate a long-lived response the same way `get_relay_or_current_user`
    does, without parking a pooled connection on it (see `get_current_user_for_stream`).

    `/api/robot/status` and `/api/robot/events` are the streams the dev UI keeps open
    for a whole session, so this is the dependency that most often held a connection.
    """
    async with AsyncSessionLocal() as db:
        return await get_relay_or_current_user(request=request, token=token, db=db)


def ensure_permissions(user: User, permissions: str | list[str]) -> None:
    """Raise 403 unless the user's role grants every permission."""
    if isinstance(permissions, str):
        permissions = [permissions]

    user_permissions = user.role.permissions or []
    for permission in permissions:
        if not has_permission(user_permissions, permission):
            raise api_error(
                status.HTTP_403_FORBIDDEN, "forbidden", "", permission=permission
            )


def require_permissions(permissions: str | list[str]) -> Callable:
    """Dependency to require specific permissions."""

    async def permission_checker(
        current_user: User = Depends(get_current_user),  # noqa: B008
    ) -> User:
        """Check if user has required permissions."""
        ensure_permissions(current_user, permissions)
        return current_user

    return permission_checker


def require_permissions_for_stream(permissions: str | list[str]) -> Callable:
    """`require_permissions` for routes that may answer with a long-lived stream, so
    the check holds no pooled connection (see `get_current_user_for_stream`)."""

    async def permission_checker(
        current_user: User = Depends(get_current_user_for_stream),  # noqa: B008
    ) -> User:
        ensure_permissions(current_user, permissions)
        return current_user

    return permission_checker


def require_relay_or_permissions(permissions: str | list[str]) -> Callable:
    """Allow the relay service on explicitly opted-in routes, otherwise enforce user permissions."""

    async def permission_checker(
        request: Request,
        current_user: User = Depends(get_relay_or_current_user),  # noqa: B008
    ) -> User:
        if getattr(request.state, "relay_service_authenticated", False):
            return current_user

        ensure_permissions(current_user, permissions)
        return current_user

    return permission_checker


async def require_relay_or_admin(
    request: Request,
    current_user: User = Depends(get_relay_or_current_user),  # noqa: B008
) -> User:
    """Allow the relay service credential or an administrator."""
    if getattr(request.state, "relay_service_authenticated", False):
        return current_user
    if current_user.role.name != "admin":
        raise api_error(status.HTTP_403_FORBIDDEN, "admin_required")
    return current_user


def can_user_retrieve_item(user: User, item: Item) -> bool:
    """
    Check if user can retrieve an item based on access level rules.

    Rules:
    1. Admin role users can retrieve any item
    2. Items with no access level can be retrieved by anyone
    3. Users with no access level can only retrieve items with no access level
    4. Users with an access level can retrieve items with same level or no level
    """
    if user.role.name == "admin":
        return True

    if item.access_level_id is None:
        return True

    if user.access_level_id is None:
        return False

    return user.access_level_id == item.access_level_id


async def get_websocket_user(websocket: WebSocket) -> User | None:
    """Token from the query string or the Authorization header, mirroring the
    dependency-injected path for image/streaming clients."""
    settings = get_settings()
    token = websocket.query_params.get("token")

    if token is None:
        authorization = websocket.headers.get("Authorization", "")
        scheme, separator, header_token = authorization.partition(" ")
        if separator == " " and scheme.lower() == "bearer":
            token = header_token

    async with AsyncSessionLocal() as db:
        if token is not None:
            auth_service = AuthService(
                settings.auth.jwt_secret or "", settings.auth.jwt_algorithm
            )
            payload = auth_service.decode_token(token)
            if payload is not None and payload.get("type") == "access":
                result = await db.execute(
                    select(User)
                    .options(selectinload(User.role), selectinload(User.access_level))
                    .filter_by(id=payload.get("user_id"), is_active=True)
                )
                user = result.scalar_one_or_none()
                if user is not None:
                    return user

        if settings.auth.dev_mode and settings.auth.dev_auto_user:
            result = await db.execute(
                select(User)
                .options(selectinload(User.role), selectinload(User.access_level))
                .filter_by(email=settings.auth.dev_auto_user, is_active=True)
            )
            user = result.scalar_one_or_none()
            if user is not None:
                return user

    return None
