"""Config model for a Modbus RTU serial bus. Kept apart from config.models, which imports the
cherry picker's models, so those can use it too without an import cycle."""

from typing import Literal

from pydantic import BaseModel, Field


class ModbusBusConfig(BaseModel):
    """One RS-485 serial port and its line settings (8 data bits, 1 stop bit)."""

    port: str = Field(..., min_length=1)
    baudrate: int = Field(..., gt=0)
    parity: Literal["N", "E", "O"] = "N"
    timeout: float = Field(2.0, gt=0)
    retry_delay_s: float = Field(0.1, ge=0)
