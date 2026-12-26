"""Small helpers the cherry picker's calibration steps share."""


def require_high_to_low(start_mm: float, end_mm: float) -> None:
    """Raise ValueError unless a calibration sweep runs from `start_mm` down to a lower
    `end_mm`: the detection reads its edges in that direction."""
    if not start_mm > end_mm:
        raise ValueError(f"A shelf calibration sweep runs from high to low, not {start_mm} to {end_mm}")


def forget_line(lines: dict, line: int) -> None:
    """Drop sweep line `line`'s earlier result from `lines` before it is swept again; line 0
    starts a new set and drops them all."""
    if line == 0:
        lines.clear()
    else:
        lines.pop(line, None)
