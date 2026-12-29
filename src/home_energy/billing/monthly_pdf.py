"""Dutch monthly EV cost statements with charts to check each detected session."""

from calendar import monthrange
from datetime import date, datetime, timedelta
from decimal import Decimal
from math import ceil

from matplotlib.axes import Axes
from matplotlib.figure import Figure
from matplotlib.lines import Line2D
from matplotlib.patches import Rectangle
from matplotlib.ticker import FuncFormatter, MaxNLocator

from ..charts import COLORS, render_pdf, steady_axis
from ..usage.chart import AXIS_MARGIN, AXIS_TOP, TICK_STEP, two_hour_ticks
from ..usage.ev import DETECTION_THRESHOLD_KW, SAMPLE_INTERVAL, EVModel
from .calculation import ZONE
from .monthly_ev import ChargeChange, EVSession, MonthlyEVReport


MONTHS = ("januari", "februari", "maart", "april", "mei", "juni", "juli", "augustus", "september", "oktober",
          "november", "december")
PAGE_WIDTH, PAGE_HEIGHT = 210 / 25.4 * 72, 297 / 25.4 * 72
LEFT, RIGHT = 43, PAGE_WIDTH - 43
TABLE_ROWS, APPENDIX_ROWS = 23, 4
INK, MUTED, RULE, PAPER_TINT = COLORS["surface"], "#465E74", "#D9E3EC", "#F1F6FA"
BILL_ROWS = (
    ("Dynamische netafname", ("Dynamic import",)),
    ("Distributie", ("Distribution",)),
    ("Bijzondere accijns", ("Special excise",)),
    ("Groenestroom en WKK", ("Green certificates (GSC)", "Cogeneration (WKK)")),
)
OTHER_ROW, VAT_ROW, TOTAL_ROW = "Overig (vaste kosten, korting, injectie)", "Btw", "Totaal incl. btw"
SNAPSHOT_LENGTH, SNAPSHOT_MARGIN = timedelta(hours=24), timedelta(hours=3)


def _bill_rows(report: MonthlyEVReport) -> list[ChargeChange]:
    """Show the charges that charging moves; everything else shares one row so the total still adds up."""
    def combined(label: str, lines: list[ChargeChange]) -> ChargeChange:
        return ChargeChange(label, sum((line.with_ev_eur for line in lines), Decimal(0)),
                            sum((line.without_ev_eur for line in lines), Decimal(0)))

    shown = {name for _, names in BILL_ROWS for name in names} | {"VAT"}
    return [
        *(combined(label, [line for line in report.charges if line.name in names]) for label, names in BILL_ROWS),
        combined(OTHER_ROW, [line for line in report.charges if line.name not in shown]),
        combined(VAT_ROW, [line for line in report.charges if line.name == "VAT"]),
        combined(TOTAL_ROW, [report.subtotal]),
    ]


def daily_charging(report: MonthlyEVReport) -> dict[date, Decimal]:
    days = {report.month.replace(day=day): Decimal(0)
            for day in range(1, monthrange(report.month.year, report.month.month)[1] + 1)}
    for session in report.sessions:
        for part in session.quarters:
            days[part.start_at.astimezone(ZONE).date()] += part.ev_kwh
    return days


def _number(value: Decimal, places: int) -> str:
    return f"{value:,.{places}f}".translate(str.maketrans(",.-", ".,−"))


def _euros(value: Decimal, places: int = 2) -> str:
    return f"{'−' if value < 0 else ''}€ {_number(abs(value), places)}"


def _offset(local: datetime) -> str:
    offset = local.strftime("%z")
    return f"{offset[:3]}:{offset[3:]}"


def _stamp(stamp: datetime) -> str:
    local = stamp.astimezone(ZONE)
    return f"{local:%d-%m %H:%M} {_offset(local)}"


def _flags(session: EVSession) -> str:
    return " · ".join(label for present, label in (
        (session.observed_start < session.month_start, "Vervolg uit vorige maand"),
        (session.observed_end > session.month_end, "Loopt door in volgende maand"),
        (session.touches_context_start, "Start op contextgrens"),
        (session.touches_context_end, "Einde op contextgrens"),
    ) if present)


def _text(page: Figure, x: float, y: float, value: str, *, size: float = 10, color: str = INK,
          weight: str = "normal", align: str = "left") -> None:
    page.text(x / PAGE_WIDTH, 1 - y / PAGE_HEIGHT, value, fontsize=size, color=color,
              fontweight=weight, ha=align, va="top", parse_math=False)


def _rect(page: Figure, x: float, y: float, width: float, height: float, color: str) -> None:
    page.add_artist(Rectangle((x / PAGE_WIDTH, 1 - (y + height) / PAGE_HEIGHT),
                              width / PAGE_WIDTH, height / PAGE_HEIGHT, transform=page.transFigure,
                              facecolor=color, edgecolor="none", zorder=-1))


def _rule(page: Figure, y: float) -> None:
    page.add_artist(Line2D([LEFT / PAGE_WIDTH, RIGHT / PAGE_WIDTH], [1 - y / PAGE_HEIGHT] * 2,
                           transform=page.transFigure, color=RULE, linewidth=0.8))


def _page(title: str, number: int, page_count: int, *, heading: str | None = None) -> Figure:
    page = Figure(figsize=(PAGE_WIDTH / 72, PAGE_HEIGHT / 72), facecolor="white")
    if heading is not None:
        _text(page, LEFT, 40, title, size=11, color=MUTED)
        _text(page, LEFT, 61, heading, size=24, weight="bold")
    _rule(page, 789)
    _text(page, LEFT, 800, "Home Energy  ·  Geschatte laadkosten", size=8.5, color=MUTED)
    _text(page, RIGHT, 800, f"Pagina {number} / {page_count}", size=8.5, color=MUTED, align="right")
    return page


def _axes(page: Figure, top: float, height: float, *, tick_margin: float) -> Axes:
    _rect(page, LEFT, top, RIGHT - LEFT, height, COLORS["background"])
    x, right = LEFT + 43, RIGHT - 26
    y, bottom = top + 12, top + height - tick_margin
    axes = page.add_axes([x / PAGE_WIDTH, 1 - bottom / PAGE_HEIGHT,
                          (right - x) / PAGE_WIDTH, (bottom - y) / PAGE_HEIGHT])
    axes.set_axisbelow(True)
    axes.tick_params(axis="both", labelsize=8, length=0, pad=4)
    axes.yaxis.set_major_locator(MaxNLocator(nbins=3))
    axes.yaxis.set_major_formatter(FuncFormatter(lambda value, _: f"{value:g}".replace(".", ",")))
    return axes


def _model_text(model: EVModel) -> str:
    power = f"Laadvermogen {_number(model.power_kw, 3)} kW"
    if not model.calibrated:
        return f"{power}  ·  vaste schatting"
    first, last = (MONTHS[day.month - 1] for day in (model.measured_from, model.measured_through))
    return f"{power}  ·  mediaan van {model.clean_stops} laadstops in {first} en {last}"


def _overview(report: MonthlyEVReport, title: str, page_count: int) -> Figure:
    page = _page(title, 1, page_count)
    _text(page, LEFT, 47, title, size=29, weight="bold")
    subtotal = report.subtotal
    _rect(page, LEFT, 101, RIGHT - LEFT, 74, COLORS["surface"])
    for x, label, amount in (
        (LEFT + 15, "Met EV-laden", subtotal.with_ev_eur),
        (LEFT + 181, "Zonder EV-laden", subtotal.without_ev_eur),
        (LEFT + 347, "Laadkosten incl. btw", subtotal.change_eur),
    ):
        _text(page, x, 115, label, size=10, color=COLORS["text"])
        _text(page, x, 132, _euros(amount), size=23, color=COLORS["accent"], weight="bold")
    average = report.average_eur_per_kwh
    _text(page, LEFT, 190, f"{len(report.sessions)} laadsessies  ·  {_number(report.charging_kwh, 3)} kWh geschat",
          size=10, color=MUTED)
    if average is not None:
        _text(page, RIGHT, 190, f"Gemiddeld {_euros(average, 4)}/kWh incl. btw", size=10, color=MUTED, align="right")

    _bill_table(page, report)
    _text(page, LEFT, 382, "Laadenergie per dag (kWh)", size=13, weight="bold")
    _text(page, LEFT, 404, _model_text(report.model), size=9.5, color=MUTED)
    days = daily_charging(report)
    axes = _axes(page, 425, 207, tick_margin=25)
    ticks = range(1, len(days) + 1, 2)
    axes.bar([day.day for day in days], [float(value) for value in days.values()], width=.72,
             color=COLORS["primary"], linewidth=0)
    axes.set(xlim=(.4, len(days) + .6), xticks=list(ticks), ylim=(0, max(1., float(max(days.values())) * 1.12)))
    if not report.sessions:
        axes.text(.5, .57, "Geen laadsessies gedetecteerd", transform=axes.transAxes,
                  ha="center", color=COLORS["text"], fontsize=10)

    direct_import = report.additional_import_kwh - report.battery_import_kwh
    _text(page, LEFT, 649, f"Extra netafname  {_number(direct_import, 3)} kWh tijdens laden  ·  "
          f"{_number(report.battery_import_kwh, 3)} kWh door later batterijgebruik", size=9.5)
    _text(page, LEFT, 669, f"Extra injectie zonder laden  {_number(report.foregone_injection_kwh, 3)} kWh  ·  "
          "waarde in laadkosten € 0,00", size=9.5)
    _text(page, LEFT, 692, "Dezelfde injectievergoeding geldt in beide bedragen. Zonnestroom die anders naar\n"
          "het net gaat, telt als gratis. Batterijstroom telt mee als het huis die later nodig heeft.",
          size=9.5, color=MUTED)
    _text(page, LEFT, 726, "Geschat met FusionSolar en kwartierprijzen. Excl. capaciteitstarief en nettariefplafond.",
          size=9.5, color=MUTED)
    unresolved = report.unresolved_battery_kwh + report.unresolved_source_kwh
    notes = []
    if report.following_month_import_kwh or report.following_month_injection_kwh:
        notes.append(f"Volgende maand  {_number(report.following_month_import_kwh, 3)} kWh extra afname  ·  "
                     f"{_number(report.following_month_injection_kwh, 3)} kWh extra injectie zonder EV")
    if unresolved:
        notes.append(f"{_number(unresolved, 3)} kWh laadenergie onbepaald")
    for index, note in enumerate(notes):
        _text(page, LEFT, 748 + index * 14, note, size=9, color=MUTED)
    return page


def _bill_table(page: Figure, report: MonthlyEVReport) -> None:
    columns = (RIGHT - 171, RIGHT - 85, RIGHT - 7)
    _rect(page, LEFT, 211, RIGHT - LEFT, 22, PAPER_TINT)
    _text(page, LEFT + 6, 217, "Maandkosten", size=9, weight="bold")
    for x, label in zip(columns, ("Met EV", "Zonder EV", "Verschil")):
        _text(page, x, 217, label, size=9, weight="bold", align="right")
    for index, line in enumerate(_bill_rows(report)):
        y = 234 + index * 17
        total = line.name == TOTAL_ROW
        if total:
            _rect(page, LEFT, y, RIGHT - LEFT, 17, PAPER_TINT)
        _text(page, LEFT + 6, y + 3, line.name, size=9, weight="bold" if total else "normal")
        for x, amount in zip(columns, (line.with_ev_eur, line.without_ev_eur, line.change_eur)):
            _text(page, x, y + 3, _euros(amount), size=9, weight="bold" if total else "normal", align="right")


def _table_page(report: MonthlyEVReport, title: str, page_number: int, page_count: int,
                rows: tuple[tuple[EVSession, Decimal], ...], *, last: bool) -> Figure:
    page = _page(title, page_number, page_count, heading="Laadsessies")
    _text(page, LEFT, 98, "Waargenomen tijden in Brussel (UTC-offset) · laadenergie binnen de maand",
          size=9.5, color=MUTED)
    _rect(page, LEFT, 121, RIGHT - LEFT, 30, PAPER_TINT)
    start_x, end_x, energy_x, cost_x = 83, 224, 391, RIGHT - 7
    for x, heading in [(LEFT + 6, "Nr."), (start_x, "Waargenomen start"), (end_x, "Waargenomen einde")]:
        _text(page, x, 132, heading, size=8.5, weight="bold")
    _text(page, energy_x, 132, "kWh", size=8.5, weight="bold", align="right")
    _text(page, cost_x, 125, "Variabele kosten\nincl. btw", size=8.5, weight="bold", align="right")

    for index, (session, amount) in enumerate(rows):
        y = 151 + index * 24
        _rule(page, y + 24)
        _text(page, LEFT + 6, y + 3, str(session.block), size=9, weight="bold")
        _text(page, start_x, y + 3, _stamp(session.observed_start), size=9)
        _text(page, end_x, y + 3, _stamp(session.observed_end), size=9)
        _text(page, energy_x, y + 3, _number(session.energy_kwh, 3), size=9, align="right")
        _text(page, cost_x, y + 3, _euros(amount), size=9, align="right")
        if flags := _flags(session):
            _text(page, start_x, y + 13.5, flags, size=7.7, color=MUTED)

    if last:
        y = 151 + len(rows) * 24 + 13
        _text(page, LEFT + 6, y, "Overig (korting, afronding)", size=9)
        _text(page, cost_x, y, _euros(report.discount_change_incl_vat + report.session_rounding_eur),
              size=9, align="right")
        _rect(page, LEFT, y + 16, RIGHT - LEFT, 28, PAPER_TINT)
        _text(page, LEFT + 6, y + 23, "Geschatte laadkosten incl. btw", size=11, weight="bold")
        _text(page, cost_x, y + 23, _euros(report.subtotal.change_eur), size=11, weight="bold", align="right")
    return page


def _snapshot_window(session: EVSession, first: datetime, last: datetime) -> tuple[datetime, datetime]:
    """Center a day on the session, shifted to stay inside the readings used for detection."""
    length = max(SNAPSHOT_LENGTH, session.observed_end - session.observed_start + 2 * SNAPSHOT_MARGIN)
    middle = session.observed_start + (session.observed_end - session.observed_start) / 2
    start = max(first, min(middle - length / 2, last - length))
    start = first + (start - first) // SAMPLE_INTERVAL * SAMPLE_INTERVAL
    return start, min(start + length, last)


def _session_chart(page: Figure, report: MonthlyEVReport, session: EVSession, top: float) -> None:
    begin, finish = session.observed_start.astimezone(ZONE), session.observed_end.astimezone(ZONE)
    hours, minutes = divmod((session.observed_end - session.observed_start) // timedelta(minutes=1), 60)
    _text(page, LEFT, top, f"Sessie {session.block}", size=11, weight="bold")
    clipped = (session.month_start, session.month_end) != (session.observed_start, session.observed_end)
    _text(page, LEFT + 75, top + 1, f"{begin:%d-%m %H:%M}  →  {finish:%d-%m %H:%M}  ·  {hours} u {minutes:02d}  ·  "
          f"{_number(session.energy_kwh, 1)} kWh{' in deze maand' if clipped else ''}", size=9, color=MUTED)

    start, stop = _snapshot_window(session, report.consumption[0][0], report.consumption[-1][0] + SAMPLE_INTERVAL)
    readings = [(stamp, power) for stamp, power in report.consumption if start <= stamp < stop]
    x = [edge for stamp, _ in readings for edge in (stamp, stamp + SAMPLE_INTERVAL)]
    total = [float(power) for _, power in readings for _ in range(2)]
    power_kw = float(report.model.power_kw)
    charging = [power_kw if any(other.observed_start <= stamp < other.observed_end for other in report.sessions)
                else 0. for stamp, _ in readings for _ in range(2)]
    billed = [session.month_start <= stamp < session.month_end for stamp, _ in readings for _ in range(2)]

    axes = _axes(page, top + 18, 122, tick_margin=31)
    axes.fill_between(x, 0, charging, where=billed, color=COLORS["accent"], alpha=.25, linewidth=0)
    axes.axhline(float(DETECTION_THRESHOLD_KW), color=COLORS["text_secondary"], linewidth=.8, linestyle=(0, (4, 3)))
    axes.plot(x, total, color=COLORS["primary"], linewidth=1.2)
    axes.plot(x, charging, color=COLORS["accent"], linewidth=1.2)
    peak = max(power for _, power in readings)
    ylim, yticks = steady_axis([peak], top=AXIS_TOP, margin=AXIS_MARGIN, tick_step=TICK_STEP * (1 if peak <= 5 else 2))
    ticks, labels = two_hour_ticks([*(stamp for stamp, _ in readings), stop])
    labels = [f"{label}\n{tick.astimezone(ZONE):%d-%m}" if label == "00:00" else label
              for tick, label in zip(ticks, labels)]
    axes.set(xlim=(start, stop), ylim=ylim, yticks=yticks)
    axes.set_xticks(ticks, labels)
    # The repeated autumn hour is half a tick step away, too close for two centered labels.
    for previous, current, label in zip(ticks, ticks[1:], axes.get_xticklabels()[1:]):
        if current - previous == timedelta(hours=1):
            label.set_horizontalalignment("left")


def _appendix_page(report: MonthlyEVReport, title: str, page_number: int, page_count: int,
                   sessions: tuple[EVSession, ...]) -> Figure:
    page = _page(title, page_number, page_count, heading="Bijlage · Detectiecontrole")
    _text(page, LEFT, 99, "Gemeten huisverbruik in kW per 5 minuten · laden = minstens 2 uur onafgebroken boven de grens",
          size=9, color=MUTED)
    for x, height, color, label in [
        (LEFT, 8, COLORS["primary"], "Totaal huisverbruik"),
        (LEFT + 128, 8, COLORS["accent"], "Gedetecteerd laden"),
        (LEFT + 255, 1.5, COLORS["muted"], f"Detectiegrens {_number(DETECTION_THRESHOLD_KW, 3)} kW"),
    ]:
        _rect(page, x, 124 - height / 2, 8, height, color)
        _text(page, x + 13, 119, label, size=9, color=MUTED)
    for index, session in enumerate(sessions):
        _session_chart(page, report, session, 146 + index * 158)
    return page


def render_monthly_ev_pdf(report: MonthlyEVReport) -> bytes:
    title = f"EV-laden · {MONTHS[report.month.month - 1]} {report.month.year}"
    rows = tuple(zip(report.sessions, report.session_amounts_incl_vat))
    table_pages = ceil(len(rows) / TABLE_ROWS)
    page_count = 1 + table_pages + ceil(len(rows) / APPENDIX_ROWS)

    def pages():
        yield _overview(report, title, page_count)
        for start in range(0, len(rows), TABLE_ROWS):
            chunk = rows[start:start + TABLE_ROWS]
            yield _table_page(report, title, 2 + start // TABLE_ROWS, page_count, chunk,
                              last=start + len(chunk) == len(rows))
        for start in range(0, len(rows), APPENDIX_ROWS):
            yield _appendix_page(report, title, 2 + table_pages + start // APPENDIX_ROWS, page_count,
                                 report.sessions[start:start + APPENDIX_ROWS])

    return render_pdf(pages, title=title)
