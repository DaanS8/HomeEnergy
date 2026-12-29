"""Initialize storage, fill selected domains, and export database-only charts."""

import argparse
import sys
from calendar import monthrange
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

import psycopg

from .database import initialize_schema
from .database.connection import DatabaseConfigurationError
from .filling import FillError
from .prices import DayAheadPriceRepository
from .prices.analysis import DEFAULT_HYSTERESIS, DEFAULT_THRESHOLD
from .prices.ingestion import DayAheadPriceIngestionService
from .prices.entsoe import PriceAPIError
from .usage.ingestion import UsageIngestionService
from .usage.fusionsolar import FusionSolarError


def _report_error(exc):
    if isinstance(exc, psycopg.Error):
        print("Database operation failed. Check PG* settings, PostgreSQL availability, "
              "and run home-energy init-db before filling or charting.", file=sys.stderr)
    else:
        print(f"Error: {exc}", file=sys.stderr)


def _threshold(value):
    try:
        threshold = Decimal(value)
    except InvalidOperation:
        raise argparse.ArgumentTypeError("Threshold must be a finite number in EUR/MWh.") from None
    if not threshold.is_finite():
        raise argparse.ArgumentTypeError("Threshold must be a finite number in EUR/MWh.")
    return threshold


def _hysteresis(value):
    margin = _threshold(value)
    if margin < 0:
        raise argparse.ArgumentTypeError("Hysteresis must be nonnegative.")
    return margin


def _month(value: str) -> date:
    try:
        if len(value) == 7:
            return date.fromisoformat(value + "-01")
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("Month must be YYYY-MM.")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Manage home electricity usage and day-ahead market prices.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init-db", help="Initialize all application tables transactionally")
    fill = commands.add_parser("fill", help="Fill a date or inclusive date range")
    fill.add_argument("domain", choices=("usage", "prices"))
    fill.add_argument("date", type=date.fromisoformat, help="YYYY-MM-DD in Europe/Brussels")
    fill.add_argument("--end-date", type=date.fromisoformat, help="Inclusive last date")
    chart = commands.add_parser("chart", help="Export a chart from PostgreSQL without fetching")
    chart.add_argument("domain", choices=("prices",))
    chart.add_argument("date", type=date.fromisoformat)
    chart.add_argument("--output", required=True, type=Path, help="PNG output path")
    chart.add_argument("--threshold", type=_threshold, default=DEFAULT_THRESHOLD, help="Actual price trigger in EUR/MWh")
    chart.add_argument("--hysteresis", type=_hysteresis, default=DEFAULT_HYSTERESIS,
                       help="Expand ranges above trigger minus this EUR/MWh margin (default: 90; 0 disables expansion)")
    cost = commands.add_parser("cost", help="Calculate the EnergyVision bill for a month or date range")
    cost.add_argument("period", help="YYYY-MM for a calendar month, or YYYY-MM-DD for a start date")
    cost.add_argument("--end-date", type=date.fromisoformat, help="Inclusive last date for a date range")
    meter = cost.add_mutually_exclusive_group()
    meter.add_argument("--meter-csv", type=Path, help="CSV of quarter-hour grid import and export in kWh")
    meter.add_argument("--energyvision-daily", type=Path, help="EnergyVision daily API JSON for usage-linked charges")
    peak = cost.add_mutually_exclusive_group()
    peak.add_argument("--billing-peak-kw", type=_threshold, help="Fluvius billing peak or monthly rolling average in kW")
    peak.add_argument("--monthly-peaks-csv", type=Path, help="Calculate capacity using a CSV of month,peak_kw values")
    ev_cost = commands.add_parser("ev-cost", help="Estimate the EV charging cost for a Brussels calendar month")
    ev_cost.add_argument("month", type=_month, help="YYYY-MM")
    ev_cost.add_argument("--stored-only", action="store_true", help="Use PostgreSQL snapshots without provider access")
    ev_cost.add_argument("--output", type=Path, help="Directory for session and quarter CSV detail")
    ev_peak = ev_cost.add_mutually_exclusive_group()
    ev_peak.add_argument("--billing-peak-kw", type=_threshold, help="Household billing peak or rolling average in kW")
    ev_peak.add_argument("--monthly-peaks-csv", type=Path, help="Calculate household capacity from month,peak_kw values")
    investigate = commands.add_parser("investigate", help="Export consumption-only EV hypotheses and graphs")
    investigate.add_argument("domain", choices=("ev",))
    investigate.add_argument("date", type=date.fromisoformat)
    investigate.add_argument("--end-date", type=date.fromisoformat, required=True)
    investigate.add_argument("--output", type=Path, default=Path("outputs/ev-investigation"))
    investigate.add_argument("--fetch", action="store_true", help="Fill missing completed days, including adjacent context days")
    investigate.add_argument("--consumption-unit", choices=("kW", "W"), default="kW",
                             help="Declare the power unit when source metadata is absent")
    investigate.add_argument("--threshold-kw", type=float, default=2.13,
                             help="Reference threshold for selecting calibration candidates (default: 2.13 kW)")
    investigate.add_argument("--minimum-minutes", type=float, default=120)
    investigate.add_argument("--block-quantile", type=float, default=0.1)
    investigate.add_argument("--baseline-quantile", type=float, default=0.1)
    args = parser.parse_args(argv)
    try:
        if args.command == "init-db":
            initialize_schema()
            print("Database schema initialized.")
        elif args.command == "fill":
            ingestion = UsageIngestionService() if args.domain == "usage" else DayAheadPriceIngestionService()
            ingestion.fill(
                args.date, args.end_date,
                on_result=lambda r: print(f"{r.day}: {'stored' if r.inserted else 'already stored; skipped'}"),
            )
        elif args.command == "investigate":
            from .investigations.ev.analysis import EVDetectionConfig
            from .investigations.ev.report import run_investigation

            config = EVDetectionConfig(
                threshold_kw=args.threshold_kw, minimum_minutes=args.minimum_minutes,
                block_quantile=args.block_quantile, baseline_quantile=args.baseline_quantile,
            )
            run_investigation(args.date, args.end_date, args.output, fetch=args.fetch,
                              config=config, unit=args.consumption_unit)
        elif args.command == "ev-cost":
            from .billing import billing_peak_from_monthly_peaks, read_monthly_peaks_csv
            from .billing.monthly_ev import month_dates
            from .billing.presentation import format_monthly_ev, write_monthly_ev_details
            from .billing.retrieval import retrieve_monthly_ev_cost

            billing_peak_kw = args.billing_peak_kw
            if args.monthly_peaks_csv is not None:
                end = month_dates(args.month)[-1]
                billing_peak_kw = billing_peak_from_monthly_peaks(
                    args.month, end, read_monthly_peaks_csv(args.monthly_peaks_csv),
                )
            run = retrieve_monthly_ev_cost(args.month, stored_only=args.stored_only, billing_peak_kw=billing_peak_kw)
            print(format_monthly_ev(run))
            if run.report is None:
                return 1
            if args.output is not None:
                write_monthly_ev_details(run.report, args.output)
                print(f"CSV details written to {args.output}")
        elif args.command == "cost":
            from .billing import (billing_peak_from_monthly_peaks, costs_from_energyvision_daily,
                                  read_monthly_peaks_csv, retrieve_costs)

            if len(args.period) == 7 and args.end_date is None:
                start = date.fromisoformat(args.period + "-01")
                end = start.replace(day=monthrange(start.year, start.month)[1])
            else:
                start = date.fromisoformat(args.period)
                end = args.end_date or start
            billing_peak_kw = args.billing_peak_kw
            if args.monthly_peaks_csv is not None:
                billing_peak_kw = billing_peak_from_monthly_peaks(start, end, read_monthly_peaks_csv(args.monthly_peaks_csv))
            if args.energyvision_daily is not None:
                report = costs_from_energyvision_daily(start, end, args.energyvision_daily,
                                                       billing_peak_kw=billing_peak_kw)
            else:
                report = retrieve_costs(start, end, meter_csv=args.meter_csv, billing_peak_kw=billing_peak_kw)
            print(f"{start} through {end} | {report.meter_source}")
            print(f"Grid import {report.import_kwh:.3f} kWh | Injection {report.export_kwh:.3f} kWh")
            if report.highest_quarter_kw is not None:
                print(f"Highest quarter in this period {report.highest_quarter_kw:.3f} kW")
            if report.billing_peak_kw is not None:
                peak_source = "monthly peak CSV" if args.monthly_peaks_csv is not None else "supplied value"
                print(f"Billing peak {report.billing_peak_kw} kW ({peak_source})")
            for line in report.lines:
                print(f"{line.name:<26} {line.amount_eur:>8.2f} EUR")
            print(f"{'VAT':<26} {report.vat_eur:>8.2f} EUR")
            if args.energyvision_daily is not None:
                print(f"Subtotal for listed charges: {report.included_cost_eur:.2f} EUR incl. VAT")
            elif report.total_eur is None:
                print(f"Subtotal excluding capacity: {report.included_cost_eur:.2f} EUR incl. VAT")
            else:
                print(f"Total: {report.total_eur:.2f} EUR incl. VAT")
        else:
            from .charts import save_png
            from .prices.chart import create_price_chart

            day = DayAheadPriceRepository().load_day(args.date)
            if day is None:
                raise ValueError(f"No stored prices for {args.date}. Run home-energy fill prices {args.date} first.")
            figure = create_price_chart(day, threshold=args.threshold, hysteresis=args.hysteresis)
            try:
                save_png(figure, args.output)
            finally:
                figure.clear()
            print(f"Chart saved to {args.output}.")
        return 0
    except FillError as exc:
        print(f"Fill stopped at {exc.day}. Earlier committed days are retained; rerun to resume.", file=sys.stderr)
        _report_error(exc.cause)
    except (FusionSolarError, PriceAPIError, DatabaseConfigurationError, ValueError,
            KeyError, TypeError, OSError, psycopg.Error) as exc:
        _report_error(exc)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
