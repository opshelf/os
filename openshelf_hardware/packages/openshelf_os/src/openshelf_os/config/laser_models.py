"""Config model for a Modbus laser distance sensor. Kept apart from config.models, which imports
the cherry picker's models, so those can use it too without an import cycle."""

from pydantic import BaseModel, Field, model_validator


class LaserConfig(BaseModel):
    """Where a laser distance sensor sits on its bus and how to read its distance."""

    enabled: bool = False
    device_id: int = Field(1, ge=0, le=255)
    read_function_code: int = Field(3, ge=3, le=4)
    register_address: int = Field(0, ge=0, le=65535)
    register_count: int = Field(2, ge=1, le=125)
    distance_register_index: int = Field(1, ge=0, le=124)
    # The W9308 reports absolute distance in 0.01mm counts in the low word (14000 at its 140mm
    # limit fits 16 bits; 0 means no return).
    distance_scale_mm: float = Field(0.01, gt=0)

    @model_validator(mode="after")
    def _validate_register_index(self) -> "LaserConfig":
        """Refuse a function code other than 3 or 4, and a distance register outside the block
        that is read."""
        if self.read_function_code not in (3, 4):
            raise ValueError("read_function_code must be 3 or 4")

        if self.distance_register_index >= self.register_count:
            raise ValueError(
                "distance_register_index must be smaller than register_count"
            )

        return self
