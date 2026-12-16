from typing import Any, Dict, List, Optional, Literal
import json
import logging
from hashlib import sha256
from pathlib import Path

from eppy.modeleditor import IDF

from ..utils import hvac_swap
from ..utils.hvac_controls import (
    OPERATIONS as CONTROL_OPERATIONS,
    control_capabilities,
    execute_control_operation,
    inspect_hvac_controls,
)
from ..utils.model_cache import read_only_idf, with_shared_models
from ..utils.schedule_graph import GraphScheduleControlAdapter
from ..utils import reply_summary
from ..utils.path_utils import saved_file_reply

logger = logging.getLogger(__name__)


PARAMETERS = ("COP", "HE", "FAN")
GENERIC_CONTROL_PARAMETERS = {
    "heating_setpoint": "heating_setpoint_delta",
    "cooling_setpoint": "cooling_setpoint_delta",
    "outdoor_air_flow": "outdoor_air_flow_adjustment",
    "economizer_control": "economizer_control",
}


def _require_owned_parameter(parameter: Optional[str]) -> str:
    normalized = parameter.strip().upper() if isinstance(parameter, str) else ""
    if normalized not in PARAMETERS:
        raise ValueError(
            "hvac_manager supports semantic parameters: " + ", ".join(PARAMETERS)
        )
    return normalized


def _tag_parameter_response(payload: Dict[str, Any], action: str) -> Dict[str, Any]:
    result = dict(payload)
    result["tool"] = "hvac_manager"
    result["manager"] = "hvac_manager"
    result["action"] = action
    return result


@with_shared_models
def _parameter_capabilities(ep_manager: Any, idf_path: Optional[str]) -> Dict[str, Any]:
    payload = ep_manager.parameter_capabilities(idf_path, list(PARAMETERS))
    result = _tag_parameter_response(payload, "parameter_capabilities")
    for detail in result.get("parameters", {}).values():
        detail["tool"] = "hvac_manager"
        detail["manager"] = "hvac_manager"
        detail["action"] = "adjust_percentage"
        detail["absolute_set"]["tool"] = "hvac_manager"
        detail["absolute_set"]["manager"] = "hvac_manager"
        detail["absolute_set"]["action"] = "set_parameter"
    if idf_path and hasattr(ep_manager, "_resolve_idf_path"):
        resolved = ep_manager._resolve_idf_path(idf_path)
        ep_manager._assert_simulation_version_matches(resolved)
        source_hash = sha256(Path(resolved).read_bytes()).hexdigest()
        controls = control_capabilities(read_only_idf(resolved), schedule_adapter=GraphScheduleControlAdapter())
        for parameter, operation in GENERIC_CONTROL_PARAMETERS.items():
            detail = dict(controls["operations"][operation])
            detail.update({
                "parameter": parameter,
                "operation": operation,
                "tool": "hvac_manager",
                "manager": "hvac_manager",
                "action": operation,
                "capability_action": "parameter_capabilities",
                "inspect_action": "inspect_controls",
                "required_args": ["idf_path", "value", "output_path"],
                "returns": ["output_file", "before", "after", "changes", "skipped", "ambiguous"],
                "operations": [operation],
                "applicable_field_count": detail.get("applicable_target_count", 0),
                "input_file": resolved,
                "input_sha256": source_hash,
            })
            result["parameters"][parameter] = detail
    else:
        for parameter, operation in GENERIC_CONTROL_PARAMETERS.items():
            result["parameters"][parameter] = {
                "parameter": parameter,
                "operation": operation,
                "tool": "hvac_manager",
                "manager": "hvac_manager",
                "action": operation,
                "capability_action": "parameter_capabilities",
                "inspect_action": "inspect_controls",
                "coverage": "unverified",
                "supported": False,
                "required_args": ["idf_path", "value", "output_path"],
                "returns": ["output_file", "before", "after", "changes", "skipped", "ambiguous"],
                "operations": [operation],
                "applicable_field_count": 0,
            }
    return result


def _with_saved_file_fields(text: str, config: Any) -> str:
    """Add workspace_path and how_to_open to a reply that names a saved output_file."""
    try:
        reply = json.loads(text)
    except (TypeError, ValueError):
        return text
    output_file = reply.get("output_file") if isinstance(reply, dict) else None
    if not reply.get("success") or not output_file or not Path(output_file).is_file():
        return text
    fields = saved_file_reply(config, output_file)
    reply["workspace_path"] = fields["workspace_path"]
    reply["how_to_open"] = fields["how_to_open"]
    return json.dumps(reply, indent=2)


SWAP_ACTIONS = ("apply_ideal_loads", "remove_system")


def _swap_operation(
    ep_manager: Any,
    action: str,
    idf_path: str,
    output_path: Optional[str],
    mode: str,
    zone_names: Optional[List[str]],
    loop_name: Optional[str],
    outdoor_air: str,
    expected_model_sha256: Optional[str],
) -> Dict[str, Any]:
    """Plan an HVAC swap on a fresh parse; in apply mode save it to a new file."""
    resolved = ep_manager._resolve_idf_path(idf_path)
    ep_manager._assert_simulation_version_matches(resolved)
    source_hash = sha256(Path(resolved).read_bytes()).hexdigest()
    reply: Dict[str, Any] = {
        "tool": "hvac_manager", "manager": "hvac_manager", "action": action, "mode": mode,
        "input_file": resolved, "input_sha256": source_hash,
    }
    target = Path(output_path).expanduser().resolve() if output_path else None
    if mode == "apply":
        if target is None:
            return {**reply, "success": False, "error": "output_path is required for apply mode"}
        if target == Path(resolved).expanduser().resolve():
            return {**reply, "success": False, "error": "output_path must differ from the input model"}
    if expected_model_sha256 and expected_model_sha256 != source_hash:
        return {**reply, "success": False,
                "error": "The model changed since it was inspected (input_sha256 differs from expected_model_sha256)."}
    if action == "remove_system" and not loop_name:
        return {**reply, "success": False, "error": "Missing required parameter: loop_name"}
    idf = IDF(resolved)
    try:
        if action == "apply_ideal_loads":
            result = hvac_swap.apply_ideal_loads(idf, zone_names, outdoor_air=outdoor_air)
        else:
            result = hvac_swap.remove_system(idf, loop_name)
    except hvac_swap.SwapError as exc:
        return {**reply, "success": False, "error": str(exc)}
    check = hvac_swap.hvac_check(idf)
    reply.update(result)
    reply["check_after"] = {"ok": check["ok"], "counts": check["counts"], "issues": check["issues"][:20]}
    reply["success"] = True
    if mode == "apply":
        target.parent.mkdir(parents=True, exist_ok=True)
        idf.save(str(target))
        reply["output_file"] = str(target)
        reply["output_sha256"] = sha256(target.read_bytes()).hexdigest()
    else:
        reply["next_step"] = "Review the plan, then call again with mode='apply' and an output_path."
    return reply


def register(mcp: Any, ep_manager: Any, config: Any) -> None:
    logger.info("domains.hvac.register starting")
    @mcp.tool()
    async def hvac_manager(
        action: Literal[
            "discover", "topology", "visualize", "capabilities",
            "parameter_capabilities", "inspect_parameter", "adjust_percentage", "set_parameter",
            "control_capabilities", "inspect_controls",
            "heating_setpoint_delta", "cooling_setpoint_delta",
            "availability_schedule_adjustment", "outdoor_air_flow_adjustment",
            "economizer_control",
            "hvac_check", "apply_ideal_loads", "remove_system",
        ],
        idf_path: Optional[str] = None,
        loop_name: Optional[str] = None,
        loop_names: Optional[List[str]] = None,
        output_path: Optional[str] = None,
        image_format: str = "html",
        show_legend: bool = True,
        # Semantic parameter operations
        parameter: Optional[str] = None,
        value: Any = None,
        target_ids: Optional[List[str]] = None,
        assignments: Optional[Dict[str, float]] = None,
        expected_model_sha256: Optional[str] = None,
        mode: Literal["dry_run", "apply"] = "dry_run",
        scope: Literal["building", "zones"] = "building",
        zone_names: Optional[List[str]] = None,
        clone_on_write: bool = True,
        deadband_c: float = 1.0,
        setpoint_bounds_c: Optional[List[float]] = None,
        detail: Literal["summary", "full"] = "summary",
        outdoor_air: Literal["keep", "none"] = "keep",
    ) -> str:
        """
        HVAC domain manager (unified).

        - discover: list loops and components
        - inspect_controls: thermostat, availability, outdoor-air and economizer
          coverage. By default (detail="summary") targets are counts by role and
          type, and skipped/ambiguous problems are kept; detail="full" lists every
          target and shared relationship.
        - topology: supply- and demand-side branches, components, connectors
          and inlet/outlet nodes of air, plant and condenser loops. Read one
          loop with loop_name (the reply is that loop's topology, as before),
          several with loop_names (a list), or every loop in the model by
          giving neither. With loop_names or no names, the reply has "loops"
          (one topology per loop) and "connections": the components that sit
          in two of those loops, such as an air loop's water coil on the
          chilled-water loop's demand side, a terminal's reheat coil on the
          hot-water loop, or a chiller between plant and condenser loops.
          Unknown names are listed in "not_found" with "available_loops".
        - visualize: draw loop topology and return the file path. The default
          image_format html is a self-contained page (clickable supply/demand
          frames, node tooltips, a component table) that draws every loop when
          loop_name is omitted. png/jpg/pdf/svg use Graphviz for an image of one
          loop (loop_name or the first loop); if Graphviz cannot run, an HTML
          diagram is written and fallback_reason says why.
        - hvac_check: find broken HVAC connections (zone equipment that is
          missing or does not feed its zone, zones without thermostats,
          branches that do not chain, water coils off any plant loop or
          without a controller, setpoint managers on unused nodes)
        - apply_ideal_loads: replace all equipment of zone_names (default: every
          zone with equipment) with ZoneHVAC:IdealLoadsAirSystem, keeping each
          zone's outdoor air spec unless outdoor_air="none". Detaches the zones
          from their air loops and removes an air loop left serving no zone.
          Plant loops stay; a warning names any left serving nothing.
        - remove_system: remove the AirLoopHVAC, PlantLoop or CondenserLoop
          named by loop_name with everything only it uses. Refuses a plant
          loop that still serves coils.
          Both swaps default to mode="dry_run" (nothing written); mode="apply"
          saves to output_path, which must differ from idf_path. Replies list
          what was removed, created and edited, warnings, and check_after.
        - capabilities: enumerate actions
        """
        try:
            if action == "capabilities":
                return (
                    '{"tool":"hvac_manager","actions":[{"name":"discover","required":["idf_path"]},{"name":"topology","required":["idf_path"],"optional":["loop_name","loop_names"]},{"name":"visualize","required":["idf_path"],"optional":["loop_name","output_path","image_format","show_legend"]},{"name":"parameter_capabilities","required":[],"optional":["idf_path"]},{"name":"inspect_parameter","required":["idf_path","parameter"]},{"name":"adjust_percentage","required":["idf_path","parameter","value","output_path"]},{"name":"set_parameter","required":["idf_path","parameter","output_path"],"optional":["value","target_ids","assignments","expected_model_sha256"]},{"name":"control_capabilities","required":["idf_path"]},{"name":"inspect_controls","required":["idf_path"]},{"name":"heating_setpoint_delta","required":["idf_path","value"]},{"name":"cooling_setpoint_delta","required":["idf_path","value"]},{"name":"availability_schedule_adjustment","required":["idf_path","value"]},{"name":"outdoor_air_flow_adjustment","required":["idf_path","value"]},{"name":"economizer_control","required":["idf_path","value"]},{"name":"hvac_check","required":["idf_path"]},{"name":"apply_ideal_loads","required":["idf_path"],"optional":["zone_names","outdoor_air","mode","output_path","expected_model_sha256"]},{"name":"remove_system","required":["idf_path","loop_name"],"optional":["mode","output_path","expected_model_sha256"]}]}'
                )
            if action == "parameter_capabilities":
                return json.dumps(_parameter_capabilities(ep_manager, idf_path), indent=2)
            if not idf_path:
                return "Missing required parameter: idf_path"
            if action == "hvac_check":
                resolved = ep_manager._resolve_idf_path(idf_path)
                report = hvac_swap.hvac_check(IDF(resolved))
                report.update({"success": True, "tool": "hvac_manager", "action": action, "input_file": resolved})
                return json.dumps(report, indent=2)
            if action in SWAP_ACTIONS:
                return json.dumps(_swap_operation(
                    ep_manager, action, idf_path, output_path, mode, zone_names, loop_name, outdoor_air,
                    expected_model_sha256,
                ), indent=2)
            if action in {"control_capabilities", "inspect_controls"}:
                resolved = ep_manager._resolve_idf_path(idf_path)
                ep_manager._assert_simulation_version_matches(resolved)
                idf = IDF(resolved)
                adapter = GraphScheduleControlAdapter()
                payload = (
                    control_capabilities(idf, schedule_adapter=adapter, deadband_c=deadband_c)
                    if action == "control_capabilities"
                    else inspect_hvac_controls(idf, schedule_adapter=adapter, deadband_c=deadband_c)
                )
                payload.update({
                    "success": True,
                    "tool": "hvac_manager",
                    "manager": "hvac_manager",
                    "action": action,
                    "input_file": resolved,
                    "input_sha256": sha256(Path(resolved).read_bytes()).hexdigest(),
                    "mode": "inspect",
                })
                if action == "inspect_controls" and detail != "full":
                    payload = reply_summary.hvac_controls(payload)
                return json.dumps(payload, indent=2)
            if action in CONTROL_OPERATIONS:
                if value is None:
                    return json.dumps({"success": False, "error": "Missing required parameter: value"})
                bounds = tuple(setpoint_bounds_c or [-60.0, 60.0])
                if len(bounds) != 2:
                    return json.dumps({"success": False, "error": "setpoint_bounds_c must contain two values"})
                resolved = ep_manager._resolve_idf_path(idf_path)
                ep_manager._assert_simulation_version_matches(resolved)
                payload = execute_control_operation(
                    resolved,
                    output_path,
                    action,
                    value,
                    idf_loader=IDF,
                    schedule_adapter=GraphScheduleControlAdapter(),
                    scope=scope,
                    zone_names=zone_names,
                    clone_on_write=clone_on_write,
                    deadband_c=deadband_c,
                    setpoint_bounds_c=(float(bounds[0]), float(bounds[1])),
                    expected_model_sha256=expected_model_sha256,
                    dry_run=mode == "dry_run",
                )
                payload.update({"tool": "hvac_manager", "manager": "hvac_manager", "action": action})
                return json.dumps(payload, indent=2)
            if action == "inspect_parameter":
                normalized = _require_owned_parameter(parameter)
                return json.dumps(_tag_parameter_response(
                    ep_manager.inspect_parameter(idf_path, normalized), action
                ), indent=2)
            if action == "adjust_percentage":
                normalized = _require_owned_parameter(parameter)
                if value is None or not output_path:
                    return json.dumps({"error": "Missing required parameters: idf_path, parameter, value, output_path"})
                return json.dumps(_tag_parameter_response(
                    ep_manager.adjust_parameter_percentage(
                        idf_path, normalized, value, output_path, expected_model_sha256, mode
                    ), action
                ), indent=2)
            if action == "set_parameter":
                normalized = _require_owned_parameter(parameter)
                if not output_path or (value is None and assignments is None):
                    return json.dumps({"error": "Missing required parameters: idf_path, parameter, value or assignments, output_path"})
                return json.dumps(_tag_parameter_response(
                    ep_manager.set_parameter(
                        idf_path, normalized, value, output_path, target_ids,
                        assignments, expected_model_sha256, mode,
                    ), action
                ), indent=2)
            if action == "discover":
                return ep_manager.discover_hvac_loops(idf_path)
            if action == "topology":
                return hvac_topology(ep_manager, idf_path, loop_name, loop_names)
            if action == "visualize":
                text = ep_manager.visualize_loop_diagram(idf_path, loop_name, output_path, image_format, show_legend)
                return _with_saved_file_fields(text, config)
            return f"Unsupported action: {action}"
        except FileNotFoundError as e:
            logger.warning(f"HVAC file not found: {str(e)}")
            return f"File not found: {str(e)}"
        except Exception as e:
            logger.error(f"hvac_manager error: {str(e)}")
            return f"Error in hvac_manager: {str(e)}"
    logger.info("domains.hvac.register complete: hvac_manager available")


# --- Reusable domain helpers (importable by orchestrators) ---
def hvac_discover(ep_manager: Any, idf_path: str) -> str:
    return ep_manager.discover_hvac_loops(idf_path)


def hvac_topology(
    ep_manager: Any,
    idf_path: str,
    loop_name: Optional[str] = None,
    loop_names: Optional[List[str]] = None,
) -> str:
    """One loop's topology (loop_name), several (loop_names), or every loop (neither)."""
    if loop_names:
        return ep_manager.get_loops_topology(idf_path, list(loop_names))
    if loop_name:
        return ep_manager.get_loop_topology(idf_path, loop_name)
    return ep_manager.get_loops_topology(idf_path, None)


def hvac_visualize(
    ep_manager: Any,
    idf_path: str,
    loop_name: Optional[str] = None,
    output_path: Optional[str] = None,
    image_format: str = "html",
    show_legend: bool = True,
) -> str:
    return ep_manager.visualize_loop_diagram(idf_path, loop_name, output_path, image_format, show_legend)
