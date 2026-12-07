"""
The validated, immutable settings handed from the Qt form to the worker.
Per-field constraints catch obvious range errors (enforces cross-field rules): 
    * mapped channel, supported voltage range, duration span in duration mode, finite full-scale current
"""

from math import isfinite
from typing import ClassVar
from typing import Self

from pydantic import BaseModel
from pydantic import ConfigDict
from pydantic import Field
from pydantic import model_validator

from constants import CHANNEL_MAP
from constants import MAX_DURATION_S
from constants import MAX_NPLC
from constants import MIN_DURATION_S
from constants import MIN_NPLC
from constants import VOLTAGE_RANGES_V

from instrument import SMUKeithleyDAQ6510


class AcquisitionSettings(BaseModel):
    """
    Immutable snapshot of the selected acquisition:
        * 1. A reading count selects SimpleLoop and turns the duration into a preview value; 
        *    its absence selects DurationLoop and makes the duration the hardware limit.
        * 2. The line frequency here is the preview setting, the driver reads the actual 
        *    frequency and aperture back from the instrument once connected.
    """

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, allow_inf_nan=False)
    channel: str

    rate_hz: float = Field(gt=0)
    nplc: float = Field(ge=MIN_NPLC, le=MAX_NPLC)
    line_hz: float = Field(gt=0)

    shunt_ohm: float = Field(gt=0)
    voltage_range: float

    reading_count: int | None = Field(default=None, gt=0)
    duration_s: float = Field(gt=0)

    @model_validator(mode="after")
    def validate_measurement(self: Self) -> Self:
        """
        The channel must be mapped. 
        The voltage range supported by the driver.
        The duration must fit the hardware span when a duration drives the capture.
        The range/shunt pairing must produce a finite full-scale current so downstream conversions stay real numbers.
        """
        if self.channel not in CHANNEL_MAP:
            raise ValueError(f"Unknown mapped channel: {self.channel}")
        if self.voltage_range not in VOLTAGE_RANGES_V:
            raise ValueError(f"Unsupported DC voltage range: {self.voltage_range:g} V")

        # The duration span only matters when it drives the capture (no reading count); 
        # The counting loop gets its stop condition from the count instead.
        if self.reading_count is None and not MIN_DURATION_S <= self.duration_s <= MAX_DURATION_S:
            raise ValueError(f"DurationLoop requires {MIN_DURATION_S:g} to {MAX_DURATION_S:g} seconds.")

        # Full-scale current is derived from range and shunt, so it can only be rejected here.
        full_scale_ma = SMUKeithleyDAQ6510.voltage_to_current_ma(self.voltage_range, self.shunt_ohm)
        if not isfinite(full_scale_ma):
            raise ValueError("The selected range and shunt produce a non-finite current.")

        return self
