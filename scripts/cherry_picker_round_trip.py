#!/usr/bin/env python3
"""Cherry picker round trip, through the robot API only.

  1. Register two 24-well racks by barcode: rack A full of tubes, rack B empty.
  2. Store each one: the script waits for a person to put the rack's tray in the IO box, then
     an ordinary store of the rack's barcode takes it to a free Labware cell.
  3. Park the robot's tool below the cherry picker shelf, then dock both racks: each tray moves
     from its Labware cell to the cell under a free cherry picker slot.
  4. Park the tool again (a dock leaves it at the shelf, where it locks the cherry picker),
     then move one tube per --wells entry from rack A to the same well of rack B.
  5. Undock both racks back to their Labware cells.
  6. With --retrieve, retrieve each rack to the IO box, waiting for a person to take it out
     before the next one. Without it, both racks stay stored in their Labware cells.

Every step that needs a person waits at a prompt; --yes skips only the confirmation before
motion.

It stops at the first refusal or failure and prints the server's sentence and code; it never
homes or retries motion on its own. Needs two free Labware cells (Storage > Layout, Bin Type
Labware), an assigned and calibrated cherry picker shelf with two empty slots, and an empty IO
box. Stdlib only; Python 3.12 or later.

  python scripts/cherry_picker_round_trip.py --api http://127.0.0.1:8000 \\
      --email developer@opshelf.com --pin 1111 --retrieve
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import asdict, dataclass
from enum import StrEnum
from typing import Any

# =============================================================================================
# Settings
# =============================================================================================

REQUEST_TIMEOUT_S = 30  # one HTTP request
POLL_INTERVAL_S = 2.0  # between two reads while waiting on the robot
MOTION_TIMEOUT_S = 600  # the longest any one wait may take

LABWARE_HINT = "24well"  # picks the labware definition when --labware is left out
DEFAULT_WELLS = ("A1", "A2")  # wells moved from rack A to rack B


# =============================================================================================
# API vocabulary: every path and value the script sends or compares, in one place
# =============================================================================================


class Route(StrEnum):
    """API paths. `{name}` parts are filled in, URL-quoted, by Route.path()."""

    LOGIN = "/api/auth/login/json"
    # cherry picker
    SHELF_ASSIGNMENT = "/api/cherry-picker/shelf-assignment"
    SLOTS = "/api/cherry-picker/slots"
    RACKS = "/api/cherry-picker/racks"
    RACK_DOCK = "/api/cherry-picker/racks/{barcode}/dock"
    RACK_UNDOCK = "/api/cherry-picker/racks/{barcode}/undock"
    CHERRY_PICK = "/api/cherry-picker/cherry-pick"
    # storage: the Labware cells come with the bins list
    BINS = "/api/storage/bins"
    # robot commands
    ROBOT_COMMANDS = "/api/robot/commands"
    ROBOT_COMMAND = "/api/robot/commands/{command_id}"

    def path(self, **params: object) -> str:
        """This route with its `{name}` parts filled in from `params`."""
        return self.value.format(
            **{
                key: urllib.parse.quote(str(value), safe="")
                for key, value in params.items()
            }
        )


class Method(StrEnum):
    """HTTP methods the script uses."""

    GET = "GET"
    POST = "POST"


class DockStatus(StrEnum):
    """Where a rack's tray is while away from its Labware cell for the cherry picker (a rack's
    dock_status; null when its tray is in its Labware cell)."""

    DOCKING = "docking"  # on its way to the cherry picker's shelf
    DOCKED = "docked"  # under a cherry picker slot
    UNDOCKING = "undocking"  # on its way back to its Labware cell
    # a dock or undock stopped; where the tray is is unknown
    TRANSFER_FAILED = "transfer_failed"


class RobotCommandName(StrEnum):
    """Robot commands the script queues."""

    IDLE = "idle"  # the tool to its idle position, below the cherry picker shelf
    STORE_ITEM = "store_item"  # from the IO box to a cell; a rack's barcode goes to a Labware cell
    RETRIEVE_ITEM = "retrieve_item"  # from its cell to the IO box


class CommandStatus(StrEnum):
    """A queued robot command's lifecycle."""

    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


# =============================================================================================
# Request bodies
# =============================================================================================


@dataclass(frozen=True)
class RequestBody:
    """A JSON request body; fields left None are not sent."""

    def body(self) -> dict[str, Any]:
        """The fields to send, without the ones left None."""
        return {key: value for key, value in asdict(self).items() if value is not None}


@dataclass(frozen=True)
class LoginRequest(RequestBody):
    """Log in with an email and PIN."""

    email: str
    pin: str


@dataclass(frozen=True)
class RackRegistration(RequestBody):
    """Register a rack. A grid left None means every well holds a tube."""

    barcode: str
    labware: str
    occupancy_grid: list[list[int]] | None = None


@dataclass(frozen=True)
class DockRequest(RequestBody):
    """The cherry picker slot to dock a rack's tray under."""

    slot_id: int


@dataclass(frozen=True)
class CherryPickRequest(RequestBody):
    """Move one tube from a well of one slot to a well of another."""

    from_slot_id: int
    from_well: str
    to_slot_id: int
    to_well: str


@dataclass(frozen=True)
class RobotCommandRequest(RequestBody):
    """Queue one robot command. A store names the item it takes from the IO box; a retrieve
    names the item's barcode and the cell it is in."""

    command: RobotCommandName
    item: dict[str, Any] | None = None
    barcode: str | None = None
    location: dict[str, Any] | None = None


# =============================================================================================
# Response records: the fields the script reads, typed
# =============================================================================================


@dataclass(frozen=True)
class Cell:
    """A storage cell."""

    side: str
    shelf_idx: int
    cell_idx: int

    @classmethod
    def from_json(cls, row: dict[str, Any]) -> Cell:
        """A cell from a response's side, shelf_idx and cell_idx."""
        return cls(side=row["side"], shelf_idx=row["shelf_idx"], cell_idx=row["cell_idx"])

    def location(self) -> dict[str, Any]:
        """This cell as a command's `location`."""
        return {"side": self.side, "shelf_idx": self.shelf_idx, "cell_idx": self.cell_idx}

    def __str__(self) -> str:
        """The cell as an operator reads it."""
        return f"{self.side} shelf {self.shelf_idx} cell {self.cell_idx}"


@dataclass(frozen=True)
class Rack:
    """A registered rack, the Labware cell its tray is stored in, and whether it is docked."""

    barcode: str
    labware: str
    occupancy_grid: list[list[int]]
    home: Cell | None  # None while not stored
    dock_status: DockStatus | None  # None while in its Labware cell
    docked_slot_id: int | None

    @classmethod
    def from_json(cls, row: dict[str, Any]) -> Rack:
        """A rack from the racks response."""
        status = row.get("dock_status")
        home = row.get("home")
        return cls(
            barcode=row["barcode"],
            labware=row["labware"],
            occupancy_grid=row["occupancy_grid"],
            home=Cell.from_json(home) if home is not None else None,
            dock_status=DockStatus(status) if status is not None else None,
            docked_slot_id=row.get("docked_slot_id"),
        )

    @property
    def tube_count(self) -> int:
        """Wells holding a tube."""
        return sum(map(sum, self.occupancy_grid))


@dataclass(frozen=True)
class ShelfAssignment:
    """The cherry picker's shelf and the slots a rack can dock under."""

    enabled: bool
    shelf_idx: int | None
    dock_slot_ids: frozenset[int]  # slots with a cell under them

    @classmethod
    def from_json(cls, row: dict[str, Any]) -> ShelfAssignment:
        """The assignment from the shelf-assignment response."""
        return cls(
            enabled=bool(row.get("enabled")),
            shelf_idx=row.get("shelf_idx"),
            dock_slot_ids=frozenset(
                int(slot) for slot in (row.get("slot_cells") or {})
            ),
        )


@dataclass(frozen=True)
class Slots:
    """The cherry picker's slots and the labware definitions it knows."""

    labware_names: list[str]
    empty_slot_ids: list[int]  # slots with no labware in them, in order

    @classmethod
    def from_json(cls, row: dict[str, Any]) -> Slots:
        """The slots from the slots response."""
        empty = sorted(slot["id"] for slot in row["slots"] if slot["labware"] is None)
        return cls(labware_names=list(row["labware"]), empty_slot_ids=empty)


@dataclass(frozen=True)
class RackPlan:
    """One rack's part in the run: the slot it docks under."""

    rack: str
    slot_id: int


# =============================================================================================
# HTTP
# =============================================================================================


class ApiError(RuntimeError):
    """A refused or failed step: the server's operator sentence and code, or why it stopped."""


def _error_detail(raw: bytes) -> str:
    """The operator sentence and code of an error body, or the start of the raw body."""
    try:
        detail = json.loads(raw)["detail"]
        return f"{detail.get('message')} ({detail.get('code')})"
    except (ValueError, KeyError, TypeError, AttributeError):
        return raw.decode(errors="replace")[:300]


class RobotApi:
    """One method per API call the script makes; every path and body comes from the types above."""

    def __init__(self, base_url: str):
        """Talk to the API at `base_url` (without /api)."""
        self.base_url = base_url.rstrip("/")
        self.headers = {"Content-Type": "application/json"}

    # ---- transport ------------------------------------------------------------------------

    def _send(self, method: Method, path: str, body: RequestBody | None = None) -> Any:
        """Send one request and return the decoded JSON; raise ApiError on an error status."""
        data = json.dumps(body.body()).encode() if body is not None else None
        if data is None and method is Method.POST:
            data = b"{}"
        request = urllib.request.Request(
            self.base_url + path, data=data, method=method, headers=self.headers
        )
        try:
            with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_S) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            raise ApiError(
                f"{method} {path} -> {exc.code}: {_error_detail(exc.read())}"
            ) from None
        return json.loads(raw) if raw else None

    # ---- auth -----------------------------------------------------------------------------

    def login(self, request: LoginRequest) -> None:
        """Log in and send the access token on every later request."""
        token = self._send(Method.POST, Route.LOGIN, request)["access_token"]
        self.headers["Authorization"] = f"Bearer {token}"

    # ---- cherry picker --------------------------------------------------------------------

    def shelf_assignment(self) -> ShelfAssignment:
        """The cherry picker's shelf and dockable slots."""
        return ShelfAssignment.from_json(self._send(Method.GET, Route.SHELF_ASSIGNMENT))

    def slots(self) -> Slots:
        """The cherry picker's slots and labware definitions."""
        return Slots.from_json(self._send(Method.GET, Route.SLOTS))

    def racks(self) -> list[Rack]:
        """Every registered rack."""
        return [
            Rack.from_json(row) for row in self._send(Method.GET, Route.RACKS)["racks"]
        ]

    def rack(self, barcode: str) -> Rack:
        """The registered rack with `barcode`."""
        for rack in self.racks():
            if rack.barcode == barcode:
                return rack
        raise ApiError(f"Rack {barcode} is not registered")

    def register_rack(self, request: RackRegistration) -> None:
        """Register a rack, not stored yet."""
        self._send(Method.POST, Route.RACKS, request)

    def dock(self, rack: str, request: DockRequest) -> None:
        """Queue the move of `rack`'s tray from its Labware cell to the cell under the slot."""
        self._send(Method.POST, Route.RACK_DOCK.path(barcode=rack), request)

    def undock(self, rack: str) -> None:
        """Queue the move of `rack`'s docked tray back to its Labware cell."""
        self._send(Method.POST, Route.RACK_UNDOCK.path(barcode=rack))

    def cherry_pick(self, request: CherryPickRequest) -> None:
        """Move one tube; returns once it is placed."""
        self._send(Method.POST, Route.CHERRY_PICK, request)

    # ---- storage ---------------------------------------------------------------------------

    def labware_cells(self) -> list[Cell]:
        """Every Labware cell, in order."""
        return [Cell.from_json(row) for row in self._send(Method.GET, Route.BINS)["labware_cells"]]

    # ---- robot commands -------------------------------------------------------------------

    def queue_command(self, request: RobotCommandRequest) -> str:
        """Queue a robot command and return its id."""
        return self._send(Method.POST, Route.ROBOT_COMMANDS, request)["command_id"]

    def command(self, command_id: str) -> tuple[CommandStatus, str | None]:
        """A queued command's status, and its error once it failed."""
        state = self._send(Method.GET, Route.ROBOT_COMMAND.path(command_id=command_id))
        return CommandStatus(state["status"]), (state.get("result") or {}).get("error")


# =============================================================================================
# Waiting on the robot
# =============================================================================================


def wait_for[T](
    what: str, check: Callable[[], T | None], timeout_s: float = MOTION_TIMEOUT_S
) -> T:
    """Poll `check` until it returns something other than None, and return that. `check`
    raises ApiError to stop early."""
    deadline = time.monotonic() + timeout_s
    print(f"  waiting: {what}", flush=True)
    while time.monotonic() < deadline:
        result = check()
        if result is not None:
            return result
        time.sleep(POLL_INTERVAL_S)
    raise ApiError(f"Timed out after {timeout_s:.0f} s waiting: {what}")


def wait_dock_status(api: RobotApi, rack: str, wanted: DockStatus | None) -> Rack:
    """Wait until `rack`'s dock status reads `wanted` (None: back in its Labware cell); stop
    if its move failed."""

    def check() -> Rack | None:
        """The rack once it is `wanted`."""
        row = api.rack(rack)
        if row.dock_status is DockStatus.TRANSFER_FAILED:
            raise ApiError(
                f"The tray of {rack} was lost on a move. Check it before going on."
            )
        return row if row.dock_status is wanted else None

    return wait_for(f"rack {rack} {wanted or 'in its Labware cell'}", check)


def wait_command(api: RobotApi, command_id: str, what: str) -> None:
    """Wait until the queued robot command succeeds; stop if it failed."""

    def check() -> bool | None:
        """True once the command succeeded."""
        status, error = api.command(command_id)
        if status is CommandStatus.FAILED:
            raise ApiError(f"{what} failed: {error}")
        return True if status is CommandStatus.SUCCEEDED else None

    wait_for(what, check)


# =============================================================================================
# Steps
# =============================================================================================


def park_tool(api: RobotApi) -> None:
    """Send the robot's tool to its idle position, below the cherry picker shelf, and wait:
    the cherry picker does not move while the tool is at or above its shelf."""
    command_id = api.queue_command(RobotCommandRequest(command=RobotCommandName.IDLE))
    wait_command(api, command_id, "tool to its idle position")


def wait_for_person(instruction: str) -> None:
    """Show a manual step and wait until the person at the robot presses Enter. --yes never
    skips this: the robot cannot tell whether the step was done."""
    input(f"  >> {instruction}, then press Enter... ")


def store_rack(api: RobotApi, plan: RackPlan) -> None:
    """Have a person put the rack's tray in the IO box, then store it like any item: the server
    sends a rack's barcode to the first free Labware cell."""
    wait_for_person(f"Put rack {plan.rack} in the IO box")
    print(f"Storing rack {plan.rack}")
    command_id = api.queue_command(
        RobotCommandRequest(command=RobotCommandName.STORE_ITEM, item={"barcode": plan.rack})
    )
    wait_command(api, command_id, f"rack {plan.rack} stored")
    home = api.rack(plan.rack).home
    if home is None:
        raise ApiError(f"Rack {plan.rack} was stored, but is not recorded in a Labware cell")
    print(f"  in {home}")


def dock_rack(api: RobotApi, plan: RackPlan) -> None:
    """Move the rack's tray from its Labware cell to the cell under its cherry picker slot."""
    print(f"Docking {plan.rack} under slot {plan.slot_id}")
    api.dock(plan.rack, DockRequest(slot_id=plan.slot_id))
    wait_dock_status(api, plan.rack, DockStatus.DOCKED)


def move_tubes(
    api: RobotApi, source: RackPlan, destination: RackPlan, wells: list[str]
) -> None:
    """Move the tube in each of `wells` of the source slot to the same well of the destination."""
    for well in wells:
        print(
            f"Moving the tube in {well} of slot {source.slot_id} to {well} of slot {destination.slot_id}"
        )
        api.cherry_pick(
            CherryPickRequest(
                from_slot_id=source.slot_id,
                from_well=well,
                to_slot_id=destination.slot_id,
                to_well=well,
            )
        )


def undock_rack(api: RobotApi, plan: RackPlan) -> None:
    """Move the rack's docked tray back to its Labware cell."""
    print(f"Undocking {plan.rack}")
    api.undock(plan.rack)
    wait_dock_status(api, plan.rack, None)


def retrieve_rack(api: RobotApi, plan: RackPlan) -> None:
    """Retrieve the rack's tray from its Labware cell to the IO box, then have a person take it
    out: the IO box holds one tray, and the server refuses a retrieve while it is not clear."""
    home = api.rack(plan.rack).home
    if home is None:
        raise ApiError(f"Rack {plan.rack} is not stored in a Labware cell, so it cannot be retrieved")
    print(f"Retrieving rack {plan.rack} from {home}")
    command_id = api.queue_command(
        RobotCommandRequest(
            command=RobotCommandName.RETRIEVE_ITEM, barcode=plan.rack, location=home.location()
        )
    )
    wait_command(api, command_id, f"rack {plan.rack} in the IO box")
    wait_for_person(f"Take rack {plan.rack} out of the IO box")


def report_racks(api: RobotApi, plans: tuple[RackPlan, ...]) -> None:
    """Each rack's tubes and where its tray is now."""
    for plan in plans:
        rack = api.rack(plan.rack)
        where = f"stored in {rack.home}" if rack.home is not None else "not stored"
        print(f"{rack.barcode}: {where}; {rack.tube_count} tubes, grid {rack.occupancy_grid}")


# =============================================================================================
# Planning: which Labware cells, slots and labware the run uses
# =============================================================================================


def free_labware_cells(api: RobotApi) -> list[Cell]:
    """Labware cells no rack is stored in, in order. Only racks go in Labware cells."""
    taken = {rack.home for rack in api.racks() if rack.home is not None}
    return [cell for cell in api.labware_cells() if cell not in taken]


def free_slots(api: RobotApi) -> list[int]:
    """Cherry picker slots with a cell under them and no labware in them, in order."""
    assignment = api.shelf_assignment()
    if not assignment.enabled:
        raise ApiError("The cherry picker is not enabled on this robot")
    if assignment.shelf_idx is None:
        raise ApiError("No shelf is assigned to the cherry picker")
    return [
        slot for slot in api.slots().empty_slot_ids if slot in assignment.dock_slot_ids
    ]


def labware_name(api: RobotApi, wanted: str | None) -> str:
    """`wanted`, or the cherry picker's only 24-well labware definition."""
    names = api.slots().labware_names
    if wanted is not None:
        if wanted not in names:
            raise ApiError(f"Labware {wanted} is not one of {names}")
        return wanted
    matches = [name for name in names if LABWARE_HINT in name]
    if len(matches) != 1:
        raise ApiError(
            f"Name the 24-well labware with --labware; the cherry picker has {names}"
        )
    return matches[0]


def plan_run(api: RobotApi, rack_a: str, rack_b: str) -> tuple[RackPlan, RackPlan]:
    """Rack A and rack B, each with a free slot, once two Labware cells are free for them."""
    cells = free_labware_cells(api)
    slots = free_slots(api)
    if len(cells) < 2:
        raise ApiError(
            f"Needs two free Labware cells; found {len(cells)}. Set Bin Type Labware in Storage > Layout."
        )
    if len(slots) < 2:
        raise ApiError(f"Needs two empty cherry picker slots; found {slots}")
    return RackPlan(rack=rack_a, slot_id=slots[0]), RackPlan(rack=rack_b, slot_id=slots[1])


# =============================================================================================
# Main
# =============================================================================================


def parse_args() -> argparse.Namespace:
    """The command line."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--api", default=os.environ.get("OPSHELF_API", "http://127.0.0.1:8000")
    )
    parser.add_argument("--email", default=os.environ.get("OPSHELF_EMAIL"))
    parser.add_argument("--pin", default=os.environ.get("OPSHELF_PIN"))
    stamp = time.strftime("%Y%m%d%H%M%S")
    parser.add_argument(
        "--rack-a", default=f"CPRT-{stamp}-A", help="Barcode of the full rack (source)."
    )
    parser.add_argument(
        "--rack-b",
        default=f"CPRT-{stamp}-B",
        help="Barcode of the empty rack (destination).",
    )
    parser.add_argument(
        "--labware",
        default=None,
        help=f"Labware definition name; default: the {LABWARE_HINT} one.",
    )
    parser.add_argument(
        "--wells",
        nargs="+",
        default=list(DEFAULT_WELLS),
        help="Wells moved from rack A to rack B.",
    )
    parser.add_argument(
        "--retrieve",
        action="store_true",
        help="After the undock, retrieve each rack to the IO box for a person to take out.",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Skip the confirmation before motion. The prompts for a person at the robot still show.",
    )
    return parser.parse_args()


def main() -> int:
    """Run the round trip; 0 when it completed, 1 when it stopped."""
    args = parse_args()
    api = RobotApi(args.api)
    try:
        # ---- plan and confirm (reads only) ------------------------------------------------
        if args.email and args.pin:
            api.login(LoginRequest(email=args.email, pin=args.pin))
        labware = labware_name(api, args.labware)
        source, destination = plan_run(api, args.rack_a, args.rack_b)
        print(
            f"Labware {labware}; wells {', '.join(args.wells)} move from {source.rack} to {destination.rack}"
        )
        for plan in (source, destination):
            print(f"  rack {plan.rack}: slot {plan.slot_id}")
        if args.retrieve:
            print("  both racks come back out through the IO box at the end")
        if (
            not args.yes
            and input("This moves the robot and the cherry picker. Type yes to go on: ")
            != "yes"
        ):
            print("Nothing done.")
            return 1

        # ---- 1. register the racks: A full, B empty ---------------------------------------
        api.register_rack(RackRegistration(barcode=source.rack, labware=labware))
        empty_grid = [[0] * len(row) for row in api.rack(source.rack).occupancy_grid]
        api.register_rack(
            RackRegistration(
                barcode=destination.rack, labware=labware, occupancy_grid=empty_grid
            )
        )
        print(f"Registered {source.rack} (full) and {destination.rack} (empty)")

        # ---- 2. store each rack in a free Labware cell ------------------------------------
        for plan in (source, destination):
            store_rack(api, plan)

        # ---- 3. dock both racks under the cherry picker -----------------------------------
        # a dock first moves the cherry picker's gantry home, which the tool's height can block
        park_tool(api)
        for plan in (source, destination):
            dock_rack(api, plan)

        # ---- 4. move the tubes ------------------------------------------------------------
        # the last dock left the tool at the cherry picker's shelf
        park_tool(api)
        move_tubes(api, source, destination, args.wells)

        # ---- 5. undock both racks back to their Labware cells -----------------------------
        for plan in (source, destination):
            undock_rack(api, plan)

        # ---- 6. optionally, retrieve both racks to the IO box, one at a time ---------------
        if args.retrieve:
            for plan in (source, destination):
                retrieve_rack(api, plan)

        report_racks(api, (source, destination))
        if not args.retrieve:
            print(
                "Both racks are still stored. Retrieve them from the dev UI, or run with --retrieve."
            )
        print("Done.")
        return 0
    except ApiError as exc:
        print(f"Stopped: {exc}", file=sys.stderr)
        return 1
    except EOFError:
        print(
            "\nStopped: no terminal to answer a prompt. Run it where a person can press Enter.",
            file=sys.stderr,
        )
        return 1
    except KeyboardInterrupt:
        print(
            "\nStopped by Ctrl-C. Anything already queued on the robot still runs.",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
