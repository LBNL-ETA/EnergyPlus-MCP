"""Field names the tools read must exist in the installed EnergyPlus IDD.

eppy field access is case-sensitive and silently falls back to a default in
most of our getattr calls, so a renamed or misspelled field reads as blank
instead of failing. This test pins the fields that broke before (People's
zone field, Schedule:Day:List minutes) and the ones the geometry, run-mode,
infiltration and schedule paths read. Extend FIELDS when a tool starts
reading a new field.

Runs only where the EnergyPlus IDD is installed (EPLUS_IDD_PATH or the
Docker image path), like the other IDD-backed tests.
"""

from __future__ import annotations

import os
import re

import pytest
from eppy.bunchhelpers import makefieldname

REAL_IDD = os.getenv("EPLUS_IDD_PATH", "/app/software/EnergyPlusV26-2-0/Energy+.idd")

pytestmark = pytest.mark.skipif(not os.path.isfile(REAL_IDD), reason="EnergyPlus IDD not installed")

# (object type, eppy field name)
FIELDS = [
    ("People", "Zone_or_ZoneList_or_Space_or_SpaceList_Name"),
    ("People", "Number_of_People_Schedule_Name"),
    ("People", "Number_of_People_Calculation_Method"),
    ("People", "People_per_Floor_Area"),
    ("People", "Floor_Area_per_Person"),
    ("Lights", "Zone_or_ZoneList_or_Space_or_SpaceList_Name"),
    ("ElectricEquipment", "Zone_or_ZoneList_or_Space_or_SpaceList_Name"),
    ("Schedule:Day:List", "Minutes_per_Item"),
    ("Schedule:Day:List", "Interpolate_to_Timestep"),
    ("Zone", "Floor_Area"),
    ("Zone", "Volume"),
    ("Zone", "Multiplier"),
    ("BuildingSurface:Detailed", "Surface_Type"),
    ("BuildingSurface:Detailed", "Zone_Name"),
    ("ZoneInfiltration:DesignFlowRate", "Design_Flow_Rate_Calculation_Method"),
    ("ZoneInfiltration:DesignFlowRate", "Design_Flow_Rate"),
    ("ZoneInfiltration:DesignFlowRate", "Flow_Rate_per_Floor_Area"),
    ("ZoneInfiltration:DesignFlowRate", "Flow_Rate_per_Exterior_Surface_Area"),
    ("ZoneInfiltration:DesignFlowRate", "Air_Changes_per_Hour"),
    ("ZoneControl:Thermostat", "Zone_or_ZoneList_Name"),
    ("ScheduleTypeLimits", "Lower_Limit_Value"),
    ("ScheduleTypeLimits", "Upper_Limit_Value"),
]


def _idd_fields(idd_path: str) -> dict[str, set[str]]:
    """Map lower-case object type to the field names eppy exposes for it."""
    fields: dict[str, set[str]] = {}
    current = None
    with open(idd_path, encoding="latin-1") as handle:
        for raw in handle:
            line = raw.split("!", 1)[0].rstrip()
            if not line:
                continue
            if not line[0].isspace() and line.endswith(",") and not line.startswith("\\"):
                current = line[:-1].strip().lower()
                fields.setdefault(current, set())
                continue
            if not line[0].isspace() and line.endswith(";") and not line.startswith("\\"):
                current = line[:-1].strip().lower()
                fields.setdefault(current, set())
                continue
            match = re.search(r"\\field\s+(.+)$", line)
            if current and match:
                fields[current].add(makefieldname(match.group(1).strip()))
    return fields


@pytest.fixture(scope="module")
def idd_fields():
    return _idd_fields(REAL_IDD)


@pytest.mark.parametrize("object_type,field", FIELDS)
def test_field_exists_in_installed_idd(idd_fields, object_type, field):
    known = idd_fields.get(object_type.lower())
    assert known is not None, f"{object_type} is not in the IDD"
    assert field in known, f"{object_type} has no field {field}; close: {sorted(f for f in known if f.lower() == field.lower())}"
