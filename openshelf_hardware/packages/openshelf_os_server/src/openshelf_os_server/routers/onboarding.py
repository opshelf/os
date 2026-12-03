"""First-run onboarding endpoints.

The backend-owned state file is the source of truth for whether onboarding is
pending. Wi-Fi bootstrap routes are intentionally unauthenticated while that
state is pending. Completing onboarding requires the newly created admin to
authenticate.
"""
from openshelf_os_server.documentation import response_docs
from openshelf_os_server.errors import api_error
import asyncio
import logging
import os
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, status
from pydantic import BaseModel, EmailStr, field_validator
from sqlalchemy import select, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from openshelf_os.runtime_state import RuntimeStatePaths

from ..core.auth import AuthService
from ..database.models import User, Role
from ..database.session import get_db
from ..settings import get_settings
from . import wifi
from .auth_deps import require_permissions
from .users import UserResponse, _build_user_response

logger = logging.getLogger(__name__)

router = APIRouter(tags=["onboarding"])

# uvicorn runs a single process (see main.start), so this lock plus the
# re-count inside it is enough to serialize concurrent admin-user requests;
# the unique email constraint is the backstop.
_admin_user_lock = asyncio.Lock()
_onboarding_state_lock = asyncio.Lock()

ONBOARDING_STATE_PATH_ENV = "OPENSHELF_ONBOARDING_STATE_PATH"
ONBOARDING_PENDING = "pending"
ONBOARDING_COMPLETED = "completed"


class OnboardingStatus(BaseModel):
	needs_onboarding: bool


class AdminUserCreate(BaseModel):
	email: EmailStr
	pin: str
	first_name: str = "Admin"
	last_name: str = "User"

	@field_validator('pin')
	@classmethod
	def validate_pin(cls, v: str) -> str:
		if v.isdigit() is False:
			raise ValueError('PIN must contain only digits')
		if len(v) != 4:
			raise ValueError('PIN must be exactly 4 digits')
		return v


async def _count_regular_users(db: AsyncSession) -> int:
	result = await db.execute(select(func.count()).select_from(User).filter(~User.is_system))
	return int(result.scalar() or 0)


async def _list_regular_users(db: AsyncSession) -> list[User]:
	result = await db.execute(
		select(User)
		.options(selectinload(User.role), selectinload(User.access_level))
		.filter(~User.is_system)
		.order_by(User.id)
	)
	return list(result.scalars().all())


async def _take_over_admin(
	db: AsyncSession,
	existing_user: User,
	request: AdminUserCreate,
	auth_service: AuthService
) -> UserResponse:
	existing_user.pin_hash = str(auth_service.hash_pin(request.pin))
	existing_user.first_name = request.first_name
	existing_user.last_name = request.last_name
	existing_user.is_active = True
	await db.commit()
	await db.refresh(existing_user)
	logger.info("Onboarding admin PIN reset for %s", existing_user.email)
	return _build_user_response(existing_user)


def _onboarding_state_path() -> Path:
	override = os.getenv(ONBOARDING_STATE_PATH_ENV)
	if override:
		return Path(override).resolve()
	return RuntimeStatePaths.current().data_dir / ".onboarding_state"


def _read_onboarding_state() -> str | None:
	path = _onboarding_state_path()
	try:
		value = path.read_text(encoding="utf-8").strip().lower()
	except FileNotFoundError:
		return None
	except OSError as exc:
		raise RuntimeError(f"Could not read onboarding state from {path}") from exc

	if value not in {ONBOARDING_PENDING, ONBOARDING_COMPLETED}:
		raise RuntimeError(f"Invalid onboarding state in {path}: {value!r}")
	return value


def _write_onboarding_state(value: str) -> None:
	if value not in {ONBOARDING_PENDING, ONBOARDING_COMPLETED}:
		raise ValueError(f"Unsupported onboarding state: {value}")

	path = _onboarding_state_path()
	path.parent.mkdir(parents=True, exist_ok=True)
	temp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
	try:
		temp_path.write_text(f"{value}\n", encoding="utf-8")
		os.replace(temp_path, path)
	finally:
		temp_path.unlink(missing_ok=True)


async def ensure_onboarding_state(db: AsyncSession) -> str:
	"""Create explicit state once, migrating already-provisioned installations."""
	try:
		state = _read_onboarding_state()
		if state is not None:
			return state

		async with _onboarding_state_lock:
			state = _read_onboarding_state()
			if state is not None:
				return state

			state = ONBOARDING_COMPLETED if await _count_regular_users(db) > 0 else ONBOARDING_PENDING
			_write_onboarding_state(state)
			return state
	except (RuntimeError, ValueError, OSError) as exc:
		# A corrupt, unreadable, or unwritable state file is a device fault, not a client error.
		logger.error(f"Onboarding state unavailable: {exc}", exc_info=exc)
		raise api_error(status.HTTP_503_SERVICE_UNAVAILABLE, "onboarding_state_unavailable", "") from exc


async def require_first_run(db: AsyncSession = Depends(get_db)) -> None:
	if await ensure_onboarding_state(db) == ONBOARDING_COMPLETED:
		raise api_error(status.HTTP_403_FORBIDDEN, "onboarding_completed", "")


@router.get(
    "/status",
    response_model=OnboardingStatus,
    summary="Read first-run setup state",
    responses=response_docs(errors=(503,)),
)
async def get_onboarding_status(db: AsyncSession = Depends(get_db)) -> OnboardingStatus:
	"""Read first-run setup state.

	Public endpoint indicating whether onboarding is pending. The check ensures onboarding
	state exists; it is not a robot health check. A corrupt state file returns `503`.
	"""
	return OnboardingStatus(needs_onboarding=await ensure_onboarding_state(db) == ONBOARDING_PENDING)


@router.get(
    "/wifi/status",
    response_model=wifi.WifiStatus,
    dependencies=[Depends(require_first_run)],
    summary="Read Wi-Fi during first-run setup",
    responses=response_docs(errors=(403,)),
)
async def get_wifi_status() -> wifi.WifiStatus:
	"""Read Wi-Fi during first-run setup.

	Public only while onboarding is pending. Returns the active wireless connection state;
	after setup, use the authenticated Wi-Fi endpoint.
	"""
	return await wifi.active_status()


@router.get(
    "/wifi/networks",
    response_model=wifi.WifiNetworkList,
    dependencies=[Depends(require_first_run)],
    summary="Scan Wi-Fi during first-run setup",
    responses=response_docs(errors=(403,)),
)
async def list_wifi_networks() -> wifi.WifiNetworkList:
	"""Scan Wi-Fi during first-run setup.

	Public only while onboarding is pending. Scans for wireless networks; after setup, use
	the authenticated Wi-Fi endpoint.
	"""
	return await wifi.scan_networks()


@router.post(
    "/wifi/connect",
    response_model=wifi.WifiConnectResponse,
    dependencies=[Depends(require_first_run)],
    summary="Connect Wi-Fi during first-run setup",
    responses=response_docs(errors=(403,)),
)
async def connect_wifi(request: wifi.WifiConnectRequest) -> wifi.WifiConnectResponse:
	"""Connect Wi-Fi during first-run setup.

	Public only while onboarding is pending. Activates the supplied connection and persists
	it on success. Changing the device network can disconnect this client; failures roll
	back the pending connection.
	"""
	return await wifi.perform_connect(request.ssid, request.password)


@router.post(
    "/wifi/radio",
    response_model=wifi.WifiStatus,
    dependencies=[Depends(require_first_run)],
    summary="Switch the Wi-Fi radio during first-run setup",
    responses=response_docs(errors=(403, 500)),
)
async def switch_wifi_radio(request: wifi.WifiRadioRequest) -> wifi.WifiStatus:
	"""Switch the Wi-Fi radio during first-run setup.

	Public only while onboarding is pending. The wizard turns the radio on when the customer
	chooses Wi-Fi and off when they choose ethernet or offline; the customer is at the
	machine, so going offline is always allowed.
	"""
	return await wifi.set_radio(request.enabled, allow_offline=True)


@router.post(
    "/admin-user",
    response_model=UserResponse,
    summary="Create the first administrator",
    responses=response_docs(errors=(403, 409, 503)),
)
async def create_admin_user(
	request: AdminUserCreate,
	db: AsyncSession = Depends(get_db)
) -> UserResponse:
	"""Create the first administrator.

	Public only while onboarding is pending. Creates the initial administrator using the
	provisioned admin role. When the pending installation already holds exactly the
	requested administrator - the wizard created it and never reached /complete - the
	retry resets that account's PIN instead of failing, so an interrupted setup can be
	finished. Returns `409` when a different regular user exists and `403` after
	onboarding is complete.
	"""
	async with _admin_user_lock:
		if await ensure_onboarding_state(db) == ONBOARDING_COMPLETED:
			raise api_error(status.HTTP_403_FORBIDDEN, "onboarding_completed", "")

		role_result = await db.execute(select(Role).filter(Role.name == "admin"))
		admin_role = role_result.scalar_one_or_none()
		if admin_role is None:
			raise api_error(status.HTTP_503_SERVICE_UNAVAILABLE, "admin_role_unavailable", "")

		regular_users = await _list_regular_users(db)
		if len(regular_users) > 1:
			raise api_error(status.HTTP_409_CONFLICT, "admin_already_created", "")

		settings = get_settings()
		auth_service = AuthService(
			settings.auth.jwt_secret or "",
			settings.auth.jwt_algorithm
		)

		if len(regular_users) == 1:
			existing_user = regular_users[0]
			if existing_user.email != request.email or existing_user.role_id != admin_role.id:
				raise api_error(status.HTTP_409_CONFLICT, "admin_already_created", "")

			# The wizard created this administrator but onboarding never completed, for
			# example because the client was reloaded before it posted /complete. Take
			# over the interrupted setup instead of stranding the device on a 409 the
			# wizard cannot get past.
			return await _take_over_admin(db, existing_user, request, auth_service)

		user = User(
			email=request.email,
			first_name=request.first_name,
			last_name=request.last_name,
			pin_hash=auth_service.hash_pin(request.pin),
			role_id=admin_role.id,
			is_active=True
		)

		admin_role_id = admin_role.id
		db.add(user)
		try:
			await db.commit()
		except IntegrityError:
			# The email is already taken despite the check above (another process, or a
			# system user the regular-user listing skips). Take over only the same
			# interrupted admin; anything else is the same conflict as above.
			await db.rollback()
			conflict_result = await db.execute(
				select(User)
				.options(selectinload(User.role), selectinload(User.access_level))
				.filter(User.email == request.email)
			)
			conflicting_user = conflict_result.scalar_one_or_none()
			if conflicting_user is None or conflicting_user.is_system or conflicting_user.role_id != admin_role_id:
				raise api_error(status.HTTP_409_CONFLICT, "admin_already_created", "") from None
			return await _take_over_admin(db, conflicting_user, request, auth_service)
		await db.refresh(user)

		user_result = await db.execute(
			select(User).options(selectinload(User.role), selectinload(User.access_level)).filter(User.id == user.id)
		)
		return _build_user_response(user_result.scalar_one())


@router.post(
    "/complete",
    response_model=OnboardingStatus,
    dependencies=[Depends(require_permissions("users:write"))],
    summary="Complete first-run setup",
    responses=response_docs(errors=(401, 403, 503)),
)
async def complete_onboarding() -> OnboardingStatus:
	"""Complete first-run setup.

	Requires `users:write`. Marks onboarding complete, disabling the public first-run
	mutation endpoints. Returns `needs_onboarding=false`.
	"""
	try:
		_write_onboarding_state(ONBOARDING_COMPLETED)
	except (RuntimeError, ValueError, OSError) as exc:
		# A corrupt, unreadable, or unwritable state file is a device fault, not a client error.
		logger.error(f"Onboarding state unavailable: {exc}", exc_info=exc)
		raise api_error(status.HTTP_503_SERVICE_UNAVAILABLE, "onboarding_state_unavailable", "") from exc
	return OnboardingStatus(needs_onboarding=False)
