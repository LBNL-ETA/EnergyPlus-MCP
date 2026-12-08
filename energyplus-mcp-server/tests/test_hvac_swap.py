"""hvac_check, apply_ideal_loads and remove_system on EnergyPlus's own example models.

The models are read with field names taken from their ``!-`` comments
(tests/commented_idf.py), so these tests run without the Energy+.idd. The
IDD-gated test at the end runs the same swap through eppy.
"""

import asyncio
import json
import os
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from energyplus_mcp_server.utils.hvac_swap import SwapError, apply_ideal_loads, hvac_check, remove_system
from tests.commented_idf import CommentedIDF

SAMPLES = Path(__file__).resolve().parents[1] / "sample_files" / "basic"
REAL_IDD = os.getenv("EPLUS_IDD_PATH", "/app/software/EnergyPlusV26-2-0/Energy+.idd")
ZONES = ["SPACE1-1", "SPACE2-1", "SPACE3-1", "SPACE4-1", "SPACE5-1"]


def five_zone():
    return CommentedIDF(SAMPLES / "5ZoneAirCooled.idf")


def names(idf, key):
    return sorted(str(obj.fieldvalues[1]) for obj in idf.idfobjects.get(key.upper(), []))


def group_names(obj, start, size, position=0):
    values = [str(v) for v in obj.fieldvalues[start:]]
    return [values[i + position] for i in range(0, len(values), size) if i + position < len(values)]


# -- hvac_check --------------------------------------------------------------------------------


@pytest.mark.parametrize("model", ["5ZoneAirCooled", "LgOffVAV", "1ZoneEvapCooler", "AirflowNetwork_MultiZone_SmallOffice_VAV"])
def test_shipped_examples_pass_the_check(model):
    report = hvac_check(CommentedIDF(SAMPLES / f"{model}.idf"))

    assert report["ok"], report["issues"]
    assert report["counts"]["warnings"] == 0


def test_check_finds_a_branch_that_does_not_chain():
    idf = five_zone()
    branch = idf.get("Branch", "VAV Sys 1 Main Branch")
    branch.Component_2_Inlet_Node_Name = "Somewhere Else"

    issues = hvac_check(idf)["issues"]

    assert any(i["check"] == "branch" and "Somewhere Else" in i["message"] for i in issues)


def test_check_finds_a_water_coil_without_controller_or_plant():
    idf = five_zone()
    idf.removeidfobject(idf.get("Controller:WaterCoil", "Central Heating Coil Controller 1"))
    idf.removeidfobject(idf.get("Branch", "SPACE3-1 Reheat Branch"))

    messages = [i["message"] for i in hvac_check(idf)["issues"] if i["check"] == "water_coil"]

    assert any("no Controller:WaterCoil" in m for m in messages)
    assert any("Not on any plant loop branch" in m for m in messages)


def test_check_finds_zone_equipment_problems():
    idf = five_zone()
    idf.removeidfobject(idf.get("ZoneHVAC:AirDistributionUnit", "SPACE2-1 ATU"))
    idf.get("ZoneHVAC:AirDistributionUnit", "SPACE3-1 ATU").Air_Distribution_Unit_Outlet_Node_Name = "Nowhere"
    thermostats = [t for t in idf.idfobjects["ZONECONTROL:THERMOSTAT"] if t.fieldvalues[2] == "SPACE4-1"]
    idf.removeidfobject(thermostats[0])

    issues = hvac_check(idf)["issues"]

    assert any("'SPACE2-1 ATU', which does not exist" in i["message"] for i in issues)
    assert any(i["object_name"] == "SPACE3-1 ATU" and "not inlets" in i["message"] for i in issues)
    assert any(i["check"] == "thermostat" and "SPACE4-1" in i["message"] for i in issues)


def test_check_finds_a_setpoint_manager_on_an_unused_node():
    idf = five_zone()
    manager = idf.idfobjects["SETPOINTMANAGER:SCHEDULED"][0]
    manager.Setpoint_Node_or_NodeList_Name = "Typo Node"

    issues = hvac_check(idf)["issues"]

    assert any(i["check"] == "setpoint_manager" and "Typo Node" in i["message"] for i in issues)


# -- apply_ideal_loads -------------------------------------------------------------------------


def test_ideal_loads_for_every_zone_removes_the_air_loop_and_its_coils():
    idf = five_zone()

    result = apply_ideal_loads(idf)

    assert [z["zone"] for z in result["zones"]] == ZONES
    assert result["removed_air_loops"] == ["VAV Sys 1"]
    assert names(idf, "ZoneHVAC:IdealLoadsAirSystem") == [f"{z} Ideal Loads Air System" for z in ZONES]
    for key in ("AirLoopHVAC", "Coil:Heating:Water", "Coil:Cooling:Water", "Controller:WaterCoil",
                "AirTerminal:SingleDuct:VAV:Reheat", "Fan:VariableVolume", "OutdoorAir:Mixer"):
        assert names(idf, key) == [], key
    # Plant loops stay; their demand side now holds only pipes.
    assert names(idf, "PlantLoop") == ["Chilled Water Loop", "Hot Water Loop"]
    assert any("Hot Water Loop" in w and "serves nothing" in w for w in result["warnings"])
    assert hvac_check(idf)["ok"]


def test_ideal_loads_reuses_the_zone_inlet_and_keeps_outdoor_air():
    idf = five_zone()

    result = apply_ideal_loads(idf, ["space1-1"])

    zone = result["zones"][0]
    assert zone == {
        "zone": "SPACE1-1", "replaced": ["ZoneHVAC:AirDistributionUnit 'SPACE1-1 ATU'"],
        "ideal_loads": "SPACE1-1 Ideal Loads Air System", "supply_node": "SPACE1-1 In Node",
        "return_node": "SPACE1-1 Out Node", "outdoor_air": "SZ DSOA SPACE1-1",
    }
    system = idf.get("ZoneHVAC:IdealLoadsAirSystem", "SPACE1-1 Ideal Loads Air System")
    assert system.Zone_Supply_Air_Node_Name == "SPACE1-1 In Node"
    equipment = idf.get("ZoneHVAC:EquipmentList", "SPACE1-1 Eq")
    assert group_names(equipment, 3, 6, 1) == ["SPACE1-1 Ideal Loads Air System"]
    connection = [c for c in idf.idfobjects["ZONEHVAC:EQUIPMENTCONNECTIONS"] if c.Zone_Name == "SPACE1-1"][0]
    # EnergyPlus stops without a zone return node for ideal loads, so the zone keeps its own,
    # now outside the air loop's return path.
    assert connection.Zone_Return_Air_Node_or_NodeList_Name == "SPACE1-1 Out Node"
    plenum = idf.get("AirLoopHVAC:ReturnPlenum", "Return-Plenum-1")
    assert "SPACE1-1 Out Node" not in [v for v in plenum.fieldvalues if isinstance(v, str)]


def test_ideal_loads_without_outdoor_air():
    idf = five_zone()

    apply_ideal_loads(idf, ["SPACE1-1"], outdoor_air="none")

    system = idf.get("ZoneHVAC:IdealLoadsAirSystem", "SPACE1-1 Ideal Loads Air System")
    assert "Design_Specification_Outdoor_Air_Object_Name" not in system.fieldnames


def test_ideal_loads_for_some_zones_keeps_the_air_loop_for_the_others():
    idf = five_zone()

    result = apply_ideal_loads(idf, ["SPACE1-1", "SPACE2-1"])

    assert result["removed_air_loops"] == []
    assert names(idf, "AirLoopHVAC") == ["VAV Sys 1"]
    splitter = idf.get("AirLoopHVAC:ZoneSplitter", "Zone Supply Air Splitter 1")
    assert group_names(splitter, 3, 1) == ["SPACE3-1 ATU In Node", "SPACE4-1 ATU In Node", "SPACE5-1 ATU In Node"]
    plenum = idf.get("AirLoopHVAC:ReturnPlenum", "Return-Plenum-1")
    assert group_names(plenum, 6, 1) == ["SPACE3-1 Out Node", "SPACE4-1 Out Node", "SPACE5-1 Out Node"]
    branches = group_names(idf.get("BranchList", "Heating Demand Side Branches"), 2, 1)
    assert "SPACE1-1 Reheat Branch" not in branches and "SPACE3-1 Reheat Branch" in branches
    assert "SPACE1-1 Reheat Branch" not in group_names(idf.get("Connector:Splitter", "Heating Demand Splitter"), 3, 1)
    assert names(idf, "Coil:Heating:Water").count("SPACE1-1 Zone Coil") == 0
    assert "SPACE3-1 Zone Coil" in names(idf, "Coil:Heating:Water")
    assert hvac_check(idf)["ok"]


def test_ideal_loads_rejects_unknown_zones_and_zones_already_converted():
    idf = five_zone()
    with pytest.raises(SwapError, match="NOPE"):
        apply_ideal_loads(idf, ["NOPE"])
    apply_ideal_loads(idf, ["SPACE1-1"])
    with pytest.raises(SwapError, match="already uses"):
        apply_ideal_loads(idf, ["SPACE1-1"])


def test_ideal_loads_on_a_bigger_model_with_zone_inlet_node_lists():
    idf = CommentedIDF(SAMPLES / "LgOffVAV.idf")

    result = apply_ideal_loads(idf)

    assert result["removed_air_loops"] == ["VAV Sys 1"]
    assert len(names(idf, "ZoneHVAC:IdealLoadsAirSystem")) == 15
    assert hvac_check(idf)["ok"]


def test_ideal_loads_refuses_airflow_network_distribution():
    idf = CommentedIDF(SAMPLES / "AirflowNetwork_MultiZone_SmallOffice_VAV.idf")
    before = idf.idfstr()

    with pytest.raises(SwapError, match="MultizoneWithoutDistribution"):
        apply_ideal_loads(idf)
    with pytest.raises(SwapError, match="MultizoneWithoutDistribution"):
        remove_system(idf, idf.idfobjects["AIRLOOPHVAC"][0].Name)
    assert idf.idfstr() == before


def test_ideal_loads_refuses_an_airflow_network_exhaust_fan():
    idf = CommentedIDF(SAMPLES / "AirflowNetwork_MultiZone_SmallOffice_VAV.idf")
    idf.idfobjects["AIRFLOWNETWORK:SIMULATIONCONTROL"][0].AirflowNetwork_Control = "MultizoneWithoutDistribution"

    with pytest.raises(SwapError, match="AirflowNetwork zone exhaust fan"):
        apply_ideal_loads(idf)


# -- remove_system -----------------------------------------------------------------------------


def test_remove_air_loop_leaves_zones_without_equipment_and_plant_intact():
    idf = five_zone()

    result = remove_system(idf, "vav sys 1")

    assert result["system"] == {"type": "AirLoopHVAC", "name": "VAV Sys 1"}
    assert result["zones_left_without_equipment"] == ZONES
    assert names(idf, "ZoneHVAC:EquipmentConnections") == []
    assert names(idf, "Sizing:System") == []
    assert "SetpointManager:MixedAir" in result["removed"]
    assert names(idf, "PlantLoop") == ["Chilled Water Loop", "Hot Water Loop"]
    assert names(idf, "Boiler:HotWater") == ["Central Boiler"]
    assert hvac_check(idf)["ok"]


def test_remove_plant_loop_refuses_while_it_serves_coils():
    idf = five_zone()

    with pytest.raises(SwapError, match="still serves Coil:Heating:Water"):
        remove_system(idf, "Hot Water Loop")
    assert names(idf, "PlantLoop") == ["Chilled Water Loop", "Hot Water Loop"]


def test_remove_plant_loops_after_ideal_loads():
    idf = five_zone()
    apply_ideal_loads(idf)

    remove_system(idf, "Hot Water Loop")
    result = remove_system(idf, "Chilled Water Loop")

    assert names(idf, "PlantLoop") == []
    assert names(idf, "Boiler:HotWater") == [] and names(idf, "Chiller:Electric") == []
    assert names(idf, "Branch") == [] and names(idf, "Pipe:Adiabatic") == []
    # The air-cooled chiller's outdoor air node was the last one listed.
    assert "OutdoorAir:NodeList" in result["removed"]
    assert names(idf, "Schedule:Compact")  # schedules are shared and stay
    assert hvac_check(idf)["ok"]


def test_removing_a_chiller_loop_takes_its_condenser_branch():
    idf = CommentedIDF(SAMPLES / "LgOffVAV.idf")
    apply_ideal_loads(idf)

    result = remove_system(idf, "Chilled Water Loop")

    assert any("Chilled Water Condenser Loop" in w and "serves nothing" in w for w in result["warnings"])
    remove_system(idf, "Chilled Water Condenser Loop")
    assert names(idf, "CondenserLoop") == [] and names(idf, "CoolingTower:SingleSpeed") == []
    assert hvac_check(idf)["ok"]


def test_remove_unknown_system_lists_the_loops():
    with pytest.raises(SwapError, match="Chilled Water Loop"):
        remove_system(five_zone(), "Nope")


# -- the hvac_manager tool ---------------------------------------------------------------------


class _Manager:
    def _resolve_idf_path(self, path):
        return str(path)

    def _assert_simulation_version_matches(self, path):
        return {}


def _tool(monkeypatch):
    from energyplus_mcp_server.domains import hvac

    monkeypatch.setattr(hvac, "IDF", CommentedIDF)

    class Registry:
        def tool(self):
            def capture(function):
                self.call = function
                return function
            return capture

    registry = Registry()
    hvac.register(registry, _Manager(), SimpleNamespace())
    return registry.call


def test_tool_dry_run_writes_nothing_and_apply_saves(monkeypatch, tmp_path):
    call = _tool(monkeypatch)
    source = tmp_path / "5Zone.idf"
    shutil.copy(SAMPLES / "5ZoneAirCooled.idf", source)
    out = tmp_path / "derived" / "ideal.idf"

    plan = json.loads(asyncio.run(call(action="apply_ideal_loads", idf_path=str(source), zone_names=["SPACE1-1"])))
    assert plan["success"] and plan["mode"] == "dry_run" and not out.exists()
    assert plan["removed"]["ZoneHVAC:AirDistributionUnit"] == ["SPACE1-1 ATU"]
    assert plan["check_after"]["ok"]

    applied = json.loads(asyncio.run(call(action="apply_ideal_loads", idf_path=str(source), zone_names=["SPACE1-1"],
                                          mode="apply", output_path=str(out))))
    assert applied["success"] and out.is_file()
    assert "SPACE1-1 Ideal Loads Air System" in out.read_text()
    assert applied["input_sha256"] == plan["input_sha256"] and applied["output_sha256"]


def test_tool_apply_needs_a_new_output_path_and_the_expected_model(monkeypatch, tmp_path):
    call = _tool(monkeypatch)
    source = tmp_path / "5Zone.idf"
    shutil.copy(SAMPLES / "5ZoneAirCooled.idf", source)

    same = json.loads(asyncio.run(call(action="remove_system", idf_path=str(source), loop_name="VAV Sys 1",
                                       mode="apply", output_path=str(source))))
    stale = json.loads(asyncio.run(call(action="remove_system", idf_path=str(source), loop_name="VAV Sys 1",
                                        mode="apply", output_path=str(tmp_path / "o.idf"),
                                        expected_model_sha256="0" * 64)))
    refused = json.loads(asyncio.run(call(action="remove_system", idf_path=str(source), loop_name="Hot Water Loop")))

    assert not same["success"] and "differ" in same["error"]
    assert not stale["success"] and "changed" in stale["error"]
    assert not refused["success"] and "still serves" in refused["error"]
    assert not (tmp_path / "o.idf").exists()


def test_tool_check_and_capabilities(monkeypatch):
    call = _tool(monkeypatch)

    report = json.loads(asyncio.run(call(action="hvac_check", idf_path=str(SAMPLES / "5ZoneAirCooled.idf"))))
    actions = {a["name"] for a in json.loads(asyncio.run(call(action="capabilities")))["actions"]}

    assert report["success"] and report["ok"]
    assert {"hvac_check", "apply_ideal_loads", "remove_system"} <= actions


# -- the same swap through eppy, where the IDD is installed ------------------------------------


@pytest.mark.skipif(not os.path.isfile(REAL_IDD), reason="EnergyPlus IDD not installed")
def test_swap_through_eppy(tmp_path):
    from eppy.modeleditor import IDF

    if IDF.getiddname() is None:
        IDF.setiddname(REAL_IDD)
    idf = IDF(str(SAMPLES / "5ZoneAirCooled.idf"))

    result = apply_ideal_loads(idf)
    remove_system(idf, "Hot Water Loop")
    remove_system(idf, "Chilled Water Loop")

    assert result["removed_air_loops"] == ["VAV Sys 1"]
    assert len(idf.idfobjects["ZONEHVAC:IDEALLOADSAIRSYSTEM"]) == 5
    assert hvac_check(idf)["ok"]
    idf.save(str(tmp_path / "ideal.idf"))
