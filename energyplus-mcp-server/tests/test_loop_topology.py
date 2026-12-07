"""hvac_manager(action="topology"): loop inlet/outlet nodes and reading one,
several or every loop in one call.

The first group runs without EnergyPlus: it uses the recorded 5ZoneAirCooled
topology fixture. The second group reads sample_files/basic/5ZoneAirCooled.idf
and needs the EnergyPlus IDD (EPLUS_IDD_PATH).
"""

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from energyplus_mcp_server.domains import hvac
from energyplus_mcp_server.energyplus_tools import EnergyPlusManager

SERVER_DIR = Path(__file__).resolve().parents[1]
FIXTURE = Path(__file__).parent / "fixtures" / "loop_topology" / "5ZoneAirCooled.json"
TOPOLOGY = json.loads(FIXTURE.read_text())
SAMPLE = SERVER_DIR / "sample_files" / "basic" / "5ZoneAirCooled.idf"
REAL_IDD = os.getenv("EPLUS_IDD_PATH", "/app/software/EnergyPlusV26-2-0/Energy+.idd")
needs_idd = pytest.mark.skipif(not os.path.isfile(REAL_IDD), reason="EnergyPlus IDD not installed")


# -- Without EnergyPlus ------------------------------------------------------------------------


class FakeObject(SimpleNamespace):
    """An eppy-like object: fields as attributes, in IDD order in ``fieldnames``."""

    def __init__(self, **fields):
        super().__init__(**fields)
        self.fieldnames = list(fields)


def _terminal(zone):
    return FakeObject(
        Name=f"{zone} VAV Reheat",
        Air_Outlet_Node_Name=f"{zone} In Node",
        Reheat_Coil_Object_Type="Coil:Heating:Water",
        Reheat_Coil_Name=f"{zone} Zone Coil",
    )


FAKE_IDF = SimpleNamespace(idfobjects={
    "AIRTERMINAL:SINGLEDUCT:VAV:REHEAT": [_terminal(f"SPACE{i}-1") for i in range(1, 6)],
    "AIRLOOPHVAC:OUTDOORAIRSYSTEM": [FakeObject(
        Name="OA Sys 1",
        Controller_List_Name="OA Sys 1 Controllers",
        Outdoor_Air_Equipment_List_Name="OA Sys 1 Equipment",
    )],
    "AIRLOOPHVAC:OUTDOORAIRSYSTEM:EQUIPMENTLIST": [FakeObject(
        Name="OA Sys 1 Equipment",
        Component_1_Object_Type="Coil:Heating:Water",
        Component_1_Name="OA Heating Coil 1",
        Component_2_Object_Type="Coil:Cooling:Water",
        Component_2_Name="OA Cooling Coil 1",
        Component_3_Object_Type="OutdoorAir:Mixer",
        Component_3_Name="OA Mixing Box 1",
    )],
})


def _manager(tmp_path, monkeypatch):
    """A manager that reads loops from the recorded fixture instead of a model."""
    manager = EnergyPlusManager.__new__(EnergyPlusManager)
    idf = tmp_path / "Model.idf"
    idf.write_text("Version,26.1;\n")
    manager._resolve_idf_path = lambda path: str(idf)
    manager.discover_hvac_loops = lambda _path: json.dumps({
        "plant_loops": [{"name": "Hot Water Loop"}, {"name": "Chilled Water Loop"}],
        "condenser_loops": [],
        "air_loops": [{"name": "VAV Sys 1"}],
    })
    manager.get_loop_topology = lambda _path, name: json.dumps(TOPOLOGY[name])
    monkeypatch.setattr("energyplus_mcp_server.energyplus_tools.read_only_idf", lambda _path: FAKE_IDF)
    return manager


def _connection(result, component_name):
    matches = [c for c in result["connections"] if c["component_name"] == component_name]
    assert len(matches) == 1, f"{component_name}: {matches}"
    return {(p["loop_name"], p["side"], p.get("via")) for p in matches[0]["loops"]}


def test_no_names_returns_every_loop_in_one_reply(tmp_path, monkeypatch):
    result = json.loads(_manager(tmp_path, monkeypatch).get_loops_topology("Model.idf"))

    assert result["success"] is True
    assert result["requested"] == "all"
    assert result["loop_count"] == 3
    assert [t["loop_name"] for t in result["loops"]] == ["Hot Water Loop", "Chilled Water Loop", "VAV Sys 1"]
    assert result["loops"][0] == TOPOLOGY["Hot Water Loop"]  # same shape as the single-loop reply
    assert "not_found" not in result and "skipped" not in result


def test_connections_link_air_loop_coils_to_plant_loops(tmp_path, monkeypatch):
    result = json.loads(_manager(tmp_path, monkeypatch).get_loops_topology("Model.idf"))

    # A coil on the air loop's own supply branch.
    assert _connection(result, "Main Cooling Coil 1") == {
        ("VAV Sys 1", "supply", None), ("Chilled Water Loop", "demand", None),
    }
    assert _connection(result, "Main Heating Coil 1") == {
        ("VAV Sys 1", "supply", None), ("Hot Water Loop", "demand", None),
    }
    # Coils inside the outdoor air system.
    assert _connection(result, "OA Cooling Coil 1") == {
        ("VAV Sys 1", "supply", "AirLoopHVAC:OutdoorAirSystem OA Sys 1"),
        ("Chilled Water Loop", "demand", None),
    }
    # Reheat coils inside the zone terminals.
    for i in range(1, 6):
        assert _connection(result, f"SPACE{i}-1 Zone Coil") == {
            ("VAV Sys 1", "demand", f"AirTerminal:SingleDuct:VAV:Reheat SPACE{i}-1 VAV Reheat"),
            ("Hot Water Loop", "demand", None),
        }
    # Pumps, pipes and the mixing box sit in one loop only.
    assert len(result["connections"]) == 9
    summary = next(c["summary"] for c in result["connections"] if c["component_name"] == "Main Cooling Coil 1")
    assert summary == (
        "Main Cooling Coil 1 (Coil:Cooling:Water): VAV Sys 1 supply side <-> Chilled Water Loop demand side"
    )


def test_named_loops_in_the_order_asked_with_unknown_names_listed(tmp_path, monkeypatch):
    result = json.loads(_manager(tmp_path, monkeypatch).get_loops_topology(
        "Model.idf", ["vav sys 1", "Chilled Water Loop", "Condenser Loop", "VAV Sys 1"],
    ))

    assert result["success"] is True
    assert [t["loop_name"] for t in result["loops"]] == ["VAV Sys 1", "Chilled Water Loop"]
    assert result["not_found"] == ["Condenser Loop"]
    assert result["available_loops"]["air_loops"] == ["VAV Sys 1"]
    # Only connections between the loops returned.
    assert {c["component_name"] for c in result["connections"]} == {"Main Cooling Coil 1", "OA Cooling Coil 1"}


def test_a_loop_that_cannot_be_read_is_skipped_not_fatal(tmp_path, monkeypatch):
    manager = _manager(tmp_path, monkeypatch)
    good = manager.get_loop_topology

    def _topology(path, name):
        if name == "Chilled Water Loop":
            raise RuntimeError("broken branch list")
        return good(path, name)

    manager.get_loop_topology = _topology
    result = json.loads(manager.get_loops_topology("Model.idf"))

    assert result["loop_count"] == 2
    assert result["skipped"] == [{"loop_name": "Chilled Water Loop", "error": "broken branch list"}]


def test_only_unknown_names_is_an_error(tmp_path, monkeypatch):
    result = json.loads(_manager(tmp_path, monkeypatch).get_loops_topology("Model.idf", ["Nope"]))

    assert result["success"] is False
    assert result["loops"] == [] and result["not_found"] == ["Nope"]


class FakeMCP:
    def __init__(self):
        self.tools = {}

    def tool(self, *args, **kwargs):
        def capture(fn):
            self.tools[kwargs.get("name") or fn.__name__] = fn
            return fn
        return capture


class RoutingManager:
    def __init__(self):
        self.calls = []

    def get_loop_topology(self, idf_path, loop_name):
        self.calls.append(("one", loop_name))
        return json.dumps({"loop_name": loop_name})

    def get_loops_topology(self, idf_path, loop_names=None):
        self.calls.append(("many", loop_names))
        return json.dumps({"loops": []})


@pytest.mark.parametrize("kwargs, expected", [
    ({"loop_name": "VAV Sys 1"}, ("one", "VAV Sys 1")),
    ({"loop_names": ["Hot Water Loop", "VAV Sys 1"]}, ("many", ["Hot Water Loop", "VAV Sys 1"])),
    ({}, ("many", None)),
])
def test_hvac_manager_topology_routes_one_several_or_all(kwargs, expected):
    manager = RoutingManager()
    mcp = FakeMCP()
    hvac.register(mcp, manager, SimpleNamespace())

    asyncio.run(mcp.tools["hvac_manager"](action="topology", idf_path="/m/Model.idf", **kwargs))

    assert manager.calls == [expected]


def test_capabilities_say_loop_name_is_optional_for_topology():
    mcp = FakeMCP()
    hvac.register(mcp, RoutingManager(), SimpleNamespace())

    actions = json.loads(asyncio.run(mcp.tools["hvac_manager"](action="capabilities")))["actions"]
    topology = next(a for a in actions if a["name"] == "topology")

    assert topology == {"name": "topology", "required": ["idf_path"], "optional": ["loop_name", "loop_names"]}


# -- With the EnergyPlus IDD -------------------------------------------------------------------


@pytest.fixture
def real_manager(tmp_path):
    from eppy.modeleditor import IDF

    if IDF.getiddname() is None:
        IDF.setiddname(REAL_IDD)
    manager = EnergyPlusManager.__new__(EnergyPlusManager)
    manager._resolve_idf_path = lambda path: str(SAMPLE)
    return manager


@needs_idd
@pytest.mark.parametrize("loop_name, inlet, outlet", [
    ("Hot Water Loop", "HW Demand Inlet Node", "HW Demand Outlet Node"),
    ("Chilled Water Loop", "CW Demand Inlet Node", "CW Demand Outlet Node"),
    ("VAV Sys 1", "Zone Eq In Node", "PLENUM-1 Out Node"),
])
def test_demand_side_inlet_node_is_read_for_every_loop_type(real_manager, loop_name, inlet, outlet):
    topology = json.loads(real_manager.get_loop_topology("5ZoneAirCooled.idf", loop_name))

    assert topology["demand_side"]["inlet_node"] == inlet
    assert topology["demand_side"]["outlet_node"] == outlet
    assert topology["supply_side"]["inlet_node"] != "Unknown"


@needs_idd
def test_every_loop_of_a_real_model_matches_the_single_loop_reply(real_manager):
    result = json.loads(real_manager.get_loops_topology("5ZoneAirCooled.idf"))

    assert result["success"] is True and result["loop_count"] == 3
    for topology in result["loops"]:
        assert topology == json.loads(real_manager.get_loop_topology("5ZoneAirCooled.idf", topology["loop_name"]))
    names = {c["component_name"] for c in result["connections"]}
    assert {"Main Cooling Coil 1", "Main Heating Coil 1", "OA Cooling Coil 1", "OA Heating Coil 1"} <= names
    assert {f"SPACE{i}-1 Zone Coil" for i in range(1, 6)} <= names
