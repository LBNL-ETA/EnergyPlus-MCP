"""Building-level results from an EnergyPlus SQLite file, and run comparison.

``summarize_sql`` reads the few tabular-report tables a modeler looks at first
after a run (site and source energy, EUI, end uses by fuel, unmet hours,
peak demand, errors) and returns them as one small dictionary, instead of
the thousands of rows ``query_sql_tabular`` returns for a whole report.

``compare_summaries`` lines several runs up against a baseline: the same
metrics side by side with absolute and percent differences, plus the end
uses that changed. It is what an ECM, a parametric study or an HVAC swap
needs to report.

Both read only the ``Entire Facility`` tables of
AnnualBuildingUtilityPerformanceSummary and DemandEndUseComponentsSummary,
which EnergyPlus writes for a weather-file run period when the model asks
for them (``Output:Table:SummaryReports`` with ``AllSummary`` or those
reports by name) and ``Output:SQLite`` is on.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

ABUPS = "AnnualBuildingUtilityPerformanceSummary"
DEMAND = "DemandEndUseComponentsSummary"
FACILITY = "Entire Facility"

_TABLES = (
    (ABUPS, "Site and Source Energy"),
    (ABUPS, "Building Area"),
    (ABUPS, "Comfort and Setpoint Not Met Summary"),
    (ABUPS, "End Uses"),
    (DEMAND, "End Uses"),
)

_TABULAR_QUERY = """
SELECT rn.Value, tn.Value, rw.Value, cn.Value, un.Value, td.Value
FROM TabularData td
JOIN Strings rn ON td.ReportNameIndex = rn.StringIndex
JOIN Strings rf ON td.ReportForStringIndex = rf.StringIndex
JOIN Strings tn ON td.TableNameIndex = tn.StringIndex
JOIN Strings rw ON td.RowNameIndex = rw.StringIndex
JOIN Strings cn ON td.ColumnNameIndex = cn.StringIndex
JOIN Strings un ON td.UnitsIndex = un.StringIndex
WHERE rf.Value = ? AND rn.Value IN (?, ?)
"""

GJ_TO_KWH = 1000.0 / 3.6
MJ_PER_M2_TO_KWH_PER_M2 = 1.0 / 3.6

# OutputControl:Table:Style's unit conversion (JtoKWH, InchPound, InchPoundExceptElectricity)
# also sets the units of the SQLite tabular data; the summary reports SI. The IP factors are
# the ones EnergyPlus divides by (OutputReportTabular), so values come back to within its rounding.
_J_PER_KBTU = 1.0 / 0.00000094845
_M2_PER_FT2 = 1.0 / 10.764961
_TO_SI = {
    "kWh": ("GJ", 3.6e-3),
    "kBtu": ("GJ", _J_PER_KBTU / 1.0e9),
    "kWh/m2": ("MJ/m2", 3.6),
    "kBtu/ft2": ("MJ/m2", _J_PER_KBTU / 1.0e6 / _M2_PER_FT2),
    "ft2": ("m2", _M2_PER_FT2),
    "kW": ("W", 1000.0),
    "kBtuh": ("W", 1.0 / 0.00341442),
    "gal": ("m3", 1.0 / 264.172),
    "gal/min": ("m3/s", 1.0 / 15852.0),
}
_SI_UNITS = {"", "GJ", "MJ/m2", "m2", "W", "m3", "m3/s", "Hours"}

# Relative change below which compare_runs calls a metric unchanged.
UNCHANGED_TOLERANCE = 0.001


def _number(text: Any) -> Optional[float]:
    try:
        return float(str(text).strip())
    except (TypeError, ValueError):
        return None


def _round(value: Optional[float], digits: int = 2) -> Optional[float]:
    return None if value is None else round(value, digits)


def _tabular_rows(conn: sqlite3.Connection) -> List[Tuple[str, str, str, str, str, str]]:
    try:
        return [
            tuple(str(cell or "").strip() for cell in row)
            for row in conn.execute(_TABULAR_QUERY, (FACILITY, ABUPS, DEMAND))
        ]
    except sqlite3.DatabaseError:
        return []


def _environments(conn: sqlite3.Connection) -> List[str]:
    try:
        return [str(row[0]) for row in conn.execute(
            "SELECT EnvironmentName FROM EnvironmentPeriods ORDER BY EnvironmentPeriodIndex"
        )]
    except sqlite3.DatabaseError:
        return []


def _error_counts(conn: sqlite3.Connection) -> Optional[Dict[str, int]]:
    """Counts from the Errors table (ErrorType 0 warning, 1 severe, 2 fatal)."""
    try:
        rows = conn.execute("SELECT ErrorType, COUNT(*) FROM Errors GROUP BY ErrorType").fetchall()
    except sqlite3.DatabaseError:
        return None
    names = {0: "warnings", 1: "severe", 2: "fatal"}
    counts = {"warnings": 0, "severe": 0, "fatal": 0}
    for error_type, count in rows:
        name = names.get(int(error_type))
        if name:
            counts[name] += int(count)
    return counts


def summarize_rows(rows: Iterable[Sequence[str]]) -> Dict[str, Any]:
    """Build the summary from (report, table, row, column, units, value) rows."""
    cells: Dict[Tuple[str, str], Dict[Tuple[str, str], Tuple[str, Any]]] = {}
    unrecognized_units = set()
    electricity_kwh = site_kbtu = False
    for report, table, row, column, units, value in rows:
        if (report, table) not in _TABLES:
            continue
        if (report, table, column) == (ABUPS, "End Uses", "Electricity") and units == "kWh":
            electricity_kwh = True
        if (report, table, row) == (ABUPS, "Site and Source Energy", "Net Site Energy") and units == "kBtu":
            site_kbtu = True
        amount = _number(value)
        if units in _TO_SI and amount is not None:
            units, factor = _TO_SI[units]
            value = amount * factor
        elif units not in _SI_UNITS and amount is not None:
            unrecognized_units.add(units)
            value = None
        cells.setdefault((report, table), {})[(row, column)] = (units, value)

    def value(report: str, table: str, row: str, column: str) -> Optional[float]:
        cell = cells.get((report, table), {}).get((row, column))
        return _number(cell[1]) if cell else None

    summary: Dict[str, Any] = {"available": bool(cells.get((ABUPS, "Site and Source Energy")))}

    total_area = value(ABUPS, "Building Area", "Total Building Area", "Area")
    conditioned_area = value(ABUPS, "Building Area", "Net Conditioned Building Area", "Area")
    summary["floor_area_m2"] = {"total": _round(total_area), "conditioned": _round(conditioned_area)}

    site = value(ABUPS, "Site and Source Energy", "Total Site Energy", "Total Energy")
    net_site = value(ABUPS, "Site and Source Energy", "Net Site Energy", "Total Energy")
    notes = []
    if electricity_kwh and site_kbtu:
        net_site = None
        notes.append(
            "Net site energy is left out: with InchPoundExceptElectricity, EnergyPlus adds purchased "
            "electricity in kWh to the other fuels in kBtu."
        )
    source = value(ABUPS, "Site and Source Energy", "Total Source Energy", "Total Energy")
    site_eui = value(ABUPS, "Site and Source Energy", "Total Site Energy", "Energy Per Total Building Area")
    site_eui_conditioned = value(
        ABUPS, "Site and Source Energy", "Total Site Energy", "Energy Per Conditioned Building Area"
    )
    source_eui = value(ABUPS, "Site and Source Energy", "Total Source Energy", "Energy Per Total Building Area")
    summary["energy"] = {
        "site_gj": _round(site),
        "site_kwh": _round(site * GJ_TO_KWH if site is not None else None, 0),
        "net_site_gj": _round(net_site),
        "source_gj": _round(source),
        "site_eui_mj_m2": _round(site_eui),
        "site_eui_kwh_m2": _round(site_eui * MJ_PER_M2_TO_KWH_PER_M2 if site_eui is not None else None),
        "site_eui_conditioned_mj_m2": _round(site_eui_conditioned),
        "source_eui_mj_m2": _round(source_eui),
    }

    # End uses by fuel (GJ), keeping only non-zero cells; water is in m3.
    end_uses: Dict[str, Dict[str, float]] = {}
    fuel_totals: Dict[str, float] = {}
    water_m3: Optional[float] = None
    for (row, column), (units, text) in cells.get((ABUPS, "End Uses"), {}).items():
        amount = _number(text)
        if not row or amount is None:
            continue
        if column == "Water":
            if row == "Total End Uses":
                water_m3 = amount
            continue
        if units and units != "GJ":
            continue
        amount = round(amount, 2)
        if row == "Total End Uses":
            if amount:
                fuel_totals[column] = amount
        elif amount:
            end_uses.setdefault(row, {})[column] = amount
    summary["fuel_totals_gj"] = dict(sorted(fuel_totals.items(), key=lambda item: -item[1]))
    summary["end_uses_gj"] = {
        end_use: dict(sorted(fuels.items(), key=lambda item: -item[1]))
        for end_use, fuels in sorted(end_uses.items(), key=lambda item: -sum(item[1].values()))
    }
    if water_m3:
        summary["water_m3"] = round(water_m3, 2)

    table = "Comfort and Setpoint Not Met Summary"
    summary["unmet_hours"] = {
        "occupied_heating": _round(value(ABUPS, table, "Time Setpoint Not Met During Occupied Heating", "Facility")),
        "occupied_cooling": _round(value(ABUPS, table, "Time Setpoint Not Met During Occupied Cooling", "Facility")),
        "not_comfortable_ashrae55": _round(
            value(ABUPS, table, "Time Not Comfortable Based on Simple ASHRAE 55-2004", "Facility")
        ),
    }

    peaks: Dict[str, Dict[str, Any]] = {}
    for (row, column), (units, text) in cells.get((DEMAND, "End Uses"), {}).items():
        if row != "Total End Uses" or column == "Water":
            continue
        amount = _number(text)
        if amount:
            when = cells[(DEMAND, "End Uses")].get(("Time of Peak", column), ("", ""))[1]
            peaks[column] = {"w": round(amount, 1), "time": when if when and when != "-" else None}
    summary["peak_demand"] = dict(sorted(peaks.items(), key=lambda item: -item[1]["w"]))
    if unrecognized_units:
        summary["unrecognized_units"] = sorted(unrecognized_units)
        notes.append(
            f"Values in {', '.join(summary['unrecognized_units'])} could not be converted to SI and "
            "are left out. Check the model's OutputControl:Table:Style."
        )
    if notes:
        summary["notes"] = notes
    return summary


def summarize_sql(sql_path: str | Path) -> Dict[str, Any]:
    """Building-level results of one run, from its SQLite output."""
    path = Path(sql_path)
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        summary = summarize_rows(_tabular_rows(conn))
        summary["environments"] = _environments(conn)
        errors = _error_counts(conn)
        if errors is not None:
            summary["errors"] = errors
    finally:
        conn.close()
    summary["sql_path"] = str(path)
    notes = summary.pop("notes", [])
    if not summary["available"]:
        notes.append(
            "No AnnualBuildingUtilityPerformanceSummary in this SQLite file: the run was design days "
            "only, or the model lacks Output:Table:SummaryReports (AllSummary) or Output:SQLite "
            "with tabular data."
        )
    if summary.get("errors", {}).get("severe"):
        notes.append("The run reported severe errors; check them before trusting these results.")
    hours = summary["unmet_hours"]
    unmet = max(hours.get("occupied_heating") or 0, hours.get("occupied_cooling") or 0)
    if unmet > 300:
        notes.append(
            f"{unmet:g} occupied hours with a setpoint not met (ASHRAE 90.1 Appendix G allows 300): "
            "the HVAC system or its sizing may not meet the loads."
        )
    if notes:
        summary["notes"] = notes
    return summary


def _change(baseline: Optional[float], value: Optional[float]) -> Dict[str, Optional[float]]:
    if baseline is None or value is None:
        return {"delta": None, "percent": None}
    delta = value - baseline
    percent = (delta / baseline * 100.0) if baseline else None
    return {"delta": round(delta, 2), "percent": None if percent is None else round(percent, 1)}


_METRICS = (
    ("site_energy_gj", ("energy", "site_gj")),
    ("source_energy_gj", ("energy", "source_gj")),
    ("site_eui_mj_m2", ("energy", "site_eui_mj_m2")),
    ("unmet_hours_occupied_heating", ("unmet_hours", "occupied_heating")),
    ("unmet_hours_occupied_cooling", ("unmet_hours", "occupied_cooling")),
)


def _get(summary: Mapping[str, Any], keys: Sequence[str]) -> Optional[float]:
    current: Any = summary
    for key in keys:
        if not isinstance(current, Mapping):
            return None
        current = current.get(key)
    return current if isinstance(current, (int, float)) else None


def compare_summaries(
    summaries: Sequence[Tuple[str, Mapping[str, Any]]], baseline_index: int = 0
) -> Dict[str, Any]:
    """Compare run summaries (label, summary) against the one at ``baseline_index``."""
    if len(summaries) < 2:
        raise ValueError("compare_runs needs at least two runs")
    if not 0 <= baseline_index < len(summaries):
        raise ValueError(f"baseline_index must be between 0 and {len(summaries) - 1}")
    labels = [label for label, _ in summaries]
    if len(set(labels)) != len(labels):
        raise ValueError(f"labels must be unique, got {labels}")
    base_label, base = summaries[baseline_index]
    others = [(label, summary) for index, (label, summary) in enumerate(summaries) if index != baseline_index]

    metrics: Dict[str, Any] = {}
    for name, keys in _METRICS:
        base_value = _get(base, keys)
        entry: Dict[str, Any] = {"values": {label: _get(summary, keys) for label, summary in summaries}}
        entry["vs_baseline"] = {label: _change(base_value, _get(summary, keys)) for label, summary in others}
        metrics[name] = entry

    peak_fuels = sorted(set().union(*(summary.get("peak_demand", {}) for _, summary in summaries)))
    for fuel in peak_fuels:
        keys = ("peak_demand", fuel, "w")
        base_value = _get(base, keys)
        metrics[f"peak_{fuel.lower().replace(' ', '_')}_w"] = {
            "values": {label: _get(summary, keys) for label, summary in summaries},
            "vs_baseline": {label: _change(base_value, _get(summary, keys)) for label, summary in others},
        }

    fuels = sorted(set().union(*(summary.get("fuel_totals_gj", {}) for _, summary in summaries)))
    fuel_totals = {
        fuel: {
            "values": {label: summary.get("fuel_totals_gj", {}).get(fuel, 0.0) for label, summary in summaries},
            "vs_baseline": {
                label: _change(base.get("fuel_totals_gj", {}).get(fuel, 0.0), summary.get("fuel_totals_gj", {}).get(fuel, 0.0))
                for label, summary in others
            },
        }
        for fuel in fuels
    }

    # End-use cells (end use x fuel) that changed in any run, biggest first.
    cells = set()
    for _, summary in summaries:
        for end_use, by_fuel in summary.get("end_uses_gj", {}).items():
            cells.update((end_use, fuel) for fuel in by_fuel)
    changes = []
    for end_use, fuel in cells:
        base_value = base.get("end_uses_gj", {}).get(end_use, {}).get(fuel, 0.0)
        row = {"end_use": end_use, "fuel": fuel, "values": {}, "vs_baseline": {}}
        largest = 0.0
        for label, summary in summaries:
            row["values"][label] = summary.get("end_uses_gj", {}).get(end_use, {}).get(fuel, 0.0)
        for label, summary in others:
            change = _change(base_value, row["values"][label])
            row["vs_baseline"][label] = change
            largest = max(largest, abs(change["delta"] or 0.0))
        if largest >= max(abs(base_value) * UNCHANGED_TOLERANCE, 0.01):
            changes.append((largest, row))
    changes.sort(key=lambda item: -item[0])

    warnings = []
    areas = {label: _get(summary, ("floor_area_m2", "total")) for label, summary in summaries}
    known_areas = [value for value in areas.values() if value is not None]
    # Areas are rounded to 0.01 m2 (or 0.01 ft2, then converted), so the same area can differ by 0.01.
    if known_areas and round(max(known_areas) - min(known_areas), 2) > 0.01:
        warnings.append(f"Total floor areas differ ({areas}); compare EUI rather than totals.")
    environments = {label: tuple(summary.get("environments", [])) for label, summary in summaries}
    if len(set(environments.values())) > 1:
        warnings.append("The runs simulated different environments (weather or run periods); differences "
                        "may come from the weather rather than the model.")
    for label, summary in summaries:
        if not summary.get("available"):
            warnings.append(f"{label}: no annual results in its SQLite file.")
        if summary.get("errors", {}).get("severe"):
            warnings.append(f"{label}: the run reported severe errors.")
        if summary.get("unrecognized_units"):
            warnings.append(
                f"{label}: values in {', '.join(summary['unrecognized_units'])} could not be converted to SI and are "
                "left out, so its figures are incomplete."
            )

    result: Dict[str, Any] = {
        "baseline": base_label,
        "runs": labels,
        "metrics": metrics,
        "fuel_totals_gj": fuel_totals,
        "end_use_changes_gj": [row for _, row in changes],
    }
    if warnings:
        result["warnings"] = warnings
    return result


def sql_in_directory(directory: str | Path) -> Path:
    """The SQLite output of a run folder: eplusout.sql, else the folder's only .sql file."""
    folder = Path(directory)
    if not folder.is_dir():
        raise FileNotFoundError(f"Output directory not found: {folder}")
    canonical = folder / "eplusout.sql"
    if canonical.is_file():
        return canonical
    found = sorted(folder.glob("*.sql"))
    if len(found) == 1:
        return found[0]
    if not found:
        raise FileNotFoundError(
            f"No .sql file in {folder}. Add Output:SQLite (SimpleAndTabular) to the model and run it again."
        )
    names = ", ".join(p.name for p in found)
    raise ValueError(f"More than one .sql file in {folder} ({names}); pass sql_path instead.")
