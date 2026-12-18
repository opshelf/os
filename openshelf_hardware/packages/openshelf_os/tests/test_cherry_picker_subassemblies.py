"""A point moves between nested subassembly frames through every parent's offset and transform."""

import pytest
from openshelf_os.cherry_picker.models import SubassemblyName
from openshelf_os.cherry_picker.modules import Subassembly

# Quarter turn about Z: this frame's X points along the parent's Y.
QUARTER_TURN = [[0.0, -1.0, 0.0], [1.0, 0.0, 0.0], [0.0, 0.0, 1.0]]


def deck() -> dict[SubassemblyName, Subassembly]:
    parts = [
        Subassembly(name=SubassemblyName.GANTRY),
        Subassembly(name=SubassemblyName.SHELF, x=100, y=50, z=10, parent_name=SubassemblyName.GANTRY),
        Subassembly(
            name=SubassemblyName.SLOT, x=20, y=0, z=5, parent_name=SubassemblyName.SHELF, transform=QUARTER_TURN
        ),
        Subassembly(name=SubassemblyName.LABWARE, x=1, y=2, z=3, parent_name=SubassemblyName.SLOT),
    ]
    return {part.name: part for part in parts}


def test_a_labware_point_reaches_the_gantry_through_every_layer():
    parts = deck()
    gantry = parts[SubassemblyName.GANTRY]

    point = parts[SubassemblyName.LABWARE].transform_point((10, 0, 0), gantry, parts)

    # labware -> slot (11, 2, 3); slot turned -> shelf (-2 + 20, 11, 8); shelf -> gantry
    assert point == pytest.approx((118, 61, 18))


def test_a_point_comes_back_to_where_it_started():
    parts = deck()
    labware, gantry = parts[SubassemblyName.LABWARE], parts[SubassemblyName.GANTRY]

    there = labware.transform_point((7, -3, 4), gantry, parts)

    assert gantry.transform_point(there, labware, parts) == pytest.approx((7, -3, 4))


def test_frames_without_a_common_root_are_refused():
    parts = deck()
    # the shelf no longer hangs from the gantry, so labware and gantry are separate trees
    parts[SubassemblyName.SHELF] = Subassembly(name=SubassemblyName.SHELF)

    with pytest.raises(ValueError, match="share no common"):
        parts[SubassemblyName.LABWARE].transform_point((0, 0, 0), parts[SubassemblyName.GANTRY], parts)


def test_a_missing_parent_is_refused():
    parts = deck()
    del parts[SubassemblyName.SHELF]

    with pytest.raises(ValueError, match="is not given"):
        parts[SubassemblyName.LABWARE].transform_point((0, 0, 0), parts[SubassemblyName.GANTRY], parts)


@pytest.mark.parametrize("transform", [[[1, 0], [0, 1]], [[1, 0, 0], [2, 0, 0], [0, 0, 1]]])
def test_a_transform_that_is_not_an_invertible_3x3_is_refused(transform):
    with pytest.raises(ValueError):
        Subassembly(name=SubassemblyName.SLOT, transform=transform)
