"""Explicit public request, response, and error schemas."""

import re
from datetime import date as CalendarDate, datetime, timezone
from decimal import Decimal
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

from ..prices.analysis import DEFAULT_HYSTERESIS, DEFAULT_THRESHOLD
from ..prices.ingestion import validate_price_range
from ..usage.daily import validate_daily_date
from ..usage.ev import DETECTION_THRESHOLD_KW, MINIMUM_EV_DURATION, MODEL_VERSION


class DayAheadReportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    date: CalendarDate = Field(description="Calendar date YYYY-MM-DD in Europe/Brussels; at most tomorrow.",
                       examples=["2026-10-12"])
    threshold_eur_per_mwh: Decimal = Field(default=DEFAULT_THRESHOLD, allow_inf_nan=False,
                                         description="Actual prices strictly above this finite EUR/MWh threshold warn.",
                                         examples=["328"])
    hysteresis_eur_per_mwh: Decimal = Field(
        default=DEFAULT_HYSTERESIS, allow_inf_nan=False, ge=0,
        description="Expand warning ranges in both directions through prices strictly above threshold minus this margin. "
                    "Zero restores strict threshold ranges.", examples=["90"],
    )

    @field_validator("date", mode="before")
    @classmethod
    def iso_date(cls, value):
        if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            raise ValueError("Use a calendar date YYYY-MM-DD.")
        return value

    @field_validator("date")
    @classmethod
    def allowed_date(cls, value):
        validate_price_range(value)
        return value


class HighPriceRangeResponse(BaseModel):
    start_at: AwareDatetime = Field(description="Inclusive start, ISO 8601 with Brussels UTC offset.")
    end_at: AwareDatetime = Field(description="Exclusive end, ISO 8601 with Brussels UTC offset.")


class DayAheadReportResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "date": "2026-10-12", "market": "BE", "timezone": "Europe/Brussels",
        "threshold_eur_per_mwh": "328", "hysteresis_eur_per_mwh": "90",
        "fetched_at": "2026-10-11T17:00:00Z",
        "status": "warning", "image": "<base64 PNG>", "image_mime_type": "image/png",
        "image_filename": "day-ahead-2026-10-12.png", "warning": "van 17:00 tot 19:00",
        "high_price_ranges": [{"start_at": "2026-10-12T17:00:00+02:00",
                               "end_at": "2026-10-12T19:00:00+02:00"}],
    }]})

    date: CalendarDate
    market: Literal["BE"] = "BE"
    timezone: Literal["Europe/Brussels"] = "Europe/Brussels"
    threshold_eur_per_mwh: str = Field(description="Exact Decimal threshold in EUR/MWh, encoded as a string.")
    hysteresis_eur_per_mwh: str = Field(description="Exact Decimal expansion margin in EUR/MWh, encoded as a string.")
    fetched_at: AwareDatetime = Field(description="Timestamp of the stored provider snapshot.")
    status: Literal["success", "warning"]
    image: str = Field(description="PNG encoded as plain base64, without a data-URL prefix.",
                       json_schema_extra={"contentEncoding": "base64", "contentMediaType": "image/png"})
    image_mime_type: Literal["image/png"] = "image/png"
    image_filename: str
    warning: str | None = Field(description="Plain Dutch warning summary, or null; no Discord formatting.")
    high_price_ranges: list[HighPriceRangeResponse]


class ErrorResponse(BaseModel):
    status: Literal["error"] = "error"
    error: str = Field(description="Sanitized human-readable message.")
    code: Literal["invalid_request", "prices_unavailable", "provider_unavailable",
                  "invalid_provider_data", "database_unavailable", "configuration_error",
                  "internal_error", "not_found", "method_not_allowed", "http_error", "incomplete_month"] = Field(
                      description="Stable code for workflow branching.")
    retryable: bool = Field(description="Retrying unchanged input could help; caller chooses delay and limit.")


class HealthResponse(BaseModel):
    status: Literal["ok"] = "ok"


class DailyUsageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    date: CalendarDate | None = Field(default=None, description="YYYY-MM-DD in Europe/Brussels, at least two days ago. Omit for two days ago.")

    @field_validator("date", mode="before")
    @classmethod
    def iso_date(cls, value):
        if value is not None and (not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value)):
            raise ValueError("Use a calendar date YYYY-MM-DD.")
        return value

    @field_validator("date")
    @classmethod
    def allowed_date(cls, value):
        if value is not None:
            validate_daily_date(value, datetime.now(timezone.utc))
        return value


class ConsumptionIntervalResponse(BaseModel):
    start_at: AwareDatetime
    end_at: AwareDatetime = Field(description="Exclusive end; five-minute interval.")
    power_kw: str = Field(description="Total consumption in kW; exact Decimal string.")
    ev_power_kw: str = Field(description="Estimated EV kW: 0 off, the month's EV power on.")


class EVBlockResponse(BaseModel):
    start_at: AwareDatetime = Field(description="Inclusive start clipped to the requested day.")
    end_at: AwareDatetime = Field(description="Exclusive end clipped to the requested day.")
    power_kw: str
    energy_kwh: str


class EVModelResponse(BaseModel):
    version: str = MODEL_VERSION
    power_kw: str = Field(description="EV power used for the whole calendar month, rounded to 0.001 kW.")
    method: Literal["median_clean_stop_drop", "fixed_reference"] = Field(
        description="Median drop when charging stops, or the fixed reference when there are too few clean stops.")
    clean_stops: int = Field(description="Clean charging stops found in the measured months.")
    measured_from: CalendarDate = Field(description="First day of the two calendar months before the report's month.")
    measured_through: CalendarDate = Field(description="Last day of the month before the report's month.")
    detection_threshold_kw: str = str(DETECTION_THRESHOLD_KW)
    minimum_minutes: int = int(MINIMUM_EV_DURATION.total_seconds() / 60)


class EVUsageReportResponse(BaseModel):
    date: CalendarDate
    timezone: Literal["Europe/Brussels"] = "Europe/Brussels"
    status: Literal["complete"] = "complete"
    fetched_at: AwareDatetime = Field(description="Timestamp of the requested day's FusionSolar snapshot.")
    total_kwh: str = Field(description="FusionSolar total consumption for the completed day, in kWh.")
    total_kwh_source: Literal["fusionsolar.totalUsePower"] = "fusionsolar.totalUsePower"
    ev_total_kwh: str = Field(description="Estimated EV energy inside the requested day, in kWh.")
    ev_model: EVModelResponse
    consumption: list[ConsumptionIntervalResponse]
    ev_blocks: list[EVBlockResponse]
    image: str = Field(description="PNG encoded as plain base64, without a data-URL prefix.",
                       json_schema_extra={"contentEncoding": "base64", "contentMediaType": "image/png"})
    image_mime_type: Literal["image/png"] = "image/png"
    image_filename: str


class MonthlyEVReportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    month: str = Field(pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$", examples=["2026-10"],
                       description="Completed Europe/Brussels calendar month with configured tariffs, YYYY-MM.")
    include_pdf: bool = Field(default=False, description="Include a base64 Dutch PDF cost statement.")

    @field_validator("month")
    @classmethod
    def valid_month(cls, value: str) -> str:
        CalendarDate.fromisoformat(f"{value}-01")
        return value


class MonthlyEVSessionResponse(BaseModel):
    observed_start: AwareDatetime = Field(description="Observed inclusive start with Brussels UTC offset.")
    observed_end: AwareDatetime = Field(description="Observed exclusive end with Brussels UTC offset.")
    charging_kwh: str = Field(description="Estimated energy charged inside this month, rounded to 0.001 kWh.")
    average_dynamic_eur_per_kwh: str = Field(
        description="Additional dynamic import per charged kWh, including later household import attributed "
                    "to this session inside the billed month, before VAT and rounded to 0.0001 EUR/kWh.")
    continues_from_previous_month: bool
    continues_into_next_month: bool
    touches_context_start: bool
    touches_context_end: bool


class MonthlyEVReportResponse(BaseModel):
    status: Literal["complete"] = "complete"
    month: str
    timezone: Literal["Europe/Brussels"] = "Europe/Brussels"
    ev_model: EVModelResponse
    session_count: int
    charging_kwh: str = Field(description="Estimated energy charged inside this month, rounded to 0.001 kWh.")
    with_ev_eur_incl_vat: str = Field(description="Estimated monthly bill with EV charging, in EUR including VAT "
                                                 "and excluding capacity and the grid tariff cap.")
    without_ev_eur_incl_vat: str = Field(description="Estimated monthly bill without EV charging, in EUR including "
                                                    "VAT, using the same injection credit and excluding capacity "
                                                    "and the grid tariff cap.")
    cost_eur_incl_vat: str = Field(description="Difference between the two monthly amounts, rounded to cents.")
    average_eur_per_kwh_incl_vat: str | None = Field(
        description="Monthly bill increase divided by all estimated charging kWh, rounded to 0.0001 EUR/kWh. "
                    "Null when no charging was detected.")
    sessions: list[MonthlyEVSessionResponse] = Field(description="Sessions with charging in the month, ordered by UTC start.")


class MonthlyEVPDFReportResponse(MonthlyEVReportResponse):
    pdf: str = Field(description="Base64-encoded PDF cost statement.")
    pdf_filename: str
    pdf_mime_type: Literal["application/pdf"] = "application/pdf"


class MonthlyEVSourceIssueResponse(BaseModel):
    source: Literal["Usage", "Usage context", "Market prices"]
    day: CalendarDate


class MonthlyEVIncompleteResponse(ErrorResponse):
    code: Literal["incomplete_month"] = "incomplete_month"
    source_issues: list[MonthlyEVSourceIssueResponse] = Field(description="Missing or incomplete source dates.")
