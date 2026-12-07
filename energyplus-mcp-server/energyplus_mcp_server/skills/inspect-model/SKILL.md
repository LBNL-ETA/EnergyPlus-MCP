---
name: inspect-model
description: >-
  Read an EnergyPlus model end to end and explain what is in it: HVAC loops
  and how they connect, internal loads, schedules, envelope, geometry and
  zoning, infiltration and outdoor air, setpoints and controls, equipment
  sizing, simulation settings and outputs, then flag values far from typical
  or code values. Use when the user hands over a model they did not build,
  asks "what is in this model", wants a model review or QA/QC before a run or
  a calibration, or is about to change a building system and needs to know
  what is there first.
---

# Inspect an EnergyPlus model

A modeler who receives an unfamiliar IDF reads it in a fixed order: what
runs (simulation settings), where it is (location and weather), what it is
(geometry, zoning, envelope), what happens inside (loads and schedules), how
it is conditioned (HVAC loops, controls, outdoor air, sizing), and what it
reports (outputs). This skill follows that order with read-only tool calls
and ends with a sanity check against typical values in `typical-values.md`.

This skill is not the legacy `inspect_model(` master tool. That tool returns
one combined summary; this skill walks the domain managers section by
section and tells the user what each part means.

## Ground rules

- Read only. Every call in this skill inspects; none edits the model. If the
  user then wants a change, hand off to the matching manager's modify or
  parameter actions, on a copy.
- Do not run EnergyPlus to inspect. A design-day run is a separate step that
  the user asks for or approves.
- Report what the model says, with units. Where a tool returns `Unknown`,
  `0` or an empty list for something the model clearly has, say the tool
  could not read it and fall back to `idf_modification(action="find")` for
  the raw object; do not report it as missing from the model.
- Keep the user's scope. "Just the HVAC" means sections 1, 7 and 8, not the
  whole procedure. A full review is the default only when they ask for one.

## Procedure

0. **Resolve the model and read its header.**
   - `model_preflight(action="resolve_paths", idf_path=...)` finds the file
     on the server; a model on the user's machine has to be uploaded first with the server's `file_transfer` tool.
   - `model_preflight(action="info", idf_path=...)` returns the version,
     building, location, `SimulationControl`, `Timestep`, `RunPeriod`s and
     object counts. Read this first: it sets the scale of everything after.
   - A model older than the installed EnergyPlus needs
     `model_upgrade(` before the other tools can read it reliably.

1. **HVAC loops and topology.**
   - `hvac_manager(action="discover", idf_path=...)` lists every PlantLoop,
     CondenserLoop and AirLoopHVAC, with zone equipment.
   - `hvac_manager(action="topology", idf_path=...)` with no loop name returns
     every loop in one reply plus `connections`: which coils sit on an air
     loop's supply side or in a zone terminal and on a plant loop's demand
     side. Pass `loop_name` for one loop or `loop_names` for a few, in the
     order asked. An unknown name comes back in `not_found` with
     `available_loops`.
   - `hvac_manager(action="visualize", idf_path=..., loop_name=...)` draws a
     loop when the user wants to see it.
   - Explain the system in plain words first ("a VAV system with hot-water
     reheat, served by a chiller and a boiler, chiller heat rejected by a
     cooling tower"), then the details.

2. **Internal loads.**
   - `internal_load_manager(action="inspect", idf_path=..., focus="all")`
     returns People, Lights and ElectricEquipment with their calculation
     method, design level and schedule.
   - Convert each to a density per floor area (W/m², m²/person) using the
     zone areas from section 5, because the model may give an absolute
     level, a per-area value or a per-person value.
   - `internal_load_manager(action="inspect_coupled_occupancy", idf_path=...)`
     shows the loads that scale with occupancy.

3. **Schedules.**
   - `schedule_manager(action="inspect", idf_path=..., scope="all")` lists
     schedules with their consumers by role (lighting, equipment, occupancy,
     HVAC availability, thermostat setpoints). Narrow with `scope`, and pass
     `detail="full"` for day profiles.
   - Report each schedule as the hours it is on and its peak and base
     fractions, weekday and weekend, not as raw `Schedule:Compact` text.
   - Flag schedules no object uses, and loads that run 24/7 in a building
     type that closes at night.

4. **Envelope.**
   - `envelope_manager(action="inspect", idf_path=..., focus="constructions")`
     gives each construction's layers; `focus="materials"` gives thickness,
     conductivity, density and specific heat; `focus="surfaces"` gives which
     construction each surface uses.
   - Compute U-values yourself until the tool reports them: sum each layer's
     thickness over conductivity (or its thermal resistance), add the film
     resistances in `typical-values.md`, invert. Windows: read the U-factor
     and SHGC of `WindowMaterial:SimpleGlazingSystem`, or say the glazing is
     layered and give the layers.
   - Window-to-wall ratio by orientation: from the surfaces' azimuths and
     areas in section 5, window area over gross wall area per facade.
   - Shading: `idf_modification(action="find", idf_path=..., object_type="Shading:Building:Detailed")`
     and the same for `Shading:Site:Detailed`, `Shading:Zone:Detailed`,
     `Shading:Overhang` and `WindowShadingControl`.
   - `envelope_manager(action="generate_html_str", idf_path=...)` draws the
     envelope when the user wants to look at it.

5. **Geometry and zoning.**
   - `geometry_manager(action="extract_and_summary", idf_path=...)` returns
     zones, surfaces, sub-surfaces and shading with tilt and azimuth.
   - Report conditioned floor area, number of zones and stories, volume and
     the orientation of each facade (the building's north axis turns them).
   - Conditioned zones are the ones with zone HVAC equipment in section 1
     or a `ZoneHVAC:IdealLoadsAirSystem`; plenums and unconditioned zones
     have none. Say which zones are which.
   - `geometry_manager(action="generate_html_str", idf_path=...)` gives a
     3D viewer.

6. **Infiltration and outdoor air.**
   - Infiltration: `idf_modification(action="find", idf_path=..., object_type="ZoneInfiltration:DesignFlowRate")`,
     plus `ZoneInfiltration:EffectiveLeakageArea` and
     `ZoneInfiltration:FlowCoefficient`. Convert to air changes per hour or
     flow per exterior surface area and name the schedule.
   - Outdoor air: `idf_modification(action="find", idf_path=..., object_type="DesignSpecification:OutdoorAir")`
     gives the per-person and per-area rates;
     `Controller:OutdoorAir` and `Controller:MechanicalVentilation` say how
     the air loop delivers them.
   - `hvac_manager(action="inspect_controls", idf_path=...)` reports the
     outdoor-air and economizer controls it finds.

7. **Setpoints and controls.**
   - `hvac_manager(action="inspect_controls", idf_path=...)` returns
     thermostats with their heating and cooling setpoint profiles,
     availability managers and economizers.
   - Report occupied and unoccupied setpoints and the setback hours, and the
     supply-air and plant temperature setpoint managers
     (`idf_modification(action="find", idf_path=..., object_type="SetpointManager:Scheduled")`
     and the other `SetpointManager:*` types).

8. **Equipment sizing.**
   - `idf_modification(action="find", idf_path=..., references="autosize")`
     lists every field set to autosize. Fields with a number instead are
     hard-coded; list the large ones (coil capacities, fan flow rates,
     chiller and boiler capacities).
   - Sizing parameters: `idf_modification(action="find", idf_path=..., object_type="Sizing:Parameters")`,
     then `Sizing:Zone`, `Sizing:System` and `Sizing:Plant`.
   - Autosized values exist only after a run; read them from a finished run
     with `post_processing(`, or say that they need one.

9. **Simulation settings.**
   - From step 0: which sizing calculations `SimulationControl` turns on,
     whether it runs design days or the weather file, the timestep and the
     run periods.
   - Design days: `idf_modification(action="find", idf_path=..., object_type="SizingPeriod:DesignDay")`.
     Check that their location matches `Site:Location`.
   - Weather file: `model_preflight(action="readiness", idf_path=...)` says
     whether a weather file is set up for a run.

10. **Outputs.**
    - `outputs_manager(action="list", idf_path=..., type="both")` lists
      `Output:Variable` and `Output:Meter*` entries and their frequency.
    - Say whether the outputs answer the user's question (for example,
      calibration to monthly bills needs `Electricity:Facility` and
      `NaturalGas:Facility` meters at monthly or hourly frequency) and
      offer `outputs_manager(action="add_meters", ...)` if not.

11. **Sanity check.** Compare what you found with `typical-values.md` for the
    building type and climate. Flag values outside the ranges there, values
    that contradict each other (a 24/7 lighting schedule in an office, a
    hard-coded coil far below the zone loads, a design day from another
    city), and anything a tool could not read. Each flag says the value, the
    typical range and why it matters. Do not change anything.

## Report

Lead with one paragraph on what the building is and how it is conditioned.
Then one short block per section the user asked about, values with units,
and the flags from step 11 last, the most consequential first.

## Gaps in the current tools

These are known limits; work around them as written above and tell the user
when one affects the answer.

| Section | Gap | Workaround |
|---|---|---|
| 2 | People's zone comes back `Unknown` (the tool reads the pre-9.6 field name) | `idf_modification(action="find", object_type="People")` |
| 2 | No W/m² or m²/person densities | Compute from zone areas |
| 4 | No U-value, R-value or window-to-wall ratio | Compute from layers and surfaces |
| 5 | Zone count and floor area can come back 0 | Count `Zone` objects with `find`; area from floor surfaces |
| 6 | No infiltration or outdoor-air inspect action | `find` on the object types |
| 8 | No sizing inspect action | `find` with `references="autosize"` and the `Sizing:*` types |
| 9 | No design-day summary | `find` on `SizingPeriod:DesignDay` |
