"""Text and CSV reports for the monthly EV cost command."""

import csv
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from itertools import groupby
from pathlib import Path
from typing import Iterable

from ..billing.sources import SourceDay
from ..ev.cost import EXCLUDED_LINES, EVSession, MonthlyEVReport
from ..ev.detection import EVModel
from ..ev.retrieval import MonthlyEVRun
from ..home import ZONE


def _local(stamp: datetime) -> str:
    return stamp.astimezone(ZONE).isoformat(timespec="minutes")


def _format_dates(dates: list[date]) -> str:
    spans = []
    for _, group in groupby(enumerate(dates), key=lambda item: item[1] - timedelta(days=item[0])):
        days = [day for _, day in group]
        spans.append(str(days[0]) if len(days) == 1 else f"{days[0]} through {days[-1]}")
    return ", ".join(spans) or "none"


def _coverage_lines(label: str, days: tuple[SourceDay, ...]) -> list[str]:
    return [f"  {label} | {origin:<7} {_format_dates([day.day for day in days if day.origin == origin])}"
            for origin in ("stored", "fetched", "missing")]


def _context_edge(left: bool, right: bool) -> str:
    return ",".join(label for flag, label in ((left, "start"), (right, "end")) if flag) or "-"


def _format_model(model: EVModel) -> str:
    if model.calibrated:
        source = (f"median of {model.clean_stops} clean stops from {model.measured_from} "
                  f"through {model.measured_through}")
    else:
        source = f"fixed reference, only {model.clean_stops} clean stops in the previous two months"
    return f"EV power {model.power_kw} kW | {source}"


def format_monthly_ev(run: MonthlyEVRun) -> str:
    lines = [
        f"Estimated EV charging cost | {run.month:%Y-%m} | Europe/Brussels",
        "Source coverage",
        *_coverage_lines("Usage incl. boundary context", run.usage),
        *_coverage_lines("Market prices", run.prices),
    ]
    report = run.report
    if report is None:
        lines.append("Estimate unavailable because required source data is missing or incomplete.")
        issues = defaultdict(list)
        for issue in run.issues:
            issues[issue.source, issue.reason].append(issue.day)
        lines.extend(f"  {source} | {_format_dates(days)} | {reason}" for (source, reason), days in issues.items())
        return "\n".join(lines)

    lines.extend([
        _format_model(report.model),
        "Without EV: replay the recorded solar and household load, including later use of saved battery energy.",
        f"Estimated charging {report.charging_kwh:.3f} kWh",
        f"Additional grid import {report.additional_import_kwh:.3f} kWh, including "
        f"{report.battery_import_kwh:.3f} kWh from later household battery use",
        f"Additional injection without EV {report.foregone_injection_kwh:.3f} kWh",
        f"Household grid import {report.household.import_kwh:.3f} kWh with EV / "
        f"{report.without_ev.import_kwh:.3f} kWh without EV",
        f"Household injection {report.household.export_kwh:.3f} kWh with EV / "
        f"{report.without_ev.export_kwh:.3f} kWh without EV",
        f"Physical change in injection charge {report.injection_credit_change_eur:+.2f} EUR. "
        "The comparison keeps the with-EV injection charge in both columns.",
        f"Without-EV bill using its estimated injection {report.without_ev.included_cost_eur:.2f} EUR incl. VAT "
        "before capacity and the grid tariff cap.",
        f"Unpriced following-month import {report.following_month_import_kwh:.3f} kWh | "
        f"following-month injection {report.following_month_injection_kwh:.3f} kWh | "
        f"unresolved battery {report.unresolved_battery_kwh:.3f} kWh | "
        f"unresolved source {report.unresolved_source_kwh:.3f} kWh",
        "",
        f"{'Included charges (EUR)':<27} {'With EV':>10} {'Without EV':>10} {'Change':>10}",
    ])
    for line in (*report.charges, report.subtotal):
        lines.append(f"{line.name:<27} {line.with_ev_eur:>10.2f} {line.without_ev_eur:>10.2f} {line.change_eur:>+10.2f}")
    average = report.average_eur_per_kwh
    lines.append(
        f"Average EV cost {average:.4f} EUR/kWh charged incl. VAT"
        if average is not None else "Average EV cost unavailable because no charging was detected."
    )
    lines.extend([
        "",
        "Outside the EV subtotal | capacity, grid tariff cap and their effect on VAT",
    ])
    if report.household.total_eur is None:
        lines.append("Household capacity and grid tariff cap unavailable without a billing peak.")
    else:
        excluded = {line.name: line.amount_eur for line in report.household.lines if line.name in EXCLUDED_LINES}
        lines.extend([
            f"Household billing peak {report.household.billing_peak_kw} kW",
            f"Household capacity {excluded['Capacity']:.2f} EUR before VAT",
            f"Household grid tariff cap adjustment {excluded.get('Grid tariff cap adjustment', Decimal(0)):.2f} EUR before VAT",
            f"Household total incl. capacity and VAT {report.household.total_eur:.2f} EUR",
        ])
    amounts = report.session_amounts_incl_vat
    lines.extend([
        "",
        f"Session charges incl. VAT {sum(amounts, Decimal(0)):+.2f} EUR",
        f"Welcome discount change incl. VAT {report.discount_change_incl_vat:+.2f} EUR",
        f"Rounding {report.session_rounding_eur:+.2f} EUR",
        "",
        "Detected sessions | observed Brussels times, exclusive end",
    ])
    if not report.sessions:
        lines.append("No sessions met the detection rule.")
    else:
        lines.append(f"{'Block':>5}  {'Observed start':<22}  {'Observed end':<22}  {'kWh in month':>12}  "
                     f"{'Variable EUR incl. VAT':>22}  Context edge")
        for session, amount in zip(report.sessions, amounts):
            edge = _context_edge(session.touches_context_start, session.touches_context_end)
            lines.append(f"{session.block:>5}  {_local(session.observed_start)}  {_local(session.observed_end)}"
                         f"  {session.energy_kwh:>12.3f}  {amount:>+22.2f}  {edge}")
    return "\n".join(lines)


def _write_csv(path: Path, headers: tuple[str, ...], rows: Iterable[tuple[object, ...]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(headers)
        writer.writerows(rows)


def _session_row(session: EVSession, amount: Decimal) -> tuple[object, ...]:
    return (
        session.block, _local(session.observed_start), _local(session.observed_end),
        _local(session.month_start), _local(session.month_end),
        session.touches_context_start, session.touches_context_end, session.energy_kwh, session.energy_cost_eur,
        session.variable_cost_eur, amount,
    )


def write_monthly_ev_details(report: MonthlyEVReport, output: Path) -> None:
    output.mkdir(parents=True, exist_ok=True)
    _write_csv(
        output / "sessions.csv",
        ("block", "observed_start", "observed_end", "start_in_month", "end_in_month",
         "touches_context_start", "touches_context_end", "ev_kwh", "energy_cost_eur",
         "variable_cost_eur", "variable_cost_eur_incl_vat"),
        (_session_row(session, amount) for session, amount in zip(report.sessions, report.session_amounts_incl_vat)),
    )
    _write_csv(
        output / "quarters.csv",
        ("start_at", "blocks", "ev_kwh", "additional_import_kwh", "foregone_injection_kwh",
         "with_ev_import_kwh", "with_ev_injection_kwh", "without_ev_import_kwh", "without_ev_injection_kwh",
         "spot_eur_per_mwh", "import_eur_per_kwh", "injection_eur_per_kwh"),
        (
            (_local(q.baseline.start_at), " ".join(str(block) for block in sorted(
                {part.block for part in q.sessions} | {impact.block for impact in q.impacts})),
             sum((part.ev_kwh for part in q.sessions), Decimal(0)),
             sum((impact.additional_import_kwh for impact in q.impacts), Decimal(0)),
             sum((impact.foregone_injection_kwh for impact in q.impacts), Decimal(0)),
             q.baseline.import_kwh, q.baseline.export_kwh, q.without_ev.import_kwh, q.without_ev.export_kwh,
             q.spot_eur_per_mwh, q.import_eur_per_kwh, q.injection_eur_per_kwh)
            for q in report.quarters
        ),
    )
    _write_csv(
        output / "session-quarters.csv",
        ("start_at", "block", "ev_kwh", "additional_import_kwh", "foregone_injection_kwh",
         "import_cost_eur", "injection_cost_eur", "energy_cost_eur", "battery_import_kwh", "import_linked_cost_eur"),
        (
            (_local(part.start_at), part.block, part.ev_kwh, part.additional_import_kwh,
             part.foregone_injection_kwh, part.import_cost_eur, Decimal(0), part.energy_cost_eur,
             part.battery_import_kwh, part.import_linked_cost_eur)
            for session in report.sessions for part in session.quarters
        ),
    )
    _write_csv(
        output / "grid-impacts.csv",
        ("price_quarter", "impact_at", "charging_at", "block", "battery", "additional_import_kwh",
         "foregone_injection_kwh", "import_eur_per_kwh"),
        ((_local(q.baseline.start_at), _local(impact.start_at), _local(impact.origin_at), impact.block,
          impact.battery, impact.additional_import_kwh, impact.foregone_injection_kwh, q.import_eur_per_kwh)
         for q in report.quarters for impact in q.impacts),
    )
