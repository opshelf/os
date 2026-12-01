"""Data validation utilities for storage operations."""
import math
from typing import Dict, Any, Optional

from openshelf_os.config.settings import BARCODE_MAX_LENGTH


class ValidationError(Exception):
    """A client input problem. The code names the sentence and the params carry the
    values, so a client renders its own copy instead of matching English text."""

    def __init__(self, code: str = "validation_failed", params: Optional[Dict[str, Any]] = None):
        super().__init__(code)
        self.code = code
        self.params: Dict[str, Any] = dict(params or {})


class CellOccupiedError(ValidationError):
    """Raised when a storage cell is already occupied by another item."""
    pass


def _is_positive_number(value: Any) -> bool:
    # NaN compares false with everything, so `value <= 0` let it through, and JSON
    # parsers accept NaN and Infinity. A bool is an int in Python.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(value) and value > 0


class ItemValidator:
    """Validator for item data."""

    @staticmethod
    def validate_dimensions(dimensions: Dict[str, float]) -> None:
        """Validate item dimensions."""
        required_keys = ["width", "height", "length"]
        for key in required_keys:
            if key not in dimensions:
                raise ValidationError("item_dimension_required", {"field": key})
            if _is_positive_number(dimensions[key]) is False:
                raise ValidationError("dimension_field_invalid", {"field": key})

    @staticmethod
    def validate_weight(weight: Optional[float]) -> None:
        """Validate item weight."""
        if weight is not None and _is_positive_number(weight) is False:
            raise ValidationError("weight_invalid")

    @staticmethod
    def validate_name(name: str) -> None:
        """Validate item name."""
        if len(name.strip()) == 0:
            raise ValidationError("name_required")


class LocationValidator:
    """Validator for location data."""

    @staticmethod
    def validate_shelf_idx(shelf_idx: int) -> None:
        """Validate shelf index."""
        if shelf_idx < 0:
            raise ValidationError("negative_value_invalid", {"field": "shelf index"})

    @staticmethod
    def validate_cell_idx(cell_idx: int) -> None:
        """Validate cell index."""
        if cell_idx < 0:
            raise ValidationError("negative_value_invalid", {"field": "cell index"})

    @staticmethod
    def validate_location(shelf_idx: int, cell_idx: int) -> None:
        """Validate complete location."""
        LocationValidator.validate_shelf_idx(shelf_idx)
        LocationValidator.validate_cell_idx(cell_idx)



class StorageValidator:
    """Main storage validator combining all validation logic."""

    @staticmethod
    def validate_item_creation(barcode: str, name: str, dimensions: Dict[str, float],
                             weight: Optional[float] = None, metadata: Optional[Dict[str, Any]] = None) -> None:
        """Validate complete item creation data."""
        ItemValidator.validate_name(name)
        ItemValidator.validate_dimensions(dimensions)
        ItemValidator.validate_weight(weight)

        if not isinstance(barcode, str):
            raise ValidationError("barcode_required")
        if len(barcode.strip()) == 0:
            raise ValidationError("barcode_required")
        if len(barcode) > BARCODE_MAX_LENGTH:
            raise ValidationError("barcode_too_long", {"max": BARCODE_MAX_LENGTH})

    @staticmethod
    def validate_item_update(name: Optional[str] = None, dimensions: Optional[Dict[str, float]] = None,
                           weight: Optional[float] = None, metadata: Optional[Dict[str, Any]] = None) -> None:
        """Validate item update data."""
        if name is not None:
            ItemValidator.validate_name(name)
        if dimensions is not None:
            ItemValidator.validate_dimensions(dimensions)
        if weight is not None:
            ItemValidator.validate_weight(weight)

    @staticmethod
    def validate_location_assignment(shelf_idx: int, cell_idx: int) -> None:
        """Validate location assignment data."""
        LocationValidator.validate_location(shelf_idx, cell_idx)