import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import openshelf_os_server.core.robot as robot_module
import openshelf_os_server.main as main_module
import pytest
from openshelf_os.operating_mode import OperatingMode
from openshelf_os_server.core.auth import AuthService
from openshelf_os_server.core.init_progress import get_init_tracker
from openshelf_os_server.core.login import resolve_identifier
from openshelf_os_server.database.models import AuditLog, Role, User
from openshelf_os_server.database.session import AsyncSessionLocal
from openshelf_os_server.settings import (
    DEFAULT_DEVELOPER_PIN,
    DEVELOPER_PIN_ENV,
    DEVELOPER_SYSTEM_USER_EMAIL,
    RECOVERY_SYSTEM_USER_EMAIL,
    get_settings,
)
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession


async def _clear_recovery_rows(db: AsyncSession) -> None:
    """Delete every user row for the reserved recovery address.

    The match is case-insensitive because a field database can hold
    person-owned case variants of the reserved address.
    """
    await _clear_user_rows(db, RECOVERY_SYSTEM_USER_EMAIL, case_insensitive=True)


async def _clear_user_rows(
    db: AsyncSession, email: str, *, case_insensitive: bool = False
) -> None:
    """Delete every user row stored under `email` and their audit rows.

    Audit rows referencing a user must be deleted first (users.id is an FK),
    and this ordering is shared by every caller, so keep it in one place.
    With `case_insensitive` the address match folds case, which the reserved
    recovery address needs for person-owned case variants. The session-scoped
    seeded_db fixture never resets users, so each system user test clears its
    own address before seeding and again in its teardown.
    """
    predicate = (
        func.lower(User.email) == email if case_insensitive else User.email == email
    )
    row_ids = list((await db.execute(select(User.id).where(predicate))).scalars())
    for row_id in row_ids:
        await db.execute(delete(AuditLog).where(AuditLog.user_id == row_id))
        await db.execute(delete(User).where(User.id == row_id))


@pytest.mark.anyio
async def test_lifespan_recovers_workflows_before_hardware_init_failure(
    monkeypatch,
) -> None:
    events: list[str] = []

    @asynccontextmanager
    async def schema_connection():
        yield SimpleNamespace(run_sync=AsyncMock())

    class Session:
        async def __aenter__(self):
            return MagicMock()

        async def __aexit__(self, *_args):
            return False

    async def failed_hardware_initialization() -> None:
        events.append("hardware_init_failure")

    bin_service = SimpleNamespace(
        sync_config=AsyncMock(side_effect=lambda: events.append("sync_bins")),
        recover_interrupted_workflows=AsyncMock(
            side_effect=lambda: events.append("recover_workflows")
        ),
    )
    runtime_paths = SimpleNamespace(
        mode=OperatingMode.production,
        config_path="config.json",
        database_path="base.db",
        calibration_dir="calibration",
    )
    monkeypatch.setattr(main_module.RuntimeStatePaths, "current", lambda: runtime_paths)
    monkeypatch.setattr(
        main_module,
        "get_settings",
        lambda: SimpleNamespace(
            robot=SimpleNamespace(enabled=True),
            auth=SimpleNamespace(dev_mode=False, dev_auto_user=None),
        ),
    )
    monkeypatch.setattr(main_module, "_run_migrations", lambda: None)
    monkeypatch.setattr(main_module, "engine", SimpleNamespace(begin=schema_connection))
    monkeypatch.setattr(main_module, "AsyncSessionLocal", Session)
    monkeypatch.setattr(main_module, "BinStorageService", lambda _session: bin_service)
    monkeypatch.setattr(main_module, "recover_storage_layout", AsyncMock())
    monkeypatch.setattr(
        main_module, "_ensure_default_roles_and_access_levels", AsyncMock()
    )
    monkeypatch.setattr(
        main_module, "restore_cycle_test_inventory", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(main_module, "_ensure_default_role_permissions", AsyncMock())
    monkeypatch.setattr(main_module, "_ensure_developer_user", AsyncMock())
    monkeypatch.setattr(main_module, "_ensure_recovery_user", AsyncMock())
    monkeypatch.setattr(main_module, "_apply_mode_transition", AsyncMock())
    monkeypatch.setattr(main_module.onboarding, "ensure_onboarding_state", AsyncMock())
    monkeypatch.setattr(
        main_module, "init_robot_worker", failed_hardware_initialization
    )
    monkeypatch.setattr(main_module, "_get_tool_camera_url", lambda _settings: None)
    monkeypatch.setattr(main_module, "_get_overhead_camera_url", lambda _settings: None)
    monkeypatch.setattr(main_module, "_get_overview_camera_urls", lambda _settings: {})
    monkeypatch.setattr(main_module, "init_iobox_sizer", AsyncMock())
    monkeypatch.setattr(
        main_module, "get_iobox_sizer_status", lambda: {"enabled": False}
    )
    monkeypatch.setattr(main_module, "stop_robot_worker", AsyncMock())
    monkeypatch.setattr(main_module, "stop_iobox_sizer", AsyncMock())
    monkeypatch.setattr(main_module, "start_crash_video_recorder", AsyncMock())
    monkeypatch.setattr(main_module, "stop_crash_video_recorder", AsyncMock())
    monkeypatch.setattr(main_module, "stop_all_camera_streams", AsyncMock())

    async with main_module.lifespan(main_module.app):
        await asyncio.sleep(0)
        assert events == ["sync_bins", "recover_workflows", "hardware_init_failure"]


@pytest.mark.anyio
async def test_lifespan_startup_runs_recovery_user_repair_exactly_once(
    monkeypatch,
) -> None:
    # Regression guard: the other recovery-user tests call _ensure_recovery_user
    # directly, so removing its invocation from the startup path keeps the suite
    # green while the repair never runs on a real boot. Start the lifespan with
    # every persistent-state startup step stubbed and assert the recovery repair
    # runs exactly once, alongside its sibling steps.

    @asynccontextmanager
    async def schema_connection():
        yield SimpleNamespace(run_sync=AsyncMock())

    class Session:
        async def __aenter__(self):
            return MagicMock()

        async def __aexit__(self, *_args):
            return False

    runtime_paths = SimpleNamespace(
        mode=OperatingMode.production,
        config_path="config.json",
        database_path="base.db",
        calibration_dir="calibration",
    )
    monkeypatch.setattr(main_module.RuntimeStatePaths, "current", lambda: runtime_paths)
    monkeypatch.setattr(
        main_module,
        "get_settings",
        lambda: SimpleNamespace(
            robot=SimpleNamespace(enabled=True),
            auth=SimpleNamespace(dev_mode=False, dev_auto_user=None),
        ),
    )
    monkeypatch.setattr(main_module, "_run_migrations", lambda: None)
    monkeypatch.setattr(main_module, "engine", SimpleNamespace(begin=schema_connection))
    monkeypatch.setattr(main_module, "AsyncSessionLocal", Session)
    bin_service = SimpleNamespace(
        sync_config=AsyncMock(), recover_interrupted_workflows=AsyncMock()
    )
    monkeypatch.setattr(main_module, "BinStorageService", lambda _session: bin_service)
    startup_steps = {
        name: AsyncMock()
        for name in (
            "_ensure_default_roles_and_access_levels",
            "_ensure_default_role_permissions",
            "_ensure_developer_user",
            "_ensure_recovery_user",
            "_apply_mode_transition",
            "restore_cycle_test_inventory",
            "recover_storage_layout",
        )
    }
    for name, step_mock in startup_steps.items():
        monkeypatch.setattr(main_module, name, step_mock)
    monkeypatch.setattr(main_module.onboarding, "ensure_onboarding_state", AsyncMock())
    monkeypatch.setattr(main_module, "init_robot_worker", AsyncMock())
    monkeypatch.setattr(main_module, "_get_tool_camera_url", lambda _settings: None)
    monkeypatch.setattr(main_module, "_get_overhead_camera_url", lambda _settings: None)
    monkeypatch.setattr(main_module, "_get_overview_camera_urls", lambda _settings: {})
    monkeypatch.setattr(main_module, "init_iobox_sizer", AsyncMock())
    monkeypatch.setattr(
        main_module, "get_iobox_sizer_status", lambda: {"enabled": False}
    )
    monkeypatch.setattr(main_module, "stop_robot_worker", AsyncMock())
    monkeypatch.setattr(main_module, "stop_iobox_sizer", AsyncMock())
    monkeypatch.setattr(main_module, "start_crash_video_recorder", AsyncMock())
    monkeypatch.setattr(main_module, "stop_crash_video_recorder", AsyncMock())
    monkeypatch.setattr(main_module, "stop_all_camera_streams", AsyncMock())

    async with main_module.lifespan(main_module.app):
        await asyncio.sleep(0)

    startup_steps["_ensure_recovery_user"].assert_awaited_once()
    for name, step_mock in startup_steps.items():
        assert step_mock.call_count == 1, (
            f"{name} did not run exactly once during lifespan startup"
        )
    assert bin_service.sync_config.call_count == 1
    assert bin_service.recover_interrupted_workflows.call_count == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    (
        "has_active_bin_workflow",
        "restarted_mid_motion",
        "latched",
        "expected_home_on_init",
    ),
    [
        (False, False, False, True),
        (True, False, False, False),
        (False, True, False, False),
        (False, False, True, True),
    ],
)
async def test_robot_initialization_checks_recovered_bin_workflows_before_configuring_motion(
    monkeypatch,
    has_active_bin_workflow,
    restarted_mid_motion,
    latched,
    expected_home_on_init,
):
    events: list[str] = []
    robot = MagicMock()
    robot.get_init_component_names.return_value = []
    robot.set_tray_latch = MagicMock(
        side_effect=lambda _write, _latched: events.append("latch")
    )
    monkeypatch.setattr(robot_module.tray_latch, "read", lambda: latched)
    robot.configure = AsyncMock(
        side_effect=lambda **_kwargs: events.append("configure")
    )
    worker = MagicMock()
    worker.connect = AsyncMock()
    worker.start = AsyncMock()
    worker.get_status_snapshot = AsyncMock()
    listener = MagicMock()
    listener.start = AsyncMock()
    storage_service = MagicMock()
    storage_service.get_all_occupied_cells = AsyncMock(return_value=[])

    async def read_active_bin_workflow() -> bool:
        events.append("active_workflow")
        return has_active_bin_workflow

    monkeypatch.setattr(robot_module, "validate_robot_config", lambda: None)
    monkeypatch.setattr(robot_module.r, "Robot", lambda: robot)
    monkeypatch.setattr(
        robot_module,
        "_has_active_bin_workflow",
        read_active_bin_workflow,
    )
    monkeypatch.setattr(
        robot_module, "StorageService", lambda _session: storage_service
    )
    monkeypatch.setattr(
        robot_module, "sync_robot_cell_locations", AsyncMock()
    )
    monkeypatch.setattr(
        robot_module.r_worker, "RobotWorker", lambda _robot, **_kwargs: worker
    )
    monkeypatch.setattr(robot_module, "RobotEventListener", lambda _worker: listener)
    monkeypatch.setattr(robot_module, "_barcode_enabled", lambda: False)
    monkeypatch.setattr(robot_module, "_printer_enabled", lambda: False)
    monkeypatch.setattr(robot_module, "_home_on_init_enabled", lambda: True)
    monkeypatch.setattr(
        robot_module, "interrupted_mid_motion", lambda: restarted_mid_motion
    )
    monkeypatch.setattr(
        robot_module, "_interrupted_bin_crash_reason", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(robot_module, "_is_any_tray_out", AsyncMock(return_value=False))
    monkeypatch.setattr(robot_module, "robot_worker", None)
    monkeypatch.setattr(robot_module, "robot_instance", None)
    monkeypatch.setattr(robot_module, "event_listener", None)
    get_init_tracker().reset()

    class Session:
        async def __aenter__(self):
            return MagicMock()

        async def __aexit__(self, *_args):
            return False

    monkeypatch.setattr(robot_module, "AsyncSessionLocal", Session)

    await robot_module.init_robot_worker()

    # The latch is wired before configure, so a deferral during configure is durable too.
    assert events == ["active_workflow", "latch", "configure"]
    robot.set_tray_latch.assert_called_once_with(robot_module.tray_latch.write, latched)
    # The durable signs of an interrupted motion, or a latched tray, keep the gripper from
    # activating on a tray; only the motion signs also skip the home (the tool decides on a latch).
    robot.configure.assert_awaited_once_with(
        isolate=True,
        home_on_init=expected_home_on_init,
        tray_may_be_on_tool=has_active_bin_workflow or restarted_mid_motion or latched,
    )
    if has_active_bin_workflow:
        worker.set_needs_home.assert_called_once_with(
            "Automatic homing disabled on initialization",
            axes=sorted(robot_module.CRITICAL_MOTOR_COMPONENTS),
        )
        worker.set_crash_state.assert_not_called()
    elif restarted_mid_motion:
        # The operator resets a robot that stopped mid-command; nothing homes on its own.
        worker.set_needs_home.assert_called_once_with(
            robot_module.SERVICE_RESTARTED_MID_MOTION_REASON,
            axes=sorted(robot_module.CRITICAL_MOTOR_COMPONENTS),
        )
        worker.set_crash_state.assert_called_once_with(
            robot_module.SERVICE_RESTARTED_MID_MOTION_REASON
        )
    else:
        worker.set_needs_home.assert_not_called()
        worker.set_crash_state.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize(
    (
        "has_active_bin_workflow",
        "failed_motor_components",
        "skip_reason",
        "expected_reason",
        "expected_axes",
    ),
    [
        (
            True,
            [],
            None,
            "Automatic homing disabled on initialization",
            sorted(robot_module.CRITICAL_MOTOR_COMPONENTS),
        ),
        (
            False,
            ["x_axis"],
            None,
            "Startup failed for motion components: x_axis",
            ["x_axis"],
        ),
        # Open cabinet doors skip the startup home; unhomed axes must not come up ready.
        (
            False,
            [],
            "Startup homing skipped because the cabinet doors were open",
            "Startup homing skipped because the cabinet doors were open",
            sorted(robot_module.CRITICAL_MOTOR_COMPONENTS),
        ),
    ],
)
async def test_robot_initialization_blocks_startup_scans_before_worker_exposure(
    monkeypatch,
    has_active_bin_workflow,
    failed_motor_components,
    skip_reason,
    expected_reason,
    expected_axes,
):
    events: list[str] = []
    robot = MagicMock()
    robot.get_init_component_names.return_value = ["x_axis"]

    async def configure(**_kwargs):
        events.append("configure")
        for component in failed_motor_components:
            get_init_tracker().report(component, "failed", reason="startup fault")
        return skip_reason

    robot.configure = configure

    class StartupWorker:
        def __init__(self) -> None:
            self.is_needs_home = False
            self.return_enqueued = False

        def set_needs_home(self, reason, *, axes) -> None:
            assert reason == expected_reason
            assert axes == expected_axes
            self.is_needs_home = True
            events.append("needs_home")

        def inject_awaiting_operator(self, boundary: str) -> None:
            if self.is_needs_home:
                events.append(f"{boundary}_scan_blocked")
            else:
                self.return_enqueued = True
                events.append(f"{boundary}_return_enqueued")

        async def connect(self) -> None:
            self.inject_awaiting_operator("scanner_connect")

        async def start(self) -> None:
            self.inject_awaiting_operator("command_start")

        async def get_status_snapshot(self, force_refresh=False) -> None:
            return None

        async def shutdown(self) -> None:
            return None

    worker = StartupWorker()

    class Listener:
        async def start(self) -> None:
            assert robot_module.robot_worker is None
            worker.inject_awaiting_operator("event_listener")

        async def stop(self) -> None:
            return None

    listener = Listener()
    storage_service = MagicMock()
    storage_service.get_all_occupied_cells = AsyncMock(return_value=[])

    async def read_active_bin_workflow() -> bool:
        events.append("active_workflow")
        return has_active_bin_workflow

    async def report_scanner_status(candidate) -> None:
        assert candidate is worker
        worker.inject_awaiting_operator("scanner_status")

    class Session:
        async def __aenter__(self):
            return MagicMock()

        async def __aexit__(self, *_args):
            return False

    monkeypatch.setattr(robot_module, "validate_robot_config", lambda: None)
    monkeypatch.setattr(robot_module.r, "Robot", lambda: robot)
    monkeypatch.setattr(
        robot_module,
        "_has_active_bin_workflow",
        read_active_bin_workflow,
    )
    monkeypatch.setattr(
        robot_module, "StorageService", lambda _session: storage_service
    )
    monkeypatch.setattr(
        robot_module, "sync_robot_cell_locations", AsyncMock()
    )
    monkeypatch.setattr(
        robot_module.r_worker, "RobotWorker", lambda _robot, **_kwargs: worker
    )
    monkeypatch.setattr(robot_module, "RobotEventListener", lambda _worker: listener)
    monkeypatch.setattr(robot_module, "_report_scanner_status", report_scanner_status)
    monkeypatch.setattr(robot_module, "_is_any_tray_out", AsyncMock(return_value=False))
    monkeypatch.setattr(robot_module, "_barcode_enabled", lambda: True)
    monkeypatch.setattr(robot_module, "_printer_enabled", lambda: False)
    monkeypatch.setattr(robot_module, "_home_on_init_enabled", lambda: True)
    monkeypatch.setattr(robot_module, "robot_worker", None)
    monkeypatch.setattr(robot_module, "robot_instance", None)
    monkeypatch.setattr(robot_module, "event_listener", None)
    monkeypatch.setattr(robot_module, "AsyncSessionLocal", Session)
    get_init_tracker().reset()

    await robot_module.init_robot_worker()

    assert events == [
        "active_workflow",
        "configure",
        "needs_home",
        "scanner_connect_scan_blocked",
        "scanner_status_scan_blocked",
        "command_start_scan_blocked",
        "event_listener_scan_blocked",
    ]
    assert worker.return_enqueued is False
    assert robot_module.robot_worker is worker


@pytest.mark.anyio
async def test_ensure_recovery_user_repairs_a_person_owned_row(
    seeded_db: AsyncGenerator[None, None],
) -> None:
    # users.py blocks duplicate emails but not reserved system addresses, so a
    # person can own recovery@opshelf.com. Startup must restore the admin role
    # and is_system/is_active, and replace the former owner's PIN hash so their
    # old PIN no longer authenticates through the reserved address.
    seeded_pin = "4321"
    settings = get_settings()
    auth = AuthService(settings.auth.jwt_secret, settings.auth.jwt_algorithm)

    async with AsyncSessionLocal() as db:
        await _clear_recovery_rows(db)
        operator_role_id = (
            await db.execute(select(Role.id).where(Role.name == "operator"))
        ).scalar_one()
        admin_role_id = (
            await db.execute(select(Role.id).where(Role.name == "admin"))
        ).scalar_one()
        seeded = User(
            email=RECOVERY_SYSTEM_USER_EMAIL,
            first_name="Former",
            last_name="Owner",
            pin_hash=auth.hash_pin(seeded_pin),
            role_id=operator_role_id,
            is_active=False,
            is_system=False,
        )
        db.add(seeded)
        await db.flush()
        seeded_id = seeded.id
        await db.commit()

    try:
        await main_module._ensure_recovery_user()

        async with AsyncSessionLocal() as db:
            repaired = (
                await db.execute(select(User).filter(User.id == seeded_id))
            ).scalar_one()
            assert repaired.role_id == admin_role_id
            assert repaired.is_system is True
            assert repaired.is_active is True
            assert auth.verify_pin(seeded_pin, repaired.pin_hash) is False
    finally:
        async with AsyncSessionLocal() as db:
            await _clear_recovery_rows(db)
            await db.commit()


@pytest.mark.anyio
async def test_recovery_user_repair_matches_reserved_email_case_insensitively(
    seeded_db: AsyncGenerator[None, None],
) -> None:
    # EmailStr preserves local-part case and pre-branch uniqueness was case-sensitive,
    # so a field database can hold a person-owned "Recovery@opshelf.com" row next to
    # the reserved address. The startup repair must find it case-insensitively and
    # repair it in place: an exact-match lookup would miss that row and seed the
    # canonical lowercase row, and the case-duplicate pair would leave the
    # break-glass recovery lookup unusable. Person sign-in resolves such a pair to
    # the oldest row, but the break-glass lookup passes ambiguous="error" and the
    # error policy surfaces the resulting MultipleResultsFound as 503.
    variant_email = "Recovery@opshelf.com"
    seeded_pin = "4321"
    settings = get_settings()
    auth = AuthService(settings.auth.jwt_secret, settings.auth.jwt_algorithm)

    async with AsyncSessionLocal() as db:
        await _clear_recovery_rows(db)
        operator_role_id = (
            await db.execute(select(Role.id).where(Role.name == "operator"))
        ).scalar_one()
        admin_role_id = (
            await db.execute(select(Role.id).where(Role.name == "admin"))
        ).scalar_one()
        db.add(
            User(
                email=variant_email,
                first_name="Former",
                last_name="Owner",
                pin_hash=auth.hash_pin(seeded_pin),
                role_id=operator_role_id,
                is_active=True,
                is_system=False,
            )
        )
        await db.commit()
        seeded_id = (
            await db.execute(select(User.id).where(User.email == variant_email))
        ).scalar_one()

    try:
        await main_module._ensure_recovery_user()

        async with AsyncSessionLocal() as db:
            matches = (
                (
                    await db.execute(
                        select(User).where(
                            func.lower(User.email) == RECOVERY_SYSTEM_USER_EMAIL
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(matches) == 1  # repaired in place, no case-duplicate seeded
            repaired = matches[0]
            assert repaired.id == seeded_id
            assert repaired.is_system is True
            assert repaired.is_active is True
            assert repaired.role_id == admin_role_id
            assert auth.verify_pin(seeded_pin, repaired.pin_hash) is False
            # The stored address must be exactly canonical: exact-match consumers
            # of the reserved address (the relay-identity exclusion in
            # routers/auth_deps.py) would otherwise keep matching the mixed-case
            # row and let it win the lowest-id relay match.
            assert repaired.email == RECOVERY_SYSTEM_USER_EMAIL

            # Sign-in resolution must still succeed after canonicalization and
            # resolve specifically to the repaired canonical row: the default
            # duplicate policy would pick the oldest row even over a surviving
            # case-duplicate pair.
            resolved = await resolve_identifier(db, variant_email)
            assert resolved is not None
            assert resolved.email == RECOVERY_SYSTEM_USER_EMAIL
            assert resolved.id == seeded_id
    finally:
        async with AsyncSessionLocal() as db:
            await _clear_recovery_rows(db)
            await db.commit()


@pytest.mark.anyio
async def test_recovery_user_repair_skips_ambiguous_case_variants(
    seeded_db: AsyncGenerator[None, None],
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Pre-branch uniqueness was case-sensitive, so a field database can hold both
    # "Recovery@opshelf.com" and the canonical lowercase row. Repairing one would
    # silently corrupt the other owner's row, and a scalar lookup would abort
    # startup with MultipleResultsFound; the repair must skip both rows, warn with
    # both ids, and leave the data for an operator to resolve.
    variant_email = "Recovery@opshelf.com"
    settings = get_settings()
    auth = AuthService(settings.auth.jwt_secret, settings.auth.jwt_algorithm)

    async with AsyncSessionLocal() as db:
        await _clear_recovery_rows(db)
        operator_role_id = (
            await db.execute(select(Role.id).where(Role.name == "operator"))
        ).scalar_one()
        seeded_ids: list[int] = []
        for email in (variant_email, RECOVERY_SYSTEM_USER_EMAIL):
            row = User(
                email=email,
                first_name="Former",
                last_name="Owner",
                pin_hash=auth.hash_pin("4321"),
                role_id=operator_role_id,
                is_active=True,
                is_system=False,
            )
            db.add(row)
            await db.flush()
            seeded_ids.append(row.id)
        await db.commit()

    try:
        with caplog.at_level(logging.WARNING):
            await main_module._ensure_recovery_user()

        async with AsyncSessionLocal() as db:
            matches = (
                (
                    await db.execute(
                        select(User).where(
                            func.lower(User.email) == RECOVERY_SYSTEM_USER_EMAIL
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert sorted(row.id for row in matches) == sorted(seeded_ids)
            for row in matches:
                # Untouched: no repair, no canonicalization, no crash.
                assert row.is_system is False
                assert row.is_active is True
                assert row.role_id == operator_role_id
            assert {row.email for row in matches} == {
                variant_email,
                RECOVERY_SYSTEM_USER_EMAIL,
            }

        warnings = [
            record
            for record in caplog.records
            if record.getMessage() == "recovery_user_case_variants_ambiguous"
        ]
        assert len(warnings) == 1
        assert sorted(warnings[0].user_ids) == sorted(seeded_ids)
    finally:
        async with AsyncSessionLocal() as db:
            await _clear_recovery_rows(db)
            await db.commit()


@pytest.mark.anyio
async def test_ensure_developer_user_repairs_only_the_fields_it_owns(
    seeded_db: AsyncGenerator[None, None],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The developer repair owns the reserved row's is_system flag and its PIN and
    # nothing else: unlike the recovery repair it leaves a demoted role and an
    # inactive flag alone, and the three markers below are the only record that the
    # startup pass saw this row at all.
    settings = get_settings()
    auth = AuthService(settings.auth.jwt_secret, settings.auth.jwt_algorithm)
    monkeypatch.delenv(DEVELOPER_PIN_ENV, raising=False)
    monkeypatch.setattr(
        main_module, "get_operating_mode", lambda: OperatingMode.development
    )

    async with AsyncSessionLocal() as db:
        await _clear_user_rows(db, DEVELOPER_SYSTEM_USER_EMAIL)
        operator_role_id = (
            await db.execute(select(Role.id).where(Role.name == "operator"))
        ).scalar_one()
        db.add(
            User(
                email=DEVELOPER_SYSTEM_USER_EMAIL,
                first_name="Former",
                last_name="Owner",
                pin_hash=auth.hash_pin("4321"),
                role_id=operator_role_id,
                is_active=False,
                is_system=False,
            )
        )
        await db.commit()

    try:
        with caplog.at_level(logging.INFO):
            await main_module._ensure_developer_user()

        async with AsyncSessionLocal() as db:
            repaired = (
                await db.execute(
                    select(User).filter(User.email == DEVELOPER_SYSTEM_USER_EMAIL)
                )
            ).scalar_one()
            assert repaired.is_system is True
            assert auth.verify_pin(DEFAULT_DEVELOPER_PIN, repaired.pin_hash) is True
            assert auth.verify_pin("4321", repaired.pin_hash) is False
            # Left alone on purpose: only the recovery repair restores these.
            assert repaired.role_id == operator_role_id
            assert repaired.is_active is False

        markers = [
            record.getMessage()
            for record in caplog.records
            if record.getMessage().startswith("developer_user_")
        ]
        assert markers == [
            "developer_user_marked_system",
            "developer_user_pin_reset",
            "developer_user_exists",
        ]
        pin_reset = next(
            record
            for record in caplog.records
            if record.getMessage() == "developer_user_pin_reset"
        )
        assert pin_reset.pin_source == "default"
        assert pin_reset.email == DEVELOPER_SYSTEM_USER_EMAIL
    finally:
        async with AsyncSessionLocal() as db:
            await _clear_user_rows(db, DEVELOPER_SYSTEM_USER_EMAIL)
            await db.commit()


@pytest.mark.anyio
async def test_ensure_dev_auto_user_seeds_then_activates_the_configured_row(
    seeded_db: AsyncGenerator[None, None],
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The dev-mode fallback identity is created only here, and no other test drives
    # _ensure_dev_auto_user, so its seed, its in-place activation of an inactive row
    # and its markers are pinned at this level: an unseeded or deactivated row makes
    # every unauthenticated request answer 503.
    email = "kiosk@opshelf.com"
    settings = get_settings()
    auth = AuthService(settings.auth.jwt_secret, settings.auth.jwt_algorithm)

    async with AsyncSessionLocal() as db:
        await _clear_user_rows(db, email)
        admin_role_id = (
            await db.execute(select(Role.id).where(Role.name == "admin"))
        ).scalar_one()
        await db.commit()

    try:
        await main_module._ensure_dev_auto_user(email)

        async with AsyncSessionLocal() as db:
            seeded = (
                await db.execute(select(User).filter(User.email == email))
            ).scalar_one()
            seeded_id = seeded.id
            assert seeded.first_name == "Kiosk"
            assert seeded.last_name == "User"
            assert seeded.role_id == admin_role_id
            assert seeded.is_system is True
            assert seeded.is_active is True
            assert auth.verify_pin(DEFAULT_DEVELOPER_PIN, seeded.pin_hash) is True

        # An inactive row is activated in place instead of duplicated.
        async with AsyncSessionLocal() as db:
            inactive = (
                await db.execute(select(User).filter(User.id == seeded_id))
            ).scalar_one()
            inactive.is_active = False
            await db.commit()

        with caplog.at_level(logging.INFO):
            await main_module._ensure_dev_auto_user(email)

        async with AsyncSessionLocal() as db:
            matches = (
                (await db.execute(select(User).filter(User.email == email)))
                .scalars()
                .all()
            )
            assert [row.id for row in matches] == [seeded_id]
            assert matches[0].is_active is True

        activated = [
            record
            for record in caplog.records
            if record.getMessage() == "dev_auto_user_activated"
        ]
        assert len(activated) == 1
        assert activated[0].email == email
        assert [
            record
            for record in caplog.records
            if record.getMessage() == "dev_auto_user_created"
        ] == []

        # An active row short-circuits the whole repair, so it logs nothing at all.
        caplog.clear()
        with caplog.at_level(logging.INFO):
            await main_module._ensure_dev_auto_user(email)
        assert [
            record
            for record in caplog.records
            if record.getMessage().startswith("dev_auto_user_")
        ] == []
    finally:
        async with AsyncSessionLocal() as db:
            await _clear_user_rows(db, email)
            await db.commit()
