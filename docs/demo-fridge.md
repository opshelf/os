# Demo fridge configuration

The fridge integration is optional and off by default: it runs in any operating
mode when `demo.fridge.enabled` is true in that mode's active configuration.

Configure the fridge under the top-level `demo` object. The values below are
illustrative; measure the installed door travel and center before enabling it.

The fridge takes the whole back side: every back cell is behind its door. Back
cells are picked, placed and calibrated with one stage extension,
`STAGE_EXTENSION_SHELF_BACK`, which must reach the fridge shelves and stay within
the stage motor limit. Schema 14 dropped the per-cell `cells` list; the migration
of an enabled fridge keeps the shortest stage extension its cells had as
`STAGE_EXTENSION_SHELF_BACK`.

With `enabled` false (the default) the machine has no fridge: the API does not
configure, home or report the fridge door, never owes it a home, refuses the
fridge calibration endpoints, and the developer UI shows no fridge motors section
or calibration tab, even when a `motor` block is present. To commission a fridge,
set `enabled` true with the motor and provisional `door_positions_mm` inside the
motor limits, then home the door and refine the positions in the fridge
calibration tab. Every fridge home operation moves from the detected endpoint to
the configured center.

Door positions on file with `enabled` false mean an installed fridge that is
switched off. Its door stays closed, so everything that would reach into the back
side is refused with `fridge_off`.

```json
{
  "demo": {
    "fridge": {
      "enabled": false,
      "motor": {
        "motor_name": "fridge_door",
        "motor_id": 20,
        "Ip": 36,
        "rpm": 200,
        "dr": 1,
        "mpr": 80,
        "accel": 3000,
        "ret_rpm": 64,
        "lim": 814
      }
    }
  }
}
```

The 814 mm limit above is the mechanically verified fridge door travel on
lb2-3. Its initial positions are left 2.5 mm, center 407 mm, and right 811.5 mm.
Use the mechanically verified limit for other installations.

```json
{
  "demo": {
    "cell_map_path": "data/demo.json",
    "fridge": {
      "enabled": true,
      "motor": {
        "motor_name": "fridge_door",
        "motor_id": 20,
        "Ip": 36,
        "rpm": 200,
        "dr": 1,
        "mpr": 80,
        "accel": 3000,
        "ret_rpm": 64,
        "lim": 814
      },
      "door_positions_mm": {
        "open_left": 2.5,
        "closed": 407,
        "open_right": 811.5
      }
    }
  }
}
```

Copy the installed demo X-axis electrical and motion profile rather than relying
on the illustrative motor values. The three door positions must be distinct and
within the fridge motor limits, with `closed` between the two open positions.
Increase the stage `lim` only to the mechanically verified reach.

The door direction is derived from the cell and the installed X-axis travel:
a cell left of the X-axis midpoint opens the door to the right and a cell right
of the midpoint opens it to the left. The runtime opens the door once the gantry
is positioned at the cell and before the tool rotates or extends; rotation may
itself extend the stage to its rotation-safe extension. The door then closes
after the tool retracts.

For the same off-center rotation compensation used on lb2-1, enable the existing
stage setting in the demo configuration:

```json
{
  "motor_name": "stage",
  "rotation_safe_stage_extension_enabled": true,
  "rotation_safe_stage_extension_mm": 8.5
}
```

Use the existing motors page to probe motor ID 20. Installation engineers can
set, test, save, and reset the three named positions at `/calibration/fridge`.
The `fridge_door` home action homes against the configured end and then always
moves to center. Before a fridge door move or home, a tool that faces the back
and is not fully retracted is retracted first; the action is rejected when the
tool's rotation or retraction cannot be confirmed. A tool facing the front does
not block the door.
Every absolute fridge-door move, including center, uses the configured `rpm`.
Only the end-stop homing phase (and its internal approach) uses `Motor.home`'s
existing `home_rpm` or `ret_rpm` behavior.

In the demo UI, Ctrl+Left opens the door to the left position, Ctrl+Right opens
it to the right position, and either Ctrl+Up or Ctrl+Down closes it at center.
These shortcuts are active only in demo or development operating mode while the
UI is unlocked, and are ignored while the user is typing in an input.

Each fridge barcode remains mapped to its configured grid location through
`data/demo.json`; the fridge configuration is location-based so retrieval by
location follows the same motion path.

## Automatic calibration

Before a run on the back side:

- Take every item out of the fridge and leave the trays in. The scan finds cells
  by the holes in the trays.
- Home the fridge door and calibrate its positions. Both open positions must clear
  their half of the fridge to within 25 mm of the center; otherwise the run is
  refused with `fridge_not_calibrated`.
- Set `STAGE_EXTENSION_SHELF_BACK` for the fridge shelves and set one empty
  back cell by hand, with keep manual ticked, if the back side has not been calibrated
  in the fridge. The run uses 0:0 when it is hand-set and empty, else the next one.

The scan pose for the fridge is derived, not configured: it is the front scan pose
moved deeper by `STAGE_EXTENSION_SHELF_BACK - STAGE_EXTENSION_SHELF_FRONT`. The
stage takes that up to 30 mm, short of the 38 mm where the toolhead body touches the
door, and z takes the rest.

The run opens the door to the right, finds the door's edge with the laser from the
front scan pose, scans the uncovered half, then does the same to the left. The two
halves make one scan result. A door whose edge is missing or more than 40 mm short
stops the run with `fridge_door_not_open` before the tool goes any deeper. Shelf and
cell rescans do the same. The grip edge sweep, gripper open position, grip probe and
cell test open the door on the side of the cell but, like a pick, rely on the door
motor and do not check the edge.

The first full run learns the depth constant again when the stored one was learned
at another scan pose. A single shelf cannot be rescanned until it has.

An open door ends near the center, and the toolhead body needs 120 mm beside its
edge, so tool X within about 100 mm of the center cannot be reached from either
side. Calibration disables cells there and lists them as unreachable. Put a
divider, not a cell, at the center. A disabled cell stays disabled when a later
scan finds it in reach; enable it again by hand.

The door closes when the back side is done. After an error it closes only when the
tool is confirmed retracted; otherwise it stays open and the machine asks for a
home. An abort retracts the tool and then homes the door.
