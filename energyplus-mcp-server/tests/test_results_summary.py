"""results_summary and compare_runs read building-level results from EnergyPlus SQLite output.

The fixtures hold the tabular rows these actions read (TabularData joined to
Strings) from two EnergyPlus 26.1 annual runs of 5ZoneAirCooled: the sample as
shipped, and a version with better envelope and lighting. The ``units_*``
fixtures are one EnergyPlus 26.2 run written in each table unit style;
``units_si`` keeps every table of the two reports, so tests also see the
tables results_summary does not read.
"""

import asyncio
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from energyplus_mcp_server.tools import post
from energyplus_mcp_server.utils.results_summary import (
    ABUPS,
    compare_summaries,
    sql_in_directory,
    summarize_rows,
    summarize_sql,
)

FIXTURES = Path(__file__).parent / "fixtures" / "results_summary"
INDEX_COLUMNS = ("ReportName", "ReportForString", "TableName", "RowName", "ColumnName", "Units")


def _fixture(name):
    data = json.loads((FIXTURES / f"5ZoneAirCooled_{name}.json").read_text())
    return [dict(zip(data["columns"], row)) for row in data["rows"]]


def write_sql(path, rows, environments=("RUN PERIOD 1",), errors=()):
    """A SQLite file with the tables results_summary reads, in EnergyPlus's layout."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE Strings (StringIndex INTEGER PRIMARY KEY, StringTypeIndex INTEGER, Value TEXT);
        CREATE TABLE TabularData (
            TabularDataIndex INTEGER PRIMARY KEY, ReportNameIndex INTEGER, ReportForStringIndex INTEGER,
            TableNameIndex INTEGER, RowNameIndex INTEGER, ColumnNameIndex INTEGER, UnitsIndex INTEGER,
            SimulationIndex INTEGER, RowId INTEGER, ColumnId INTEGER, Value TEXT);
        CREATE TABLE EnvironmentPeriods (
            EnvironmentPeriodIndex INTEGER PRIMARY KEY, SimulationIndex INTEGER,
            EnvironmentName TEXT, EnvironmentType INTEGER);
        CREATE TABLE Errors (
            ErrorIndex INTEGER PRIMARY KEY, SimulationIndex INTEGER, ErrorType INTEGER,
            ErrorMessage TEXT, Count INTEGER);
        """
    )
    strings = {}

    def string(value):
        if value not in strings:
            strings[value] = len(strings) + 1
            conn.execute("INSERT INTO Strings VALUES (?, 0, ?)", (strings[value], value))
        return strings[value]

    for row in rows:
        indexes = [string(row[column]) for column in INDEX_COLUMNS]
        conn.execute(
            "INSERT INTO TabularData (ReportNameIndex, ReportForStringIndex, TableNameIndex, RowNameIndex,"
            " ColumnNameIndex, UnitsIndex, SimulationIndex, RowId, ColumnId, Value)"
            " VALUES (?, ?, ?, ?, ?, ?, 1, 0, 0, ?)",
            (*indexes, row["Value"]),
        )
    for number, name in enumerate(environments, start=1):
        conn.execute("INSERT INTO EnvironmentPeriods VALUES (?, 1, ?, 3)", (number, name))
    for error_type in errors:
        conn.execute("INSERT INTO Errors (SimulationIndex, ErrorType, ErrorMessage, Count) VALUES (1, ?, 'x', 1)",
                     (error_type,))
    conn.commit()
    conn.close()
    return path


@pytest.fixture
def runs(tmp_path):
    baseline = write_sql(tmp_path / "baseline" / "eplusout.sql", _fixture("baseline"), errors=(0, 0, 0))
    improved = write_sql(tmp_path / "improved" / "eplusout.sql", _fixture("improved"), errors=(0,))
    return baseline, improved


# -- one run -----------------------------------------------------------------------------------


def test_summary_reads_energy_area_unmet_hours_and_peaks(runs):
    summary = summarize_sql(runs[0])

    assert summary["available"] is True
    assert summary["floor_area_m2"]["total"] == pytest.approx(927.20)
    assert summary["energy"]["site_gj"] == pytest.approx(205.44)
    assert summary["energy"]["source_gj"] == pytest.approx(545.70)
    assert summary["energy"]["site_eui_mj_m2"] == pytest.approx(221.57)
    assert summary["energy"]["site_kwh"] == pytest.approx(205.44 * 1000 / 3.6, rel=1e-3)
    assert summary["unmet_hours"]["occupied_heating"] == pytest.approx(1.0)
    assert summary["unmet_hours"]["occupied_cooling"] == pytest.approx(312.5)
    assert summary["peak_demand"]["Electricity"]["w"] == pytest.approx(17470.31)
    assert "14:15" in summary["peak_demand"]["Electricity"]["time"]
    assert summary["environments"] == ["RUN PERIOD 1"]
    assert summary["errors"] == {"warnings": 3, "severe": 0, "fatal": 0}


def test_summary_lists_only_end_uses_that_used_energy(runs):
    summary = summarize_sql(runs[0])

    assert summary["end_uses_gj"]
    assert all(value for value in summary["end_uses_gj"].values())
    assert sum(summary["fuel_totals_gj"].values()) == pytest.approx(summary["energy"]["site_gj"], rel=0.01)


def test_summary_notes_unmet_hours_over_300(runs):
    notes = summarize_sql(runs[0]).get("notes", [])

    assert any("312.5" in note for note in notes)
    assert "notes" not in summarize_sql(runs[1])


def test_design_day_only_run_says_why_there_is_nothing_to_summarize(tmp_path):
    sql = write_sql(tmp_path / "dd" / "eplusout.sql", [], environments=("CHICAGO ANN HTG 99% CONDNS DB",))

    summary = summarize_sql(sql)

    assert summary["available"] is False
    assert any("design days" in note for note in summary["notes"])


def test_severe_errors_are_flagged(tmp_path):
    sql = write_sql(tmp_path / "bad" / "eplusout.sql", _fixture("improved"), errors=(1,))

    summary = summarize_sql(sql)

    assert summary["errors"]["severe"] == 1
    assert any("severe" in note for note in summary["notes"])


def test_summary_of_empty_rows_is_unavailable():
    assert summarize_rows([])["available"] is False


STYLES = ("kwh", "ip", "ip_except_electricity")


def _styled(tmp_path, style):
    return summarize_sql(write_sql(tmp_path / style / "eplusout.sql", _fixture(f"units_{style}")))


def test_default_style_run_has_no_notes(tmp_path):
    assert "notes" not in _styled(tmp_path, "si")


@pytest.mark.parametrize("style", STYLES)
def test_summary_is_in_si_whatever_the_table_style(tmp_path, style):
    si, other = _styled(tmp_path, "si"), _styled(tmp_path, style)

    assert si["energy"]["site_gj"] == pytest.approx(225.10)
    energy = dict(si["energy"])
    if style == "ip_except_electricity":
        assert other["energy"]["net_site_gj"] is None
        assert any("Net site energy" in note for note in other["notes"])
        energy.pop("net_site_gj")
    assert {key: other["energy"][key] for key in energy} == pytest.approx(energy, rel=3e-4)
    for section in ("floor_area_m2", "fuel_totals_gj"):
        assert other[section] == pytest.approx(si[section], rel=3e-4), section
    assert set(other["end_uses_gj"]) == set(si["end_uses_gj"])
    assert set(other["peak_demand"]) == set(si["peak_demand"])
    for end_use, fuels in si["end_uses_gj"].items():
        assert other["end_uses_gj"][end_use] == pytest.approx(fuels, rel=3e-4, abs=0.01), end_use
    for fuel, peak in si["peak_demand"].items():
        assert other["peak_demand"][fuel]["w"] == pytest.approx(peak["w"], rel=3e-4), fuel
    if style != "ip_except_electricity":
        assert "notes" not in other


def _with_therms(rows):
    for row in rows:
        if row["Units"] == "GJ":
            row["Units"] = "therm"
    return rows


def test_unrecognized_units_are_flagged(tmp_path):
    summary = summarize_sql(write_sql(tmp_path / "therm" / "eplusout.sql", _with_therms(_fixture("units_si"))))

    assert summary["unrecognized_units"] == ["therm"]
    assert summary["energy"]["site_gj"] is None
    assert any("therm" in note for note in summary["notes"])


def test_end_uses_that_round_to_zero_are_left_out():
    rows = [(ABUPS, "End Uses", "Exterior Lighting", "Electricity", "kWh", "1.00")]

    assert summarize_rows(rows)["end_uses_gj"] == {}


def test_water_in_gallons_is_reported_in_m3():
    rows = [(ABUPS, "End Uses", "Total End Uses", "Water", "gal", "264.17")]

    assert summarize_rows(rows)["water_m3"] == pytest.approx(1.0, rel=1e-4)


# -- comparison --------------------------------------------------------------------------------


def test_compare_reports_deltas_against_the_baseline(runs):
    comparison = compare_summaries([("baseline", summarize_sql(runs[0])), ("improved", summarize_sql(runs[1]))])

    site = comparison["metrics"]["site_energy_gj"]
    assert comparison["baseline"] == "baseline"
    assert site["values"] == {"baseline": pytest.approx(205.44), "improved": pytest.approx(177.40)}
    assert site["vs_baseline"]["improved"]["delta"] == pytest.approx(-28.04)
    assert site["vs_baseline"]["improved"]["percent"] == pytest.approx(-13.6)
    cooling = comparison["metrics"]["unmet_hours_occupied_cooling"]
    assert cooling["vs_baseline"]["improved"]["delta"] == pytest.approx(80.75 - 312.5)
    assert "warnings" not in comparison


def test_end_use_changes_put_the_largest_first(runs):
    comparison = compare_summaries([("baseline", summarize_sql(runs[0])), ("improved", summarize_sql(runs[1]))])

    changes = comparison["end_use_changes_gj"]
    deltas = [abs(change["vs_baseline"]["improved"]["delta"]) for change in changes]
    assert changes and deltas == sorted(deltas, reverse=True)


def test_compare_warns_when_runs_are_not_like_for_like(tmp_path, runs):
    rows = _fixture("improved")
    for row in rows:
        if row["TableName"] == "Building Area" and row["RowName"] == "Total Building Area":
            row["Value"] = "800.00"
    other = write_sql(tmp_path / "other" / "eplusout.sql", rows, environments=("RUN PERIOD 2",), errors=(1,))

    warnings = compare_summaries([("baseline", summarize_sql(runs[0])), ("other", summarize_sql(other))])["warnings"]

    text = " ".join(warnings)
    assert "area" in text and "environment" in text.lower() and "severe" in text


def test_compare_sees_no_change_between_table_styles_of_one_run(tmp_path):
    comparison = compare_summaries([(style, _styled(tmp_path, style)) for style in ("si", *STYLES)])

    for style in STYLES:
        assert comparison["metrics"]["site_energy_gj"]["vs_baseline"][style]["percent"] == 0, style
        assert comparison["fuel_totals_gj"]["Electricity"]["vs_baseline"][style]["percent"] == 0, style
    assert comparison["end_use_changes_gj"] == []
    assert "warnings" not in comparison


def test_compare_allows_for_rounding_of_converted_areas():
    def area(value):
        return {"available": True, "floor_area_m2": {"total": value}}

    assert "warnings" not in compare_summaries([("si", area(50.01)), ("ip", area(50.0))])
    assert "warnings" in compare_summaries([("a", area(100000.0)), ("b", area(100009.0))])


def test_compare_warns_about_unrecognized_units(tmp_path):
    therm = summarize_sql(write_sql(tmp_path / "therm" / "eplusout.sql", _with_therms(_fixture("units_si"))))

    warnings = compare_summaries([("si", _styled(tmp_path, "si")), ("therm", therm)])["warnings"]

    assert any("therm" in warning for warning in warnings)


def test_compare_needs_two_runs_unique_labels_and_a_valid_baseline(runs):
    one = summarize_sql(runs[0])
    with pytest.raises(ValueError):
        compare_summaries([("a", one)])
    with pytest.raises(ValueError):
        compare_summaries([("a", one), ("a", one)])
    with pytest.raises(ValueError):
        compare_summaries([("a", one), ("b", one)], baseline_index=2)


def test_baseline_index_picks_another_run(runs):
    comparison = compare_summaries(
        [("baseline", summarize_sql(runs[0])), ("improved", summarize_sql(runs[1]))], baseline_index=1
    )

    assert comparison["baseline"] == "improved"
    delta = comparison["metrics"]["site_energy_gj"]["vs_baseline"]["baseline"]["delta"]
    assert delta == pytest.approx(28.04)


# -- finding the SQLite file -------------------------------------------------------------------


def test_sql_in_directory_prefers_eplusout_then_a_single_sql(tmp_path):
    folder = tmp_path / "run"
    folder.mkdir()
    with pytest.raises(FileNotFoundError):
        sql_in_directory(folder)
    (folder / "in.sql").write_bytes(b"")
    assert sql_in_directory(folder).name == "in.sql"
    (folder / "other.sql").write_bytes(b"")
    with pytest.raises(ValueError):
        sql_in_directory(folder)
    (folder / "eplusout.sql").write_bytes(b"")
    assert sql_in_directory(folder).name == "eplusout.sql"


# -- the post_processing tool ------------------------------------------------------------------


def _tool():
    class Registry:
        def tool(self):
            def capture(function):
                self.call = function
                return function
            return capture

    registry = Registry()
    config = SimpleNamespace(transport=SimpleNamespace(transport="stdio"))
    post.register(registry, SimpleNamespace(), config)
    return registry.call


def test_tool_summarizes_a_run_folder_and_compares_runs(runs):
    call = _tool()

    summary = json.loads(asyncio.run(call(action="results_summary", output_directory=str(runs[0].parent))))
    comparison = json.loads(asyncio.run(call(action="compare_runs", sql_paths=[str(p) for p in runs])))

    assert summary["energy"]["site_gj"] == pytest.approx(205.44)
    assert comparison["baseline"] == "baseline"
    assert comparison["runs"] == ["baseline", "improved"]


def test_tool_reports_bad_input_without_raising(runs, tmp_path):
    call = _tool()

    assert "sql_paths" in asyncio.run(call(action="compare_runs", sql_paths=[str(runs[0])]))
    assert "labels" in asyncio.run(call(action="compare_runs", sql_paths=[str(p) for p in runs], labels=["a"]))
    missing = json.loads(asyncio.run(call(action="results_summary", sql_path=str(tmp_path / "none.sql"))))
    assert missing["success"] is False


def test_capabilities_list_the_new_actions():
    names = {action["name"] for action in json.loads(asyncio.run(_tool()(action="capabilities")))["actions"]}

    assert {"results_summary", "compare_runs"} <= names
