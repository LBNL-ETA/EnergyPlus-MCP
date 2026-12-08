"""Regression tests for small bugs found while reviewing modeler workflows.

Each test fails on the code before the fix:
- People's zone field was read under its pre-9.6 name, so inspect showed
  "Unknown" and target="zone:..." edits matched nothing.
- Schedule:Day:List minutes were read as Minutes_Per_Item (eppy is
  case-sensitive), so the IDF value was ignored.
- annual=True (the default) with design_day=True passed both flags and
  EnergyPlus exited with code 108 and no .err file.
- One zone with an autocalculated Volume emptied the geometry zone list,
  and the total floor area was 0 when Floor_Area was autocalculated.
- Time-series date filters compared "M-D" text, so "10-1" < "2-1".
- Schedule bounds passed as minimum/maximum were ignored.
"""

from __future__ import annotations

import sqlite3

import pytest

from energyplus_mcp_server.utils import energyplus_process
from energyplus_mcp_server.utils.geometry_utils import (
    extract_building_geometry,
    get_brief_summary,
    polygon_area,
)
from energyplus_mcp_server.utils.people_utils import _zone_reference
from energyplus_mcp_server.utils.schedule_graph import ScheduleEditor, ScheduleGraph
from energyplus_mcp_server.utils.sqlite_query import SQLiteQueryManager, _month_day_key



class Record:
    """Minimal eppy-shaped object: named fields plus a fieldnames list."""

    def __init__(self, **fields):
        object.__setattr__(self, "fieldnames", list(fields))
        for name, value in fields.items():
            object.__setattr__(self, name, value)

    def __setattr__(self, name, value):
        if name != "fieldnames" and name not in self.fieldnames:
            self.fieldnames.append(name)
        object.__setattr__(self, name, value)


class FakeIDF:
    def __init__(self, **objects):
        self.idfobjects = objects


# --- People zone field -------------------------------------------------------

def test_people_zone_reference_reads_current_field_name():
    people = Record(Name="P1", Zone_or_ZoneList_or_Space_or_SpaceList_Name="SPACE1-1")
    assert _zone_reference(people) == "SPACE1-1"


def test_people_zone_reference_falls_back_to_old_field_name():
    people = Record(Name="P1", Zone_or_ZoneList_Name="OLD ZONE")
    assert _zone_reference(people) == "OLD ZONE"


# --- Run mode ------------------------------------------------------------------

def test_design_day_run_does_not_also_pass_annual(tmp_path):
    idf = tmp_path / "m.idf"
    idf.write_text("Version,26.1;\n")
    command = energyplus_process.build_command(
        "energyplus", str(idf), str(tmp_path), annual=True, design_day=True,
    )
    assert "--design-day" in command
    assert "--annual" not in command


def test_annual_run_still_passes_annual(tmp_path):
    idf = tmp_path / "m.idf"
    idf.write_text("Version,26.1;\n")
    command = energyplus_process.build_command("energyplus", str(idf), str(tmp_path), annual=True)
    assert "--annual" in command and "--design-day" not in command


# --- Geometry --------------------------------------------------------------------

class Surface:
    """eppy-shaped surface: fieldnames/fieldvalues plus named attributes."""

    def __init__(self, name, surface_type, zone, vertices):
        self.Name = name
        self.Surface_Type = surface_type
        self.Construction_Name = "C"
        self.Zone_Name = zone
        self.Outside_Boundary_Condition = "Outdoors"
        self.fieldnames = ["key", "Name", "Surface_Type", "Number_of_Vertices"]
        self.fieldvalues = ["BuildingSurface:Detailed", name, surface_type, len(vertices)]
        for index, (x, y, z) in enumerate(vertices, start=1):
            self.fieldnames += [f"Vertex_{index}_Xcoordinate", f"Vertex_{index}_Ycoordinate", f"Vertex_{index}_Zcoordinate"]
            self.fieldvalues += [x, y, z]


def _floor(name, zone, width, depth):
    return Surface(name, "Floor", zone, [(width, 0, 0), (0, 0, 0), (0, depth, 0), (width, depth, 0)])


def test_autocalculated_zone_fields_keep_every_zone_and_area():
    idf = FakeIDF(
        ZONE=[
            Record(Name="Z1", Volume="autocalculate", Floor_Area="autocalculate", Multiplier=1),
            Record(Name="Z2", Volume="", Floor_Area="", Multiplier=2),
            Record(Name="Z3", Volume=60, Floor_Area=20, Multiplier=""),
        ],
        **{"BUILDINGSURFACE:DETAILED": [_floor("F1", "Z1", 10, 5), _floor("F2", "Z2", 4, 3)]},
    )
    geometry = extract_building_geometry(idf)
    assert [zone["name"] for zone in geometry["zones"]] == ["Z1", "Z2", "Z3"]

    summary = get_brief_summary(geometry)
    assert summary["counts"]["zones"] == 3
    # Z1 from surfaces (50), Z2 from surfaces times multiplier (12 x 2), Z3 from its field (20).
    assert summary["totals"]["floor_area_m2"] == pytest.approx(94.0)
    assert summary["totals"]["floor_area_from_surfaces"] is True


def test_polygon_area_handles_tilted_surfaces():
    assert polygon_area([(0, 0, 0), (2, 0, 0), (2, 0, 3), (0, 0, 3)]) == pytest.approx(6.0)


# --- Time-series date filter -------------------------------------------------------

def test_month_day_key_accepts_iso_and_month_day():
    assert _month_day_key("2018-07-15") == 715
    assert _month_day_key("10-01") == 1001
    with pytest.raises(ValueError):
        _month_day_key("July 15")


def test_time_series_date_filter_orders_months_numerically(tmp_path):
    db = tmp_path / "eplusout.sql"
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE Time (TimeIndex INTEGER, Year INTEGER, Month INTEGER, Day INTEGER, Hour INTEGER,
                           Minute INTEGER, DayType TEXT, SimulationDays INTEGER, Interval INTEGER,
                           Dst INTEGER, IntervalType INTEGER, EnvironmentPeriodIndex INTEGER, WarmupFlag INTEGER);
        CREATE TABLE ReportData (ReportDataIndex INTEGER, TimeIndex INTEGER,
                                 ReportDataDictionaryIndex INTEGER, Value REAL);
        CREATE TABLE ReportDataDictionary (ReportDataDictionaryIndex INTEGER, IsMeter INTEGER, Type TEXT,
                                           IndexGroup TEXT, TimestepType TEXT, KeyValue TEXT, Name TEXT,
                                           ReportingFrequency TEXT, ScheduleName TEXT, Units TEXT);
        """
    )
    days = [(2, 1), (9, 30), (10, 1), (12, 31)]
    for index, (month, day) in enumerate(days, start=1):
        conn.execute("INSERT INTO Time VALUES (?,2018,?,?,24,0,'Monday',?,60,0,1,1,0)", (index, month, day, index))
        conn.execute("INSERT INTO ReportData VALUES (?,?,1,?)", (index, index, float(index)))
    conn.commit()
    conn.close()

    query = SQLiteQueryManager(str(db))
    frame = query.get_time_series(variable_id=1, start_date="2018-02-01", end_date="2018-09-30")
    assert list(zip(frame["Month"], frame["Day"])) == [(2, 1), (9, 30)]


# --- Schedule bounds ---------------------------------------------------------------

def test_schedule_bounds_accept_minimum_and_maximum_keys(tmp_path):
    source = tmp_path / "source.idf"
    source.write_text("unchanged input")
    idf = FakeIDF(
        **{
            "Schedule:Constant": [Record(Name="Setpoint", Schedule_Type_Limits_Name="", Hourly_Value=24.0)],
            "Lights": [Record(Name="Lights", Schedule_Name="Setpoint")],
        }
    )
    reference = next(item.public() for item in ScheduleGraph(idf).consumers.values())
    editor = ScheduleEditor(idf_loader=lambda _path: idf)

    result = editor.edit(
        str(source), [reference], "delta", 5.0, bounds={"minimum": 15.0, "maximum": 26.0}, mode="dry_run",
    )
    assert result["success"] is False
    assert "above upper bound" in result["skipped"][0]["reason"]
