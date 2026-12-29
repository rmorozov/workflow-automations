"""Fill team-capacity's calendar sheet with public holidays from the holidays library.

Writes a calendar file for ``team-capacity --calendar``, or a copy of a config workbook
with the missing country years added. Capacity runs read only the sheet, so a library
update never changes a forecast. Ramadan's shorter days are not in the library: the
UAE's come from ``team_capacity``.
"""

from __future__ import annotations

import argparse
import datetime as dt
import logging
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import openpyxl
import pandas as pd

from workflow_automations import team_capacity as tc
from workflow_automations.ado_common.excel import publish_all

logger = logging.getLogger("team_capacity_calendar")

CALENDAR_COLUMNS = ("country", "date", "hours", "name", "status")
# Everyday names that are not ISO codes.
CODE_ALIASES = {"UAE": "AE", "UK": "GB"}
MON_FRI = frozenset(range(5))

Row = dict[str, Any]


@dataclass(frozen=True)
class CountrySpec:
    """A country as the sheet names it, and its library code and region."""

    name: str
    code: str
    region: str | None


def parse_country(text: str) -> CountrySpec:
    """``UAE``, ``Russia=RU`` or ``Bavaria=DE-BY``."""
    name, sep, code = (part.strip() for part in text.partition("="))
    code = code if sep else name
    if not name or not code:
        raise argparse.ArgumentTypeError(f"'{text}' is not CODE or NAME=CODE")
    country, _, region = code.partition("-")
    country = country.upper()
    return CountrySpec(name, CODE_ALIASES.get(country, country), region or None)


def _load(spec: CountrySpec, year: int) -> Any:
    try:
        import holidays
    except ImportError as exc:
        raise tc.CapacityError(
            "The holidays package is not installed; install the team-capacity extra"
        ) from exc
    try:
        if spec.code not in holidays.list_supported_countries():  # NYSE and ECB are markets
            raise NotImplementedError(f"Country {spec.code} not available")
        return holidays.country_holidays(
            spec.code, subdiv=spec.region, years=year, language="en_US"
        )
    except NotImplementedError as exc:
        raise tc.CapacityError(
            f"--country {spec.name}: {exc}; give an ISO code, as in NAME=RU or NAME=DE-BY"
        ) from exc


def library_rows(
    spec: CountrySpec, year: int, hours: float = 8.0, workdays: frozenset[int] = MON_FRI
) -> list[Row]:
    """One country year as ``calendar`` sheet rows: holidays at 0 hours, weekend days
    worked instead of a moved day off at ``hours``, and the UAE's Ramadan days."""
    from importlib.metadata import version

    found = _load(spec, year)
    source = f"holidays {version('holidays')}"
    rows: dict[dt.date, Row] = {}

    def add(day: dt.date, day_hours: float, name: str, status: str) -> None:
        rows[day] = dict(
            zip(CALENDAR_COLUMNS, (spec.name, day, day_hours, name, status), strict=True)
        )

    for day in found.weekend_workdays:
        if day.year == year:  # the library lists some of these for every year
            add(day, hours, "Working day (moved)", source)
    for day, name in found.items():
        if day.year == year:
            clean = name.replace(" (estimated)", "").replace("(observed, estimated)", "(observed)")
            add(day, 0.0, clean, source if clean == name else f"estimated; {source}")
    if not rows:
        raise tc.CapacityError(f"--country {spec.name}: the library has no holidays for {year}")

    if found.country == "AE":
        ramadan = tc.uae_ramadan_rows(year, set(rows))
        for row in ramadan:
            rows[row["date"]] = {**row, "country": spec.name}
        if not ramadan:
            logger.warning(
                "%s %d: Ramadan's shorter days are not known; add them by hand", spec.name, year
            )
    if found.subdivisions and not spec.region:
        logger.info(
            "%s %d: regional holidays are not included; regions: %s",
            spec.name,
            year,
            ", ".join(found.subdivisions),
        )
    if frozenset(range(7)) - found.weekend != workdays:
        weekend = ", ".join(tc.WEEKDAYS[day].title() for day in sorted(found.weekend))
        logger.warning(
            "%s %d: the library's weekend is %s; check workdays in the countries sheet",
            spec.name,
            year,
            weekend,
        )
    return [rows[day] for day in sorted(rows)]


def differences(
    rows: Sequence[Row], present: dict[dt.date, float], country: tc.Country
) -> list[str]:
    """Days whose hours in the sheet are not the library's, as text."""

    def usual(day: dt.date) -> float:
        return country.hours if day.weekday() in country.workdays else 0.0

    library = {row["date"]: row for row in rows}
    result = []
    for day in sorted({*library, *present}):
        ours = present.get(day, usual(day))
        theirs = library[day]["hours"] if day in library else usual(day)
        if ours != theirs:
            name = f" ({library[day]['name']})" if day in library else ""
            result.append(f"{day}: sheet {ours:g} h, library {theirs:g} h{name}")
    return result


def fill_config(
    config: Path, specs: Sequence[CountrySpec], years: Sequence[int]
) -> tuple[openpyxl.Workbook, int]:
    """The config workbook with rows added for country years its calendar lacks.

    A country year that has any row is left as it is, so hand corrections survive;
    where the library differs from it is logged. Returns the workbook and rows added.
    """
    sheets = {
        str(name).strip().lower(): frame for name, frame in tc.read_book(config, "config").items()
    }
    errors = tc.Errors()
    settings = tc.read_settings(sheets.get("settings"), errors)
    countries = tc.read_countries(sheets.get("countries"), settings, errors)
    present = tc.read_calendar(sheets.get("calendar"), countries, errors)
    for spec in specs:
        if spec.name not in countries:
            errors.add(f"--country {spec.name}: not in the countries sheet; add its row first")
    errors.raise_if_any()

    added: list[Row] = []
    for spec in specs:
        country = countries[spec.name]
        for year in years:
            rows = library_rows(spec, year, country.hours, country.workdays)
            kept = {
                d: h for (name, d), h in present.items() if name == spec.name and d.year == year
            }
            if not kept:
                added.extend(rows)
                continue
            logger.info("%s %d: already in the calendar sheet, left unchanged", spec.name, year)
            for text in differences(rows, kept, country):
                logger.warning("%s %s", spec.name, text)

    book = openpyxl.load_workbook(config)
    for sheet in book.worksheets:
        if sheet.title.strip().lower() in tc.CONFIG_SHEETS and any(
            cell.data_type == "f" for row in sheet.iter_rows() for cell in row
        ):
            # openpyxl drops formula results, and team-capacity would read them as blank.
            raise tc.CapacityError(
                f"{config}: sheet {sheet.title} has formulas, whose values a copy would lose; "
                "leave out --config and pass the output with --calendar"
            )
    if added:
        append_rows(book, added)
    return book, len(added)


def append_rows(book: openpyxl.Workbook, rows: Sequence[Row]) -> None:
    """Add rows below the last used row of the calendar sheet, by column name."""
    names = {title.strip().lower(): title for title in book.sheetnames}
    sheet = book[names["calendar"]] if "calendar" in names else book.create_sheet("calendar")
    columns = {
        str(cell.value).strip().lower(): cell.column for cell in sheet[1] if cell.value is not None
    }
    for name in CALENDAR_COLUMNS:
        if name not in columns:
            columns[name] = max(columns.values(), default=0) + 1
            sheet.cell(1, columns[name], name)
    last = max(
        cell.row for line in sheet.iter_rows() for cell in line if cell.value not in (None, "")
    )
    for number, row in enumerate(rows, start=last + 1):
        for name in CALENDAR_COLUMNS:
            cell = sheet.cell(number, columns[name], row[name])
            if name == "date":
                cell.number_format = tc.DATE_FORMAT


def write_calendar(rows: Sequence[Row], path: Path, suffix: str) -> None:
    frame = pd.DataFrame(rows, columns=list(CALENDAR_COLUMNS))
    if suffix == ".csv":
        frame.to_csv(path, index=False, encoding="utf-8")
    else:
        tc.write_book({"calendar": tc.excel_dates(frame)}, path)


def run(args: argparse.Namespace) -> None:
    suffix = args.output.suffix.lower()
    names = [spec.name for spec in args.country]
    repeated = sorted({name for name in names if names.count(name) > 1})
    if repeated:
        raise tc.CapacityError(f"--country {repeated} given more than once")
    years = sorted(set(args.years))
    if args.config:
        if suffix != ".xlsx" or args.config.suffix.lower() != ".xlsx":
            raise tc.CapacityError("--config and its --output must be .xlsx files")
        if args.output.resolve() == args.config.resolve():
            raise tc.CapacityError("--output may not be the config; write a copy")
    elif suffix not in (".xlsx", ".csv"):
        raise tc.CapacityError("--output must be a .xlsx or .csv file")

    if args.config:
        book, count = fill_config(args.config, args.country, years)
        write = book.save
    else:
        rows = [row for spec in args.country for year in years for row in library_rows(spec, year)]
        count = len(rows)

        def write(tmp: Path) -> None:
            write_calendar(rows, tmp, suffix)

    publish_all(
        [(args.output, write)],
        overwrite=args.overwrite,
        exists_error=tc.CapacityError,
        exclusive=True,
    )
    logger.info(
        "Wrote %s: %d calendar rows added; check them against the official announcements",
        args.output,
        count,
    )


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        description=__doc__.splitlines()[0],
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  %(prog)s --country UAE --country Russia=RU --years 2027 --output calendar-2027.csv
  %(prog)s --country Russia=RU --years 2026 2027 --config capacity-config.xlsx \\
      --output capacity-config-ru.xlsx
""",
    )
    root.add_argument(
        "--country",
        type=parse_country,
        action="append",
        required=True,
        metavar="[NAME=]CODE",
        help="ISO country code, with -REGION for regional holidays (DE-BY); NAME is the "
        "country in the countries sheet when it differs, as in Russia=RU; repeatable",
    )
    root.add_argument(
        "--years", type=int, nargs="+", required=True, metavar="YYYY", help="calendar years"
    )
    root.add_argument(
        "--config",
        type=Path,
        help="config workbook to copy to --output with the missing country years added",
    )
    root.add_argument(
        "--output", type=Path, required=True, help="calendar .xlsx or .csv, or the config copy"
    )
    root.add_argument("--overwrite", action="store_true", help="replace an existing output")
    return root


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    logging.basicConfig(format="%(asctime)s - %(levelname)s - %(message)s", stream=sys.stderr)
    logger.setLevel(logging.INFO)
    try:
        run(args)
    except tc.CapacityError as exc:
        logger.error("%s", exc)
        return 1
    except OSError as exc:
        logger.error("Cannot write output: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
