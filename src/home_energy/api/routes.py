"""Synchronous endpoints with HTTP serialization and documented outcomes."""

import base64
from datetime import date

from fastapi import APIRouter, Request

from ..ev.cost import IncompleteMonthError
from ..ev.detection import DailyCharging, EVModel
from ..home import ZONE
from ..reports.ev_cost_pdf import render_monthly_ev_pdf
from .schemas import (ConsumptionIntervalResponse, DailyEVResponse, DailyUsageReportResponse, DailyUsageRequest,
                      DayAheadReportRequest, DayAheadReportResponse, ErrorResponse, EVBlockResponse, EVModelResponse,
                      HealthResponse, HighPriceRangeResponse, MonthlyEVIncompleteResponse, MonthlyEVPDFReportResponse,
                      MonthlyEVReportRequest, MonthlyEVReportResponse, MonthlyEVSessionResponse)


router = APIRouter()
ev_router = APIRouter()


def _ev_model(model: EVModel) -> EVModelResponse:
    return EVModelResponse(
        power_kw=str(model.power_kw), clean_stops=model.clean_stops,
        method="median_clean_stop_drop" if model.calibrated else "fixed_reference",
        measured_from=model.measured_from, measured_through=model.measured_through,
    )


def _daily_ev(ev: DailyCharging) -> DailyEVResponse:
    return DailyEVResponse(
        total_kwh=str(ev.total_kwh), model=_ev_model(ev.model),
        blocks=[EVBlockResponse(start_at=block.start_at.astimezone(ZONE), end_at=block.end_at.astimezone(ZONE),
                                power_kw=str(block.power_kw), energy_kwh=str(block.energy_kwh))
                for block in ev.blocks],
    )


def _error_docs(statuses):
    descriptions = {
        422: "Invalid date, threshold, hysteresis margin, or request fields.",
        502: "Price provider unavailable, or invalid provider data.",
        503: "Prices not yet published, or database unavailable.",
        500: "Invalid server configuration or report processing failure.",
    }
    return {status: {"model": ErrorResponse, "description": descriptions[status],
                     "content": {"application/json": {"example": {
                         "status": "error", "error": descriptions[status],
                         "code": {422: "invalid_request", 502: "provider_unavailable",
                                  503: "prices_unavailable", 500: "internal_error"}[status],
                         "retryable": status in (502, 503),
                     }}}} for status in statuses}


@router.post("/api/v1/reports/day-ahead", response_model=DayAheadReportResponse,
             operation_id="prepare_day_ahead_report", tags=["reports"],
             summary="Prepare a stored day-ahead price report",
             description="Fetch missing prices, persist a complete day, and return analysis and a base64 PNG. "
                         "Existing days are reused. Actual prices are drawn as interval steps. Warning ranges are "
                         "contiguous runs strictly above threshold minus hysteresis containing a price above threshold. "
                         "Ranges expand in both directions and match the chart's red steps. "
                         "Both success and warning reports return HTTP 200.",
             responses=_error_docs((422, 502, 503, 500)))
def day_ahead_report(payload: DayAheadReportRequest, request: Request):
    report = request.app.state.report_service(payload.date, payload.threshold_eur_per_mwh,
                                             hysteresis=payload.hysteresis_eur_per_mwh)
    return DayAheadReportResponse(
        date=report.day, market=report.market, timezone=report.timezone,
        threshold_eur_per_mwh=str(report.threshold), hysteresis_eur_per_mwh=str(report.hysteresis),
        fetched_at=report.fetched_at,
        status="warning" if report.high_price_ranges else "success",
        image=base64.b64encode(report.png).decode("ascii"),
        image_filename=f"day-ahead-{report.day}.png", warning=report.warning,
        high_price_ranges=[HighPriceRangeResponse(start_at=r.start_at.astimezone(ZONE),
                                                 end_at=r.end_at.astimezone(ZONE))
                           for r in report.high_price_ranges],
    )


@router.post("/api/v1/reports/usage/daily", response_model=DailyUsageReportResponse,
             operation_id="prepare_daily_usage_report", tags=["reports"],
             summary="Prepare a completed daily consumption report",
             description="Return consumption readings, the daily total and a base64 PNG. Only dates at least two days "
                         "ago are accepted; omit date for two days ago in Europe/Brussels. Missing complete days are "
                         "stored once. For a home with EV charging, `ev` holds the estimated blocks, also drawn in the "
                         "PNG: total power strictly above the detection threshold for at least two hours, with "
                         "two-hour context before and after the day. Otherwise `ev` is null. "
                         "Decimal powers and energies are strings; all times carry Brussels offsets.",
             responses={status: {"model": ErrorResponse, "description": description} for status, description in (
                 (422, "Invalid date; select a date at least two days ago."),
                 (502, "FusionSolar request or incomplete consumption data."),
                 (503, "Database unavailable."), (500, "Configuration or image processing failure."))})
def daily_usage_report(payload: DailyUsageRequest, request: Request):
    report = request.app.state.usage_report_service(payload.date)
    usage = report.usage
    return DailyUsageReportResponse(
        date=usage.day, fetched_at=usage.fetched_at, total_kwh=str(usage.total_kwh),
        consumption=[ConsumptionIntervalResponse(start_at=s.start_at.astimezone(ZONE), end_at=s.end_at.astimezone(ZONE),
                                                 power_kw=str(s.power_kw)) for s in usage.consumption],
        ev=_daily_ev(report.ev) if report.ev is not None else None,
        image=base64.b64encode(report.png).decode("ascii"), image_filename=f"usage-{usage.day}.png",
    )


@ev_router.post("/api/v1/reports/ev/monthly", response_model=MonthlyEVPDFReportResponse | MonthlyEVReportResponse,
             operation_id="prepare_monthly_ev_report", tags=["reports"],
             summary="Estimate monthly EV charging costs",
             description="Compare estimated household bills with and without EV charging, using the same injection "
                         "credit, and return chronological session detail for a completed Brussels "
                         "month. Read stored snapshots first and fetch missing days in memory. Include only "
                         "charging in the requested month, with observed bounds and boundary flags for each session. "
                         "Set include_pdf to true to also return a base64 PDF cost statement.",
             responses={
                 422: {"model": ErrorResponse, "description": "Invalid, unfinished, or unsupported month."},
                 503: {"model": MonthlyEVIncompleteResponse | ErrorResponse,
                       "description": "Incomplete monthly source coverage or database unavailable."},
                 500: {"model": ErrorResponse, "description": "Configuration or report processing failure."},
             })
def monthly_ev_report(payload: MonthlyEVReportRequest, request: Request) -> MonthlyEVReportResponse:
    run = request.app.state.monthly_ev_report_service(date.fromisoformat(f"{payload.month}-01"))
    report = run.report
    if report is None:
        raise IncompleteMonthError(run.issues)

    average = report.average_eur_per_kwh
    subtotal = report.subtotal
    summary = MonthlyEVReportResponse(
        month=f"{report.month:%Y-%m}", ev_model=_ev_model(report.model), session_count=len(report.sessions), charging_kwh=f"{report.charging_kwh:.3f}",
        with_ev_eur_incl_vat=f"{subtotal.with_ev_eur:.2f}", without_ev_eur_incl_vat=f"{subtotal.without_ev_eur:.2f}",
        cost_eur_incl_vat=f"{subtotal.change_eur:.2f}",
        average_eur_per_kwh_incl_vat=f"{average:.4f}" if average is not None else None,
        sessions=[MonthlyEVSessionResponse(
            observed_start=session.observed_start.astimezone(ZONE), observed_end=session.observed_end.astimezone(ZONE),
            charging_kwh=f"{session.energy_kwh:.3f}",
            average_dynamic_eur_per_kwh=f"{session.average_dynamic_eur_per_kwh:.4f}",
            continues_from_previous_month=session.observed_start < session.month_start,
            continues_into_next_month=session.observed_end > session.month_end,
            touches_context_start=session.touches_context_start, touches_context_end=session.touches_context_end,
        ) for session in report.sessions],
    )
    if payload.include_pdf:
        return MonthlyEVPDFReportResponse(
            **summary.model_dump(), pdf=base64.b64encode(render_monthly_ev_pdf(report)).decode("ascii"),
            pdf_filename=f"ev-laden-{summary.month}.pdf",
        )
    return summary


@router.get("/health/live", response_model=HealthResponse, operation_id="check_liveness",
            tags=["health"], summary="Check that the HTTP process is alive")
def live():
    return HealthResponse()


@router.get("/health/ready", response_model=HealthResponse, operation_id="check_readiness",
            tags=["health"], summary="Check PostgreSQL and the initialized application schema",
            description="Checks database reads only; never calls ENTSO-E or FusionSolar.",
            responses=_error_docs((503, 500)))
def ready(request: Request):
    request.app.state.readiness_probe()
    return HealthResponse()
