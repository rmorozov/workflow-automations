"""Behavior of team-capacity-calendar: library rows, estimates and filling a config copy."""

import datetime as dt
import logging
import subprocess
import sys

import openpyxl
import pandas as pd
import pytest

from workflow_automations import team_capacity as tc
from workflow_automations import team_capacity_calendar as cal

D = dt.date


def rows_by_day(country, year, **kwargs):
    rows = cal.library_rows(cal.parse_country(country), year, **kwargs)
    return {row["date"]: row for row in rows}


def weekday_hours(rows):
    return {r["date"]: r["hours"] for r in rows if r["date"].weekday() < 5}


@pytest.fixture
def config(tmp_path):
    """The starter config with a Russia row (7-hour days) in the countries sheet."""
    book = {name: tc.excel_dates(frame) for name, frame in tc.template_book().items()}
    russia = pd.DataFrame([{"country": "Russia", "workdays": "Mon-Fri", "hours_per_day": 7}])
    book["countries"] = pd.concat([book["countries"], russia], ignore_index=True)
    path = tmp_path / "config.xlsx"
    tc.write_book(book, path)
    return path


def edit(path, change):
    book = openpyxl.load_workbook(path)
    change(book)
    book.save(path)


def calendar_rows(path):
    return list(openpyxl.load_workbook(path)["calendar"].iter_rows(min_row=2, values_only=True))


def fill(config, output, *args):
    return cal.main(["--config", str(config), "--output", str(output), *args])


def test_uae_2026_equals_the_template_on_working_days():
    # A failure after a library update means a UAE date changed: check the template too.
    template = [row for row in tc.uae_calendar_rows() if row["date"].year == 2026]
    library = cal.library_rows(cal.parse_country("UAE"), 2026)
    assert weekday_hours(library) == weekday_hours(template)
    assert {row["country"] for row in library} == {"UAE"}


def test_ramadan_rows_take_the_sheets_country_name():
    rows = rows_by_day("Emirates=AE", 2026)
    assert rows[D(2026, 2, 19)]["hours"] == 6
    assert {row["country"] for row in rows.values()} == {"Emirates"}


def test_unknown_ramadan_dates_are_reported(caplog):
    rows_by_day("UAE", 2030)
    assert "Ramadan's shorter days are not known" in caplog.text


def test_moved_days_off_and_working_saturday():
    rows = rows_by_day("Russia=RU", 2027, hours=7)
    assert rows[D(2027, 2, 22)]["hours"] == 0
    assert rows[D(2027, 2, 20)]["hours"] == 7
    assert {day.year for day in rows} == {2027}


def test_working_weekends_of_other_years_are_left_out():
    assert {day.year for day in rows_by_day("China=CN", 2026)} == {2026}


def test_estimated_dates_are_marked_in_status():
    rows = rows_by_day("UAE", 2030)
    estimated = [row for row in rows.values() if row["status"].startswith("estimated; holidays ")]
    assert estimated and not any("estimated" in row["name"] for row in rows.values())
    assert rows[D(2030, 12, 2)]["status"].startswith("holidays ")


def test_region_adds_its_holidays_and_is_suggested_without_one(caplog):
    caplog.set_level(logging.INFO, "team_capacity_calendar")
    epiphany = D(2026, 1, 6)
    assert epiphany not in rows_by_day("Germany=DE", 2026)
    assert "regional holidays are not included" in caplog.text
    assert epiphany in rows_by_day("Bavaria=DE-BY", 2026)


def test_a_different_weekend_is_reported(caplog):
    rows_by_day("SA", 2026)
    assert "weekend is Fri, Sat" in caplog.text
    caplog.clear()
    rows_by_day("SA", 2026, workdays=tc.parse_workdays("Sun-Thu"))
    assert "weekend" not in caplog.text


@pytest.mark.parametrize("suffix", ["csv", "xlsx"])
def test_output_loads_as_a_calendar(tmp_path, suffix):
    output = tmp_path / f"calendar.{suffix}"
    args = ["--country", "UAE", "--country", "Russia=RU", "--years", "2026", "2027"]
    assert cal.main([*args, "--output", str(output)]) == 0
    errors = tc.Errors()
    result = tc.read_calendar(
        tc.read_table(output, "calendar"), dict.fromkeys(["UAE", "Russia"]), errors
    )
    assert errors.messages == []
    assert result[("Russia", D(2027, 2, 20))] == 8
    assert result[("UAE", D(2026, 2, 19))] == 6
    assert cal.main([*args, "--output", str(output)]) == 1  # no --overwrite
    assert cal.main([*args, "--output", str(output), "--overwrite"]) == 0


def test_config_copy_gains_the_missing_country_year(tmp_path, config):
    before = config.read_bytes()
    kept = calendar_rows(config)
    output = tmp_path / "filled.xlsx"
    assert fill(config, output, "--country", "Russia=RU", "--years", "2027") == 0
    assert config.read_bytes() == before
    assert calendar_rows(output)[: len(kept)] == kept
    loaded = tc.read_config(tc.read_book(output, "config"), set())
    assert loaded.calendar[("Russia", D(2027, 2, 20))] == 7  # the country's own hours
    assert loaded.calendar[("Russia", D(2027, 2, 22))] == 0
    assert loaded.calendar[("UAE", D(2027, 12, 2))] == 0


def test_hand_edited_year_is_kept_and_differences_are_reported(tmp_path, config, caplog):
    def move_national_day(book):
        for row in book["calendar"].iter_rows(min_row=2):
            if row[1].value == dt.datetime(2026, 12, 2):
                row[1].value = dt.datetime(2026, 12, 4)

    edit(config, move_national_day)
    kept = calendar_rows(config)
    output = tmp_path / "filled.xlsx"
    assert fill(config, output, "--country", "UAE", "--years", "2026", "2030") == 0
    after = calendar_rows(output)
    assert after[: len(kept)] == kept
    assert {row[1].year for row in after[len(kept) :]} == {2030}
    reported = [r.getMessage() for r in caplog.records if ": sheet " in r.getMessage()]
    assert reported == [
        "UAE 2026-12-02: sheet 8 h, library 0 h (National Day)",
        "UAE 2026-12-04: sheet 0 h, library 8 h",
    ]


def test_columns_are_matched_by_name_and_blank_rows_skipped(tmp_path, config):
    def rebuild(book):
        del book["calendar"]
        sheet = book.create_sheet("Calendar")
        sheet.append(["Hours", "note", "Date", "Country"])
        sheet.append([0, "mine", dt.datetime(2026, 1, 1), "UAE"])
        sheet.cell(9, 1).number_format = "0.00"  # formatted but empty

    edit(config, rebuild)
    output = tmp_path / "filled.xlsx"
    assert fill(config, output, "--country", "Russia=RU", "--years", "2026") == 0
    sheet = openpyxl.load_workbook(output)["Calendar"]
    assert [c.value for c in sheet[1]] == ["Hours", "note", "Date", "Country", "name", "status"]
    assert [c.value for c in sheet[3]][:4] == [0, None, dt.datetime(2026, 1, 1), "Russia"]


def test_config_without_a_calendar_sheet(tmp_path, config):
    edit(config, lambda book: book.remove(book["calendar"]))
    output = tmp_path / "filled.xlsx"
    assert fill(config, output, "--country", "UAE", "--years", "2026") == 0
    loaded = tc.read_config(tc.read_book(output, "config"), set())
    assert loaded.calendar[("UAE", D(2026, 1, 1))] == 0


def test_formulas_in_config_sheets_are_refused(tmp_path, config, caplog):
    edit(config, lambda book: book["role_groups"].__setitem__("C2", "=1/2"))
    output = tmp_path / "filled.xlsx"
    assert fill(config, output, "--country", "Russia=RU", "--years", "2027") == 1
    assert "role_groups has formulas" in caplog.text
    assert not output.exists()


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--country", "Nowhere=XX", "--years", "2027", "--output", "o.csv"], "XX not available"),
        (["--country", "NYSE", "--years", "2027", "--output", "o.csv"], "NYSE not available"),
        (["--country", "DE-ZZ", "--years", "2027", "--output", "o.csv"], "subdivision"),
        (["--country", "UAE", "--years", "1900", "--output", "o.csv"], "no holidays for 1900"),
        (["--country", "UAE", "--years", "2027", "--output", "o.txt"], ".xlsx or .csv"),
        (
            ["--country", "UAE", "--country", "UAE=AE", "--years", "2027", "--output", "o.csv"],
            "mor",
        ),
        (
            ["--country", "FR", "--years", "2027", "--config", "C", "--output", "o.xlsx"],
            "FR: not in",
        ),
        (["--country", "UAE", "--years", "2027", "--config", "C", "--output", "C"], "write a copy"),
        (["--country", "UAE", "--years", "2027", "--config", "C", "--output", "o.csv"], "be .xlsx"),
    ],
)
def test_invalid_input_writes_nothing(tmp_path, monkeypatch, config, caplog, args, message):
    monkeypatch.chdir(tmp_path)
    before = config.read_bytes()
    assert cal.main([str(config) if arg == "C" else arg for arg in args]) == 1
    assert message in caplog.text
    assert [path.name for path in tmp_path.iterdir()] == ["config.xlsx"]
    assert config.read_bytes() == before


def test_a_capacity_run_does_not_need_the_library(tmp_path, config):
    roster = tmp_path / "roster.xlsx"
    pd.DataFrame(
        [{"email": "a@example.com", "classified_title": "developer", "area_path": "P\\A"}]
    ).to_excel(roster, index=False)
    code = (
        "import sys; sys.modules['holidays'] = None\n"
        "from workflow_automations.team_capacity import main\n"
        "raise SystemExit(main(sys.argv[1:]))"
    )
    args = ["--roster", roster, "--config", config, "--start-month", "2026-11"]
    args += ["--months", "1", "--output", tmp_path / "out.xlsx"]
    subprocess.run([sys.executable, "-c", code, *map(str, args)], check=True)


def test_missing_library_is_a_clear_error(tmp_path, monkeypatch, caplog):
    monkeypatch.setitem(sys.modules, "holidays", None)
    output = tmp_path / "o.csv"
    assert cal.main(["--country", "UAE", "--years", "2027", "--output", str(output)]) == 1
    assert "install the team-capacity extra" in caplog.text
