"""Swap HVAC systems in a native IDF: ideal loads, connection checks, system removal.

Three operations a modeler needs before trying a different HVAC system:

- ``hvac_check`` finds broken connections: zone equipment that does not
  exist or does not feed the zone, zones without thermostats, branches whose
  components do not chain, water coils off any plant loop or without a
  controller, and setpoint managers on nodes nothing uses.
- ``apply_ideal_loads`` replaces the equipment of chosen zones with
  ZoneHVAC:IdealLoadsAirSystem, detaches those zones from their air loops, and
  removes an air loop that is left serving no zone.
- ``remove_system`` removes an AirLoopHVAC, PlantLoop or CondenserLoop with
  everything only it uses, keeps anything shared (schedules, curves, plant
  loops that still serve other coils) and edits the lists that named what was
  removed.

All three work on an eppy-like model: ``idf.idfobjects[KEY]`` lists of objects
with ``key``, ``fieldnames`` and ``fieldvalues`` (both starting with the object
type), plus ``removeidfobject`` and ``newidfobject``. Names compare without
case, as EnergyPlus does.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

# Extensible lists: object type -> (index in fieldvalues of the first group, group size).
LISTS: Dict[str, Tuple[int, int]] = {
    "ZONEHVAC:EQUIPMENTLIST": (3, 6),
    "BRANCH": (3, 4),
    "BRANCHLIST": (2, 1),
    "CONNECTOR:SPLITTER": (3, 1),
    "CONNECTOR:MIXER": (3, 1),
    "CONNECTORLIST": (2, 2),
    "AIRLOOPHVAC:ZONESPLITTER": (3, 1),
    "AIRLOOPHVAC:SUPPLYPLENUM": (5, 1),
    "AIRLOOPHVAC:ZONEMIXER": (3, 1),
    "AIRLOOPHVAC:RETURNPLENUM": (6, 1),
    "AIRLOOPHVAC:SUPPLYPATH": (3, 2),
    "AIRLOOPHVAC:RETURNPATH": (3, 2),
    "AIRLOOPHVAC:CONTROLLERLIST": (2, 2),
    "AIRLOOPHVAC:OUTDOORAIRSYSTEM:EQUIPMENTLIST": (2, 2),
    "AVAILABILITYMANAGERASSIGNMENTLIST": (2, 2),
    "PLANTEQUIPMENTLIST": (2, 2),
    "CONDENSEREQUIPMENTLIST": (2, 2),
    "NODELIST": (2, 1),
    "OUTDOORAIR:NODELIST": (1, 1),
}

# Lists whose groups name an object: position of the name inside each group.
_NAME_IN_GROUP = {
    "ZONEHVAC:EQUIPMENTLIST": 1,
    "BRANCHLIST": 0,
    "CONNECTORLIST": 1,
    "AIRLOOPHVAC:SUPPLYPATH": 1,
    "AIRLOOPHVAC:RETURNPATH": 1,
    "AIRLOOPHVAC:CONTROLLERLIST": 1,
    "AIRLOOPHVAC:OUTDOORAIRSYSTEM:EQUIPMENTLIST": 1,
    "AVAILABILITYMANAGERASSIGNMENTLIST": 1,
    "PLANTEQUIPMENTLIST": 1,
    "CONDENSEREQUIPMENTLIST": 1,
}

_NODE_LISTS = {"NODELIST", "OUTDOORAIR:NODELIST"}

# Object types that removal may take with a system when nothing else uses them.
_HVAC_PREFIXES = (
    "AIRLOOPHVAC", "AIRTERMINAL:", "COIL:", "COILSYSTEM:", "COILPERFORMANCE:", "FAN:", "PUMP:",
    "HEADEREDPUMPS:", "PIPE:", "DUCT", "BRANCH", "CONNECTOR:", "CONNECTORLIST", "CONTROLLER:",
    "OUTDOORAIR:MIXER", "HEATEXCHANGER:", "HUMIDIFIER:", "DEHUMIDIFIER:", "EVAPORATIVECOOLER:",
    "BOILER:", "CHILLER:", "CHILLERHEATER:", "HEATPUMP:", "COOLINGTOWER:", "FLUIDCOOLER:",
    "EVAPORATIVEFLUIDCOOLER:", "GROUNDHEATEXCHANGER:", "DISTRICTHEATING", "DISTRICTCOOLING",
    "PLANTEQUIPMENTOPERATION", "CONDENSEREQUIPMENTOPERATION", "PLANTEQUIPMENTLIST",
    "CONDENSEREQUIPMENTLIST", "AVAILABILITYMANAGER", "ZONEHVAC:", "UNITARYSYSTEMPERFORMANCE:",
    "THERMALSTORAGE:", "TEMPERINGVALVE", "PLANTCOMPONENT:", "CONTROLLER:MECHANICALVENTILATION",
)
_NOT_CHILDREN = {"ZONEHVAC:EQUIPMENTLIST", "ZONEHVAC:EQUIPMENTCONNECTIONS"}
# Field-name fragments that never point at a removable child.
_NOT_CHILD_FIELDS = ("Node", "Schedule", "Curve", "Design_Specification", "Zone_Name", "Zone_or_ZoneList",
                     "Fluid", "AirLoop_Name", "Loop_Name")

_WATER_COILS = {"COIL:HEATING:WATER", "COIL:COOLING:WATER", "COIL:COOLING:WATER:DETAILEDGEOMETRY"}
_LOOP_TYPES = {"AIRLOOPHVAC", "PLANTLOOP", "CONDENSERLOOP"}

IDEAL_LOADS = "ZoneHVAC:IdealLoadsAirSystem"


class SwapError(ValueError):
    """The requested change cannot be made safely; nothing was changed."""


# -- model access ------------------------------------------------------------------------------


def _key(obj: Any) -> str:
    return str(obj.key).upper()


def _text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _name(obj: Any) -> str:
    values = obj.fieldvalues
    if _key(obj) == "OUTDOORAIR:NODELIST":
        return ""
    return _text(values[1]) if len(values) > 1 else ""


def _field(obj: Any, field: str) -> str:
    names = list(obj.fieldnames)
    if field in names:
        index = names.index(field)
        values = obj.fieldvalues
        return _text(values[index]) if index < len(values) else ""
    return ""


def _set_field(obj: Any, field: str, value: str) -> None:
    names = list(obj.fieldnames)
    index = names.index(field)
    values = obj.fieldvalues
    while len(values) <= index:
        values.append("")
    values[index] = value


def _field_names(obj: Any) -> List[str]:
    """Field names aligned with fieldvalues, extended for long extensible lists."""
    names = list(obj.fieldnames)
    values = obj.fieldvalues
    if len(names) >= len(values):
        return names[: len(values)]
    shape = LISTS.get(_key(obj))
    for index in range(len(names), len(values)):
        if shape and index >= shape[0] and shape[0] + shape[1] <= len(names):
            names.append(names[shape[0] + (index - shape[0]) % shape[1]])
        else:
            names.append(f"Field_{index}")
    return names


def _fields(obj: Any) -> List[Tuple[int, str, str]]:
    names = _field_names(obj)
    return [(index, names[index], _text(value)) for index, value in enumerate(obj.fieldvalues) if index > 0]


def _is_node_field(field: str) -> bool:
    return "Node" in field


def _groups(obj: Any) -> List[List[str]]:
    start, size = LISTS[_key(obj)]
    values = [_text(value) for value in obj.fieldvalues[start:]]
    while values and not values[-1]:
        values.pop()
    groups = [values[i:i + size] for i in range(0, len(values), size)]
    return [group + [""] * (size - len(group)) for group in groups]


def _set_groups(obj: Any, groups: Sequence[Sequence[str]]) -> None:
    start, _ = LISTS[_key(obj)]
    flat = [value for group in groups for value in group]
    while flat and not flat[-1]:
        flat.pop()
    values = obj.fieldvalues
    values[start:] = flat


class _Model:
    """Indexes of one IDF, rebuilt after each structural change."""

    def __init__(self, idf: Any):
        self.idf = idf
        self.refresh()

    def refresh(self) -> None:
        self.objects: List[Any] = []
        for key in list(self.idf.idfobjects.keys()):
            self.objects.extend(self.idf.idfobjects[key])
        self.by_name: Dict[str, List[Any]] = {}
        self.refs: Dict[str, List[Any]] = {}
        for obj in self.objects:
            name = _name(obj)
            if name:
                self.by_name.setdefault(name.upper(), []).append(obj)
            seen = set()
            for _, _, value in _fields(obj):
                upper = value.upper()
                if value and upper not in seen:
                    seen.add(upper)
                    self.refs.setdefault(upper, []).append(obj)

    def all(self, key: str) -> List[Any]:
        return list(self.idf.idfobjects.get(key.upper(), []) if hasattr(self.idf.idfobjects, "get")
                    else self.idf.idfobjects[key.upper()])

    def get(self, key: str, name: str) -> Optional[Any]:
        for obj in self.by_name.get(_text(name).upper(), []):
            if _key(obj) == key.upper():
                return obj
        return None

    def named(self, name: str) -> List[Any]:
        return list(self.by_name.get(_text(name).upper(), []))

    def nodes_of(self, name: str) -> List[str]:
        """A node name, or the nodes of the NodeList with that name."""
        if not name:
            return []
        node_list = self.get("NodeList", name)
        if node_list is not None:
            return [group[0] for group in _groups(node_list) if group[0]]
        return [name]

    def node_values(self, obj: Any) -> List[str]:
        nodes: List[str] = []
        if _key(obj) in _NODE_LISTS:
            return [group[0] for group in _groups(obj) if group[0]]
        for _, field, value in _fields(obj):
            if value and _is_node_field(field):
                nodes.extend(self.nodes_of(value))
        return nodes

    def referrers(self, name: str, skip: Any = None) -> List[Any]:
        """Objects with a field equal to ``name`` (the index is as of the last refresh)."""
        return [obj for obj in self.refs.get(_text(name).upper(), []) if obj is not skip]


def _upper_set(values: Iterable[str]) -> Set[str]:
    return {_text(value).upper() for value in values if _text(value)}


def _zone_lists(model: _Model, zone: str) -> List[str]:
    names = []
    for zone_list in model.all("ZoneList"):
        if zone.upper() in _upper_set(zone_list.fieldvalues[2:]):
            names.append(_name(zone_list))
    return names


def _thermostat_for(model: _Model, zone: str) -> Optional[Any]:
    targets = {zone.upper(), *(name.upper() for name in _zone_lists(model, zone))}
    for thermostat in model.all("ZoneControl:Thermostat"):
        zone_field = _field(thermostat, "Zone_or_ZoneList_Name")
        if zone_field.upper() in targets:
            return thermostat
    return None


# -- check -------------------------------------------------------------------------------------


def _issue(severity: str, check: str, obj: Any, message: str) -> Dict[str, str]:
    return {"severity": severity, "check": check, "object_type": str(obj.key) if obj is not None else "",
            "object_name": _name(obj) if obj is not None else "", "message": message}


def _branch_components(branch: Any) -> List[List[str]]:
    return [group for group in _groups(branch) if group[0] or group[1]]


def _demand_branch_list(model: "_Model", loop: Any) -> Optional[Any]:
    name = _field(loop, "Demand_Side_Branch_List_Name") or _field(loop, "Condenser_Demand_Side_Branch_List_Name")
    return model.get("BranchList", name)


def _air_loop_component_names(model: _Model) -> Set[str]:
    """Names of components on air loop branches and in outdoor air systems."""
    names: Set[str] = set()
    for loop in model.all("AirLoopHVAC"):
        branch_list = model.get("BranchList", _field(loop, "Branch_List_Name"))
        for group in _groups(branch_list) if branch_list is not None else []:
            branch = model.get("Branch", group[0])
            for component in _branch_components(branch) if branch is not None else []:
                names.add(component[1].upper())
    for equipment_list in model.all("AirLoopHVAC:OutdoorAirSystem:EquipmentList"):
        names.update(group[1].upper() for group in _groups(equipment_list) if group[1])
    return names


def hvac_check(idf: Any) -> Dict[str, Any]:
    """Find broken HVAC connections. Errors stop a run or silently skip equipment; warnings may."""
    model = _Model(idf)
    issues: List[Dict[str, str]] = []
    zones = {_name(zone).upper(): _name(zone) for zone in model.all("Zone")}

    # Zone equipment and thermostats.
    connections = model.all("ZoneHVAC:EquipmentConnections")
    for connection in connections:
        zone = _field(connection, "Zone_Name")
        if zone.upper() not in zones:
            issues.append(_issue("error", "zone_equipment", connection, f"Zone '{zone}' does not exist."))
            continue
        inlets = _upper_set(model.nodes_of(_field(connection, "Zone_Air_Inlet_Node_or_NodeList_Name")))
        list_name = _field(connection, "Zone_Conditioning_Equipment_List_Name")
        equipment_list = model.get("ZoneHVAC:EquipmentList", list_name)
        if equipment_list is None:
            issues.append(_issue("error", "zone_equipment", connection,
                                 f"Zone '{zone}' names equipment list '{list_name}', which does not exist."))
            continue
        groups = [group for group in _groups(equipment_list) if group[1]]
        if not groups:
            issues.append(_issue("error", "zone_equipment", equipment_list, f"Zone '{zone}' has an empty equipment list."))
        for group in groups:
            equipment = model.get(group[0], group[1])
            if equipment is None:
                issues.append(_issue("error", "zone_equipment", equipment_list,
                                     f"Zone '{zone}' lists {group[0]} '{group[1]}', which does not exist."))
                continue
            supply = _equipment_supply_nodes(model, equipment)
            if supply and not _upper_set(supply) & inlets:
                issues.append(_issue("error", "zone_equipment", equipment,
                                     f"Supplies air to node(s) {', '.join(supply)}, which are not inlets of zone '{zone}'."))
        if _thermostat_for(model, zone) is None and any(
            not group[0].upper().startswith(("FAN:ZONEEXHAUST", "ZONEHVAC:BASEBOARD")) for group in groups
        ):
            issues.append(_issue("warning", "thermostat", connection,
                                 f"Zone '{zone}' has HVAC equipment but no ZoneControl:Thermostat, so it is not conditioned."))

    listed = {group[1].upper() for equipment_list in model.all("ZoneHVAC:EquipmentList")
              for group in _groups(equipment_list) if group[1]}
    for unit in model.all("ZoneHVAC:AirDistributionUnit"):
        if _name(unit).upper() not in listed:
            issues.append(_issue("warning", "zone_equipment", unit, "Not in any zone equipment list, so it serves no zone."))
        terminal_type = _field(unit, "Air_Terminal_Object_Type")
        terminal_name = _field(unit, "Air_Terminal_Name")
        if model.get(terminal_type, terminal_name) is None:
            issues.append(_issue("error", "zone_equipment", unit, f"Its terminal {terminal_type} '{terminal_name}' does not exist."))

    # Branches: components exist and chain outlet to inlet.
    for branch in model.all("Branch"):
        components = _branch_components(branch)
        for index, (kind, name, inlet, outlet) in enumerate(components):
            if model.get(kind, name) is None:
                issues.append(_issue("error", "branch", branch, f"Component {kind} '{name}' does not exist."))
            if index + 1 < len(components):
                next_inlet = components[index + 1][2]
                if outlet.upper() != next_inlet.upper():
                    issues.append(_issue("error", "branch", branch,
                                         f"'{name}' outlet node '{outlet}' does not match the next component's inlet '{next_inlet}'."))

    # Water coils: on a plant branch, and controlled when on an air loop.
    on_branches = {component[1].upper() for branch in model.all("Branch") for component in _branch_components(branch)}
    air_loop_parts = _air_loop_component_names(model)
    actuators = {_field(controller, "Actuator_Node_Name").upper(): controller
                 for controller in model.all("Controller:WaterCoil")}
    water_inlets: Set[str] = set()
    for key in sorted(_WATER_COILS):
        for coil in model.all(key):
            inlet = _field(coil, "Water_Inlet_Node_Name")
            water_inlets.add(inlet.upper())
            if _name(coil).upper() not in on_branches:
                issues.append(_issue("error", "water_coil", coil, "Not on any plant loop branch, so it gets no water."))
            if _name(coil).upper() in air_loop_parts and inlet.upper() not in actuators:
                issues.append(_issue("error", "water_coil", coil,
                                     f"On an air loop but no Controller:WaterCoil actuates its water inlet node '{inlet}'."))
    controller_lists = {group[1].upper() for controller_list in model.all("AirLoopHVAC:ControllerList")
                        for group in _groups(controller_list) if group[1]}
    for node, controller in actuators.items():
        if node not in water_inlets:
            issues.append(_issue("error", "water_coil", controller,
                                 f"Actuator node '{_field(controller, 'Actuator_Node_Name')}' is not the water inlet of any water coil."))
        if _name(controller).upper() not in controller_lists:
            issues.append(_issue("warning", "water_coil", controller, "Not in any AirLoopHVAC:ControllerList, so it never runs."))

    # Setpoint managers: their nodes must be used by a component.
    used = _used_nodes(model, exclude_setpoint_managers=True)
    managers = [obj for obj in model.objects if _key(obj).startswith("SETPOINTMANAGER:")]
    for manager in managers:
        target = _field(manager, "Setpoint_Node_or_NodeList_Name")
        missing = [node for node in model.nodes_of(target) if node.upper() not in used]
        if missing:
            issues.append(_issue("error", "setpoint_manager", manager,
                                 f"Setpoint node(s) {', '.join(missing)} are not used by any component."))

    errors = sum(1 for issue in issues if issue["severity"] == "error")
    return {
        "ok": errors == 0,
        "counts": {"errors": errors, "warnings": len(issues) - errors},
        "checked": {
            "zones_with_equipment": len(connections),
            "branches": len(model.all("Branch")),
            "water_coils": sum(len(model.all(key)) for key in _WATER_COILS),
            "setpoint_managers": len(managers),
        },
        "issues": issues,
    }


def _equipment_supply_nodes(model: _Model, equipment: Any) -> List[str]:
    """The node(s) through which zone equipment supplies air to the zone (none for exhaust fans)."""
    if _key(equipment).startswith("FAN:"):
        return []
    for field in ("Air_Distribution_Unit_Outlet_Node_Name", "Zone_Supply_Air_Node_Name", "Air_Outlet_Node_Name",
                  "Supply_Air_Outlet_Node_Name"):
        value = _field(equipment, field)
        if value:
            return model.nodes_of(value)
    return []


def _used_nodes(model: _Model, exclude_setpoint_managers: bool, skip: Set[int] = frozenset()) -> Set[str]:
    used: Set[str] = set()
    for obj in model.objects:
        key = _key(obj)
        if id(obj) in skip or key in _NODE_LISTS:
            continue
        if exclude_setpoint_managers and key.startswith("SETPOINTMANAGER:"):
            continue
        used.update(node.upper() for node in model.node_values(obj))
    return used


# -- removal engine ----------------------------------------------------------------------------


class _Removal:
    """Collect what goes, close over what only it uses, then edit and delete."""

    def __init__(self, model: _Model):
        self.model = model
        self.remove: Dict[int, Any] = {}
        self.edits: List[str] = []
        self.warnings: List[str] = []
        self.zones_without_equipment: List[str] = []
        self.kept: Dict[str, Set[str]] = {}

    def add(self, obj: Optional[Any]) -> None:
        if obj is not None:
            self.remove[id(obj)] = obj

    def removing(self, obj: Any) -> bool:
        return id(obj) in self.remove

    def close(self) -> None:
        """Add children that only removed objects (or branches) use."""
        changed = True
        while changed:
            changed = False
            for obj in list(self.remove.values()):
                for _, field, value in _fields(obj):
                    if not value or not field.endswith("Name") or any(part in field for part in _NOT_CHILD_FIELDS):
                        continue
                    for child in self.model.named(value):
                        key = _key(child)
                        if self.removing(child) or key in _NOT_CHILDREN or not key.startswith(_HVAC_PREFIXES):
                            continue
                        if key in _LOOP_TYPES:
                            continue
                        others = [ref for ref in self.model.referrers(value, skip=child)
                                  if not self.removing(ref) and _key(ref) != "BRANCH"]
                        if not others:
                            self.add(child)
                            changed = True
                            self.kept.pop(f"{child.key} '{_name(child)}'", None)
                        else:
                            self.kept[f"{child.key} '{_name(child)}'"] = {f"{ref.key} '{_name(ref) or ref.key}'" for ref in others}

    def removed_nodes(self) -> Set[str]:
        nodes: Set[str] = set()
        for obj in self.remove.values():
            nodes.update(node.upper() for node in self.model.node_values(obj))
        return nodes

    def prune_branches(self) -> None:
        """Remove surviving branches that only carried removed components (and pipes)."""
        removed = {(_key(obj), _name(obj).upper()) for obj in self.remove.values()}
        for branch in self.model.all("Branch"):
            if self.removing(branch):
                continue
            components = _branch_components(branch)
            hits = [c for c in components if (c[0].upper(), c[1].upper()) in removed]
            if not hits:
                continue
            others = [c for c in components if (c[0].upper(), c[1].upper()) not in removed
                      and not c[0].upper().startswith(("PIPE:", "DUCT"))]
            if others:
                names = ", ".join(f"{c[0]} '{c[1]}'" for c in others)
                raise SwapError(f"Branch '{_name(branch)}' also carries {names}; edit it before removing "
                                f"{', '.join(c[1] for c in hits)}.")
            for connector_key, main_field in (("Connector:Splitter", "Inlet_Branch_Name"),
                                              ("Connector:Mixer", "Outlet_Branch_Name")):
                for connector in self.model.all(connector_key):
                    if not self.removing(connector) and _field(connector, main_field).upper() == _name(branch).upper():
                        raise SwapError(f"Branch '{_name(branch)}' is the main branch of {connector_key} "
                                        f"'{_name(connector)}'; remove its loop instead.")
            self.add(branch)
            for component in components:
                if component[0].upper().startswith(("PIPE:", "DUCT")):
                    pipe = self.model.get(component[0], component[1])
                    if pipe is not None and len(self.model.referrers(component[1], skip=pipe)) <= 1:
                        self.add(pipe)

    def drop_controllers(self) -> None:
        """Remove water coil controllers whose coil goes."""
        gone = self.removed_nodes()
        survivors = _used_nodes(self.model, exclude_setpoint_managers=True, skip=set(self.remove))
        for controller in self.model.all("Controller:WaterCoil"):
            node = _field(controller, "Actuator_Node_Name").upper()
            if not self.removing(controller) and node in gone and node not in survivors:
                self.add(controller)

    def edit_lists(self) -> None:
        """Drop removed objects from the lists that name them; remove lists left empty."""
        removed_names = {_name(obj).upper() for obj in self.remove.values() if _name(obj)}
        changed = True
        while changed:
            changed = False
            for key, position in _NAME_IN_GROUP.items():
                for container in self.model.all(key):
                    if self.removing(container):
                        continue
                    groups = _groups(container)
                    kept = [g for g in groups if g[position].upper() not in removed_names]
                    if len(kept) == len(groups):
                        continue
                    if kept:
                        _set_groups(container, kept)
                        self.edits.append(f"{container.key} '{_name(container)}': removed "
                                          f"{', '.join(g[position] for g in groups if g not in kept)}")
                    else:
                        self._remove_empty(container)
                        removed_names.add(_name(container).upper())
                        changed = True
            for key in ("Connector:Splitter", "Connector:Mixer"):
                for connector in self.model.all(key):
                    if self.removing(connector):
                        continue
                    groups = _groups(connector)
                    kept = [g for g in groups if g[0].upper() not in removed_names]
                    if len(kept) != len(groups):
                        if not kept:
                            raise SwapError(f"{key} '{_name(connector)}' would have no branches left.")
                        _set_groups(connector, kept)
                        self.edits.append(f"{key} '{_name(connector)}': removed "
                                          f"{', '.join(g[0] for g in groups if g not in kept)}")

    def _remove_empty(self, container: Any) -> None:
        key = _key(container)
        if key == "ZONEHVAC:EQUIPMENTLIST":
            for connection in self.model.all("ZoneHVAC:EquipmentConnections"):
                if _field(connection, "Zone_Conditioning_Equipment_List_Name").upper() == _name(container).upper():
                    self.add(connection)
                    self.zones_without_equipment.append(_field(connection, "Zone_Name"))
            self.add(container)
            return
        self.add(container)
        # Clear optional fields that named the list (controller and availability lists).
        for referrer in self.model.referrers(_name(container), skip=container):
            if self.removing(referrer):
                continue
            for index, field, value in _fields(referrer):
                if value.upper() == _name(container).upper() and field in (
                    "Controller_List_Name", "Availability_Manager_List_Name"
                ):
                    referrer.fieldvalues[index] = ""
                    self.edits.append(f"{referrer.key} '{_name(referrer)}': cleared {field}")

    def prune_nodes(self, gone: Set[str]) -> None:
        """Drop nodes that only removed objects used from node lists and setpoint managers."""
        self.model.refresh()
        survivors = _used_nodes(self.model, exclude_setpoint_managers=True, skip=set(self.remove))
        dead = gone - survivors
        if not dead:
            return
        for manager in [obj for obj in self.model.objects if _key(obj).startswith("SETPOINTMANAGER:")]:
            if self.removing(manager):
                continue
            target = _field(manager, "Setpoint_Node_or_NodeList_Name")
            nodes = self.model.nodes_of(target)
            if nodes and all(node.upper() in dead for node in nodes):
                self.add(manager)
                node_list = self.model.get("NodeList", target)
                if node_list is not None and len(self.model.referrers(target, skip=node_list)) <= 1:
                    self.add(node_list)
        for key in sorted(_NODE_LISTS):
            for node_list in self.model.all(key):
                if self.removing(node_list):
                    continue
                groups = _groups(node_list)
                kept = [g for g in groups if g[0].upper() not in dead]
                if len(kept) == len(groups):
                    continue
                label = _name(node_list) or key
                if kept:
                    _set_groups(node_list, kept)
                    self.edits.append(f"{node_list.key} '{label}': removed {', '.join(g[0] for g in groups if g not in kept)}")
                else:
                    self.add(node_list)
        # Node lists emptied above may themselves sit in an OutdoorAir:NodeList.
        removed_lists = {_name(obj).upper() for obj in self.remove.values() if _key(obj) == "NODELIST"}
        for outdoor in self.model.all("OutdoorAir:NodeList"):
            if self.removing(outdoor):
                continue
            groups = _groups(outdoor)
            kept = [g for g in groups if g[0].upper() not in removed_lists]
            if len(kept) != len(groups):
                if kept:
                    _set_groups(outdoor, kept)
                else:
                    self.add(outdoor)
        for connection in self.model.all("ZoneHVAC:EquipmentConnections"):
            if self.removing(connection):
                continue
            for field in ("Zone_Air_Inlet_Node_or_NodeList_Name", "Zone_Air_Exhaust_Node_or_NodeList_Name",
                          "Zone_Return_Air_Node_or_NodeList_Name"):
                value = _field(connection, field)
                if value and self.model.get("NodeList", value) is None and value.upper() in dead:
                    _set_field(connection, field, "")
                    self.edits.append(f"ZoneHVAC:EquipmentConnections '{_field(connection, 'Zone_Name')}': cleared {field}")

    def finish(self) -> Tuple[Dict[str, List[str]], Set[str]]:
        gone = self.removed_nodes()
        removed: Dict[str, List[str]] = {}
        for obj in self.remove.values():
            removed.setdefault(str(obj.key), []).append(_name(obj) or "(unnamed)")
        removed_names = {_name(obj).upper() for obj in self.remove.values() if _name(obj)}
        kept = [f"{child} (named by {', '.join(sorted(refs)[:2])})" for child, refs in sorted(self.kept.items())
                if not any(f"{obj.key} '{_name(obj)}'" == child for obj in self.remove.values())]
        if kept:
            shown = "; ".join(kept[:10]) + (f"; and {len(kept) - 10} more" if len(kept) > 10 else "")
            self.warnings.append(f"Kept because other objects still use them: {shown}.")
        for obj in list(self.remove.values()):
            self.model.idf.removeidfobject(obj)
        self.model.refresh()
        self._warn_dangling(removed_names - set(self.model.by_name))
        return {key: sorted(names) for key, names in sorted(removed.items())}, gone

    def _warn_dangling(self, removed_names: Set[str]) -> None:
        """Warn about kept objects that still name something removed (EMS, AirflowNetwork, ...)."""
        dangling = []
        for name in sorted(removed_names):
            for obj in self.model.refs.get(name, []):
                if _key(obj).startswith("OUTPUT:"):
                    continue
                fields = [field for _, field, value in _fields(obj) if value.upper() == name and not _is_node_field(field)]
                if fields:
                    dangling.append(f"{obj.key} '{_name(obj)}' ({fields[0]})")
        if dangling:
            shown = ", ".join(dangling[:10]) + (f" and {len(dangling) - 10} more" if len(dangling) > 10 else "")
            self.warnings.append(f"Still referring to removed objects: {shown}. Update or remove them before running.")


def _refuse_airflow_network_distribution(model: _Model, change: str) -> None:
    """EnergyPlus stops when AirflowNetwork distribution names HVAC that a swap removes."""
    for control in model.all("AirflowNetwork:SimulationControl"):
        value = _field(control, "AirflowNetwork_Control")
        if "WITHDISTRIBUTION" in value.upper().replace(" ", ""):
            raise SwapError(
                f"AirflowNetwork:SimulationControl '{_name(control)}' is set to {value}, so its "
                f"AirflowNetwork:Distribution objects describe the air system that {change} would remove, and "
                "EnergyPlus would stop. Set AirflowNetwork Control to MultizoneWithoutDistribution and remove the "
                "AirflowNetwork:Distribution objects first."
            )


def _run_removal(removal: _Removal) -> Dict[str, Any]:
    removal.close()
    removal.prune_branches()
    removal.drop_controllers()
    removal.close()
    gone_before = removal.removed_nodes()
    removal.edit_lists()
    removal.prune_nodes(gone_before)
    removal.edit_lists()
    removed, _ = removal.finish()
    return removed


# -- detaching zones from air loops ------------------------------------------------------------


def _zone_connection(model: _Model, zone: str) -> Optional[Any]:
    for connection in model.all("ZoneHVAC:EquipmentConnections"):
        if _field(connection, "Zone_Name").upper() == zone.upper():
            return connection
    return None


def _terminal_inlets(terminal: Any) -> List[str]:
    return [value for _, field, value in _fields(terminal)
            if value and "Inlet_Node" in field and "Water" not in field and "Secondary" not in field
            and "Induced" not in field]


def _drop_from_node_lists(model: _Model, removal: _Removal, keys: Sequence[str], nodes: Set[str]) -> List[Any]:
    """Drop nodes from air path splitters/mixers/plenums; return those left with no branches."""
    emptied = []
    for key in keys:
        for container in model.all(key):
            if removal.removing(container):
                continue
            groups = _groups(container)
            kept = [g for g in groups if g[0].upper() not in nodes]
            if len(kept) == len(groups):
                continue
            _set_groups(container, kept)
            removal.edits.append(f"{container.key} '{_name(container)}': removed "
                                 f"{', '.join(g[0] for g in groups if g not in kept)}")
            if not kept:
                emptied.append(container)
    return emptied


def _air_loop_for_path_component(model: _Model, component: Any) -> Optional[Any]:
    for path_key, node_field, loop_field in (
        ("AirLoopHVAC:SupplyPath", "Supply_Air_Path_Inlet_Node_Name", "Demand_Side_Inlet_Node_Names"),
        ("AirLoopHVAC:ReturnPath", "Return_Air_Path_Outlet_Node_Name", "Demand_Side_Outlet_Node_Name"),
    ):
        for path in model.all(path_key):
            if _name(component).upper() not in {g[1].upper() for g in _groups(path)}:
                continue
            node = _field(path, node_field).upper()
            for loop in model.all("AirLoopHVAC"):
                loop_nodes = _upper_set(model.nodes_of(_field(loop, loop_field)))
                if node in loop_nodes:
                    return loop
    return None


def _add_air_loop(model: _Model, removal: _Removal, loop: Any) -> None:
    """Add an air loop and its supply and return paths to the removal."""
    removal.add(loop)
    supply_nodes = _upper_set(model.nodes_of(_field(loop, "Demand_Side_Inlet_Node_Names")))
    return_node = _field(loop, "Demand_Side_Outlet_Node_Name").upper()
    for path in model.all("AirLoopHVAC:SupplyPath"):
        if _field(path, "Supply_Air_Path_Inlet_Node_Name").upper() in supply_nodes:
            removal.add(path)
            for group in _groups(path):
                removal.add(model.get(group[0], group[1]))
    for path in model.all("AirLoopHVAC:ReturnPath"):
        if _field(path, "Return_Air_Path_Outlet_Node_Name").upper() == return_node:
            removal.add(path)
            for group in _groups(path):
                removal.add(model.get(group[0], group[1]))
    for sizing in model.all("Sizing:System"):
        if _field(sizing, "AirLoop_Name").upper() == _name(loop).upper():
            removal.add(sizing)
    # Terminals fed by this loop's splitters and plenums, and the units that hold them.
    outlets: Set[str] = set()
    for obj in list(removal.remove.values()):
        if _key(obj) in ("AIRLOOPHVAC:ZONESPLITTER", "AIRLOOPHVAC:SUPPLYPLENUM"):
            outlets.update(g[0].upper() for g in _groups(obj))
    for unit in model.all("ZoneHVAC:AirDistributionUnit"):
        terminal = model.get(_field(unit, "Air_Terminal_Object_Type"), _field(unit, "Air_Terminal_Name"))
        if terminal is not None and _upper_set(_terminal_inlets(terminal)) & outlets:
            removal.add(unit)
            removal.add(terminal)


# -- public operations -------------------------------------------------------------------------


def remove_system(idf: Any, system_name: str) -> Dict[str, Any]:
    """Remove an AirLoopHVAC, PlantLoop or CondenserLoop and what only it uses."""
    model = _Model(idf)
    matches = [obj for obj in model.named(system_name) if _key(obj) in _LOOP_TYPES]
    if not matches:
        loops = sorted(_name(obj) for key in ("AirLoopHVAC", "PlantLoop", "CondenserLoop") for obj in model.all(key))
        raise SwapError(f"No AirLoopHVAC, PlantLoop or CondenserLoop named '{system_name}'. Loops: {', '.join(loops)}")
    loop = matches[0]
    removal = _Removal(model)
    if _key(loop) == "AIRLOOPHVAC":
        _refuse_airflow_network_distribution(model, f"removing AirLoopHVAC '{_name(loop)}'")
        _add_air_loop(model, removal, loop)
    else:
        _add_plant_loop(model, removal, loop)
    removed = _run_removal(removal)
    return {
        "system": {"type": str(loop.key), "name": _name(loop)},
        "removed": removed,
        "edited": removal.edits,
        "zones_left_without_equipment": sorted(removal.zones_without_equipment),
        "warnings": removal.warnings + _loops_without_demand(_Model(idf)),
    }


def _add_plant_loop(model: _Model, removal: _Removal, loop: Any) -> None:
    removal.add(loop)
    demand_list = _demand_branch_list(model, loop)
    serving = []
    for group in _groups(demand_list) if demand_list is not None else []:
        branch = model.get("Branch", group[0])
        if branch is None:
            continue
        removal.add(branch)
        for component in _branch_components(branch):
            if component[0].upper().startswith(("PIPE:", "DUCT")):
                removal.add(model.get(component[0], component[1]))
            else:
                serving.append(f"{component[0]} '{component[1]}'")
    if serving:
        raise SwapError(f"{loop.key} '{_name(loop)}' still serves {', '.join(serving)}. Remove or replace those "
                        "first (for example with apply_ideal_loads or remove_system on their air loop).")
    loop_name = _name(loop).upper()
    for sizing in model.all("Sizing:Plant"):
        if _field(sizing, "Plant_or_Condenser_Loop_Name").upper() == loop_name:
            removal.add(sizing)


def _loops_without_demand(model: _Model) -> List[str]:
    warnings = []
    for key in ("PlantLoop", "CondenserLoop"):
        for loop in model.all(key):
            demand_list = _demand_branch_list(model, loop)
            components = []
            for group in _groups(demand_list) if demand_list is not None else []:
                branch = model.get("Branch", group[0])
                components.extend(c for c in (_branch_components(branch) if branch is not None else [])
                                  if not c[0].upper().startswith(("PIPE:", "DUCT")))
            if not components:
                warnings.append(f"{key} '{_name(loop)}' now serves nothing; remove it with remove_system if it is no longer needed.")
    return warnings


def apply_ideal_loads(idf: Any, zone_names: Optional[Sequence[str]] = None, outdoor_air: str = "keep") -> Dict[str, Any]:
    """Replace the HVAC equipment of zones with ZoneHVAC:IdealLoadsAirSystem."""
    model = _Model(idf)
    connected = [_field(c, "Zone_Name") for c in model.all("ZoneHVAC:EquipmentConnections")]
    all_zones = {_name(zone).upper(): _name(zone) for zone in model.all("Zone")}
    if zone_names:
        missing = [zone for zone in zone_names if zone.upper() not in all_zones]
        if missing:
            raise SwapError(f"Zones not found: {', '.join(missing)}")
        targets = [all_zones[zone.upper()] for zone in zone_names]
    else:
        targets = connected
    if not targets:
        raise SwapError("No zones to convert: name zone_names, or the model has no zone equipment.")
    _refuse_airflow_network_distribution(model, "apply_ideal_loads")

    removal = _Removal(model)
    plan: List[Dict[str, Any]] = []
    detached_nodes: Set[str] = set()
    return_nodes: Set[str] = set()
    for zone in targets:
        connection = _zone_connection(model, zone)
        replaced = []
        if connection is not None:
            equipment_list = model.get("ZoneHVAC:EquipmentList", _field(connection, "Zone_Conditioning_Equipment_List_Name"))
            for group in _groups(equipment_list) if equipment_list is not None else []:
                if not group[1]:
                    continue
                if group[0].upper() == IDEAL_LOADS.upper():
                    raise SwapError(f"Zone '{zone}' already uses {IDEAL_LOADS} '{group[1]}'.")
                equipment = model.get(group[0], group[1])
                if group[0].upper() == "FAN:ZONEEXHAUST" and model.get(
                        "AirflowNetwork:MultiZone:Component:ZoneExhaustFan", group[1]) is not None:
                    raise SwapError(
                        f"Fan:ZoneExhaust '{group[1]}' in zone '{zone}' is also an AirflowNetwork zone exhaust fan; "
                        "EnergyPlus would stop if it were removed. Remove it from the AirflowNetwork model first."
                    )
                replaced.append(f"{group[0]} '{group[1]}'")
                removal.add(equipment)
                if equipment is not None and _key(equipment) == "ZONEHVAC:AIRDISTRIBUTIONUNIT":
                    terminal = model.get(_field(equipment, "Air_Terminal_Object_Type"), _field(equipment, "Air_Terminal_Name"))
                    removal.add(terminal)
                    if terminal is not None:
                        detached_nodes.update(n.upper() for n in _terminal_inlets(terminal))
            return_nodes.update(n.upper() for n in model.nodes_of(_field(connection, "Zone_Return_Air_Node_or_NodeList_Name")))
        plan.append({"zone": zone, "replaces": replaced, "connection": connection})

    # Detach the zones from their air loops; an air loop left with no zone goes too.
    emptied = _drop_from_node_lists(model, removal, ("AirLoopHVAC:ZoneSplitter", "AirLoopHVAC:SupplyPlenum"), detached_nodes)
    emptied += _drop_from_node_lists(model, removal, ("AirLoopHVAC:ZoneMixer", "AirLoopHVAC:ReturnPlenum"), return_nodes)
    removed_loops = []
    for component in emptied:
        loop = _air_loop_for_path_component(model, component)
        if loop is None:
            removal.warnings.append(f"{component.key} '{_name(component)}' has no inlets or outlets left; remove it.")
        elif not removal.removing(loop):
            _add_air_loop(model, removal, loop)
            removed_loops.append(_name(loop))

    # Wire each zone to a new ideal loads system.
    created = []
    for item in plan:
        zone, connection = item["zone"], item["connection"]
        system_name = f"{zone} Ideal Loads Air System"
        if model.get(IDEAL_LOADS, system_name) is not None:
            raise SwapError(f"{IDEAL_LOADS} '{system_name}' already exists.")
        if connection is None:
            list_name = f"{zone} Equipment"
            supply_node = f"{zone} Ideal Loads Supply Inlet"
            equipment_list = model.idf.newidfobject(
                "ZONEHVAC:EQUIPMENTLIST", Name=list_name, Load_Distribution_Scheme="SequentialLoad",
            )
            model.idf.newidfobject(
                "ZONEHVAC:EQUIPMENTCONNECTIONS", Zone_Name=zone, Zone_Conditioning_Equipment_List_Name=list_name,
                Zone_Air_Inlet_Node_or_NodeList_Name=supply_node, Zone_Air_Node_Name=f"{zone} Zone Air Node",
                Zone_Return_Air_Node_or_NodeList_Name=f"{zone} Ideal Loads Return Node",
            )
            created.append(f"ZoneHVAC:EquipmentConnections '{zone}'")
        else:
            equipment_list = model.get("ZoneHVAC:EquipmentList", _field(connection, "Zone_Conditioning_Equipment_List_Name"))
            if equipment_list is None:
                raise SwapError(f"Zone '{zone}' names a missing equipment list; run hvac_check.")
            inlet = _field(connection, "Zone_Air_Inlet_Node_or_NodeList_Name")
            if inlet and model.get("NodeList", inlet) is None:
                supply_node = inlet
            else:
                supply_node = f"{zone} Ideal Loads Supply Inlet"
                _set_field(connection, "Zone_Air_Inlet_Node_or_NodeList_Name", supply_node)
                _remove_exclusive_node_list(model, removal, inlet, connection)
            exhaust = _field(connection, "Zone_Air_Exhaust_Node_or_NodeList_Name")
            if exhaust:
                _set_field(connection, "Zone_Air_Exhaust_Node_or_NodeList_Name", "")
                _remove_exclusive_node_list(model, removal, exhaust, connection)
            # EnergyPlus needs a zone return node for ideal loads: it is where the system takes its air from.
            old_return = _field(connection, "Zone_Return_Air_Node_or_NodeList_Name")
            if not old_return or model.get("NodeList", old_return) is not None:
                _set_field(connection, "Zone_Return_Air_Node_or_NodeList_Name", f"{zone} Ideal Loads Return Node")
                if old_return:
                    _remove_exclusive_node_list(model, removal, old_return, connection)
            item["return_node"] = _field(connection, "Zone_Return_Air_Node_or_NodeList_Name")
        _set_groups(equipment_list, [[IDEAL_LOADS, system_name, "1", "1", "", ""]])
        fields = {"Name": system_name, "Zone_Supply_Air_Node_Name": supply_node}
        outdoor = _outdoor_air_spec(model, zone) if outdoor_air == "keep" else ""
        if outdoor:
            fields["Design_Specification_Outdoor_Air_Object_Name"] = outdoor
        model.idf.newidfobject(IDEAL_LOADS.upper(), **fields)
        created.append(f"{IDEAL_LOADS} '{system_name}'")
        item["supply_node"] = supply_node
        item["outdoor_air"] = outdoor or None
        if connection is None:
            item["return_node"] = f"{zone} Ideal Loads Return Node"

    model.refresh()
    removed = _run_removal(removal)
    after = _Model(idf)
    warnings = list(removal.warnings)
    for item in plan:
        if _thermostat_for(after, item["zone"]) is None:
            warnings.append(f"Zone '{item['zone']}' has no ZoneControl:Thermostat, so ideal loads will not condition it.")
    warnings += _loops_without_demand(after)
    return {
        "zones": [{"zone": item["zone"], "replaced": item["replaces"], "ideal_loads": f"{item['zone']} Ideal Loads Air System",
                   "supply_node": item["supply_node"], "return_node": item["return_node"],
                   "outdoor_air": item["outdoor_air"]} for item in plan],
        "removed_air_loops": sorted(removed_loops),
        "created": created,
        "removed": removed,
        "edited": removal.edits,
        "warnings": warnings,
    }


def _remove_exclusive_node_list(model: _Model, removal: _Removal, name: str, owner: Any) -> None:
    node_list = model.get("NodeList", name) if name else None
    if node_list is not None and all(ref is owner or removal.removing(ref)
                                     for ref in model.referrers(name, skip=node_list)):
        removal.add(node_list)


def _outdoor_air_spec(model: _Model, zone: str) -> str:
    targets = {zone.upper(), *(name.upper() for name in _zone_lists(model, zone))}
    for sizing in model.all("Sizing:Zone"):
        if _field(sizing, "Zone_or_ZoneList_Name").upper() in targets:
            spec = _field(sizing, "Design_Specification_Outdoor_Air_Object_Name")
            if spec:
                return spec
    return ""
