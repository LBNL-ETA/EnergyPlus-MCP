# Typical values for the sanity check

Screening ranges for step 11 of `inspect-model`. They catch typos, unit
mix-ups and forgotten defaults; they are not a code-compliance check. For
compliance, ask which standard edition and climate zone apply, and compare
against that table, not these ranges. Values are for US commercial buildings
in SI, with the common IP figure in brackets. Ranges marked *office* are for
offices; say so when the building is another type.

When a value is outside its range, say the value, the range and the likely
cause (wrong unit, wrong field, a default nobody changed), and leave the
model as it is. `reference_docs(` returns the EnergyPlus field documentation
when the question is what a field means.

## Internal loads

| Quantity | Screening range | Note |
|---|---|---|
| Lighting power density, office | 5 to 12 W/m² [0.5 to 1.1 W/ft²] | ASHRAE 90.1-2019 building-area office value is about 8.5 W/m² [0.79 W/ft²]; older models run higher |
| Plug and process loads, office | 5 to 15 W/m² [0.5 to 1.4 W/ft²] | Data rooms and labs run far higher; check the zone's use |
| Occupant density, office | 10 to 30 m²/person [100 to 300 ft²/person] | ASHRAE 62.1 default is about 19 m²/person [5 people per 1000 ft²] |
| Activity level, office | 110 to 130 W/person | Sensible plus latent, seated light work |

A density 10 times off is usually W/ft² entered as W/m², or the reverse.

## Schedules

- Office lighting and equipment are rarely below 5 percent or above 95
  percent of design at any hour; a constant 1.0 all year is a placeholder.
- Occupancy schedules in offices are near 0 at night and on weekends unless
  the user says the building runs shifts.
- HVAC availability that is always on in a building that closes at night is
  worth a flag, together with the thermostat setback (or its absence).

## Envelope

Film resistances to add when computing a U-value from layers (ISO 6946):
inside 0.13 m²K/W for walls, 0.10 for roofs (heat flow up), 0.17 for floors
(heat flow down); outside 0.04 m²K/W.

| Element | Screening range | Note |
|---|---|---|
| Opaque wall U-value, post-1980 commercial | 0.2 to 1.0 W/m²K | Above 2 suggests an uninsulated or broken construction |
| Roof U-value | 0.15 to 0.5 W/m²K | |
| Window U-factor | 1.5 to 3.5 W/m²K | Single glazing is about 5.8 |
| Window SHGC | 0.25 to 0.6 | |
| Window-to-wall ratio | 20 to 40 percent per building | ASHRAE 90.1 prescriptive maximum is 40 percent |

A material with conductivity above 50 W/mK that is not metal, or a layer
thinner than 1 mm that is not a film or membrane, is usually an input error.

## Infiltration and outdoor air

| Quantity | Screening range | Note |
|---|---|---|
| Infiltration, commercial | 0.1 to 0.6 air changes per hour | Above 1 ACH in a modern building needs a reason |
| Outdoor air, office (ASHRAE 62.1) | 2.5 L/s per person plus 0.3 L/s per m² [5 cfm/person + 0.06 cfm/ft²] | |

## Setpoints and controls

| Quantity | Typical value | Note |
|---|---|---|
| Heating setpoint, occupied | 20 to 22 °C [68 to 72 °F] | DOE prototypes use 21 °C with a 15.6 °C setback |
| Cooling setpoint, occupied | 23 to 25 °C [73 to 77 °F] | DOE prototypes use 24 °C with a 26.7 °C setup |
| Cooling supply air temperature | 12 to 14 °C [54 to 57 °F] | |
| Chilled water supply | 5.5 to 7.5 °C [42 to 45 °F] | |
| Hot water supply | 60 to 82 °C [140 to 180 °F] | Condensing boilers at the low end |

A heating setpoint above the cooling setpoint in the same hour is an error
EnergyPlus may not stop on.

## Sizing

| Quantity | Screening range | Note |
|---|---|---|
| Cooling capacity per floor area | 80 to 200 W/m² [roughly 200 to 450 ft²/ton] | |
| Sizing factor | 1.0 to 1.25 | Above 1.5 oversizes everything downstream |
| Timestep | 4 to 6 per hour | 1 per hour causes warnings and poor HVAC behaviour |

Hard-coded capacities far below what the zone loads would need are the most
common cause of unmet hours after someone edits loads or setpoints.

## Simulation settings

- The design days' location should match `Site:Location` and the weather
  file. A Chicago model with Miami design days sizes the wrong equipment.
- A run period shorter than a year is fine for a test and wrong for an
  annual energy estimate or a calibration.
