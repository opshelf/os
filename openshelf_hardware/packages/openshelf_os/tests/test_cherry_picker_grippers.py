"""The tube gripper measures its stroke before any percent move and refuses them when homing
did not move the jaws; the revolute reports success only on arrival. Real drivers on a
simulated drive bus."""

from dataclasses import replace

import pytest
from hardware.exceptions import MotorError
from hardware.motors import ic42_drive
from hardware.motors.ic42_drive import Register, split_int32, to_int32
from openshelf_os.cherry_picker import revolute as revolute_module
from openshelf_os.cherry_picker.models import RevoluteConfig, TubeGripperConfig
from openshelf_os.cherry_picker.revolute import Revolute
from openshelf_os.cherry_picker.tube_gripper import TubeGripper
from openshelf_os.exceptions import MovementError

STEPS = 4
OPEN_STROKE = 5500  # pulses from the closed stall point to the open stop
OPEN_OFFSET = 500


class SimDrive:
    """An IC42 drive: moves cover STEPS position reads. A collision-home run ends with the
    stall point backed off by the command's offset and made 0. A frozen drive accepts every
    command and never moves."""

    def __init__(self, *, frozen: bool = False) -> None:
        self.frozen = frozen
        self.position = 0
        self.path: list[int] = []
        self.registers: dict[int, int] = {}

    def _travel(self, end: int, final: int | None = None) -> None:
        if self.frozen:
            return
        start = self.position
        self.path = [start + (end - start) * i // STEPS for i in range(1, STEPS + 1)]
        if final is not None:
            self.path.append(final)

    def read(self, address: int, count: int) -> tuple[int, ...]:
        if address == Register.POSITION:
            if self.path:
                self.position = self.path.pop(0)
            return tuple(split_int32(self.position))
        if address == Register.STATUS:
            return (0, 0)  # idle
        if address == Register.ALARM:
            return (0,)
        return tuple(self.registers.get(address + i, 0) for i in range(count))

    def write(self, address: int, values: list[int]) -> None:
        for i, value in enumerate(values):
            self.registers[address + i] = value
        if address == Register.RUN_STOP and values[0] & 1:
            closing = values[0] >> 15
            offset = (values[0] >> 1) & 0x3FFF
            # Open stop: OPEN_STROKE above the closed stall point; with 0 at the open
            # offset, the closed stall point sits OPEN_STROKE - OPEN_OFFSET below 0.
            if closing:
                self._travel(self.position - (OPEN_STROKE - OPEN_OFFSET), final=0)
            else:
                self._travel(self.position + OPEN_STROKE, final=0)
            assert offset in (0, OPEN_OFFSET)
        elif address == Register.ABS_MOVE:
            self._travel(to_int32(*values))
        elif address == Register.REL_MOVE:
            self._travel(self.position + to_int32(*values))


class SimBus:
    def __init__(self, **drives: SimDrive) -> None:
        self.drives = {int(unit): drive for unit, drive in drives.items()}
        self.writes: list[tuple[int, int, list[int]]] = []

    def __getitem__(self, unit: int) -> SimDrive:
        return self.drives[unit]

    async def read_holding_register_block(self, unit_id, address, count=1, **_kwargs):
        return self.drives[unit_id].read(address, count)

    async def write_single_register(self, unit_id, address, value, **_kwargs):
        self.writes.append((unit_id, address, [value]))
        self.drives[unit_id].write(address, [value])

    async def write_register_block(self, unit_id, address, values, **_kwargs):
        self.writes.append((unit_id, address, list(values)))
        self.drives[unit_id].write(address, list(values))

    def relative_moves(self, unit: int) -> list[int]:
        return [to_int32(*v) for u, a, v in self.writes if u == unit and a == Register.REL_MOVE]


@pytest.fixture(autouse=True)
def fast_polls(monkeypatch):
    monkeypatch.setattr(ic42_drive, "POLL", replace(ic42_drive.POLL, interval_s=0.0))
    monkeypatch.setattr(ic42_drive, "DRIVE", replace(ic42_drive.DRIVE, mode_settle_s=0.0))
    monkeypatch.setattr(revolute_module, "START_TIMEOUT_S", 0.05)


async def test_home_measures_the_stroke_and_a_percent_move_goes_the_open_way():
    # The open direction is measured, not assumed: a wrong sign drives the jaws into the
    # closed stop (or a tube) when asked to open.
    bus = SimBus(**{"6": SimDrive()})
    gripper = TubeGripper(bus, TubeGripperConfig(open_offset_pulses=OPEN_OFFSET))

    await gripper.home()
    assert (gripper.open_range, gripper.open_sign, gripper.zero_ref) == (OPEN_STROKE, 1, "closed")
    assert bus[6].registers[Register.SOFT_POS_LIMIT] == split_int32(2_147_483_647)[0]

    move = await gripper.move_to_percent(40)
    assert bus.relative_moves(6) == [3300]
    assert move.final == 3300 and move.settled


async def test_home_fails_when_the_jaws_do_not_move_and_percent_moves_stay_refused():
    # A stuck gripper used to home "successfully", recording its frozen position as the
    # stroke; percent moves then drove to targets computed from nothing.
    bus = SimBus(**{"6": SimDrive(frozen=True)})
    gripper = TubeGripper(bus, TubeGripperConfig(open_offset_pulses=OPEN_OFFSET))

    with pytest.raises(MotorError, match="did not move"):
        await gripper.home()
    assert not gripper.is_homed
    with pytest.raises(MovementError, match="not homed"):
        await gripper.move_to_percent(0)
    assert bus.relative_moves(6) == []


@pytest.mark.parametrize("frozen", [False, True])
async def test_revolute_succeeds_only_once_it_arrives(frozen):
    # A driver that acks the move and never runs reads as settled at its old position; that
    # used to report success, and the next step ran with the tube at the wrong angle.
    bus = SimBus(**{"5": SimDrive(frozen=frozen)})
    revolute = Revolute(bus, RevoluteConfig())

    if frozen:
        with pytest.raises(MotorError, match="never started"):
            await revolute.rotate_to(90)
    else:
        assert await revolute.rotate_to(90) == 90.0
    assert Register.RUN_STOP not in [a for _u, a, _v in bus.writes]
