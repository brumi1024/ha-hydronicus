# Hydronicus domain glossary

## Plant

A Plant is one config entry: an optional Source, its Pumps, its Zones, and its Plant loops.

Objects are addressed by slugs, which are chosen at creation, never change, and form unique IDs with the Plant ID.
Names are separate and editable, and a missing name reads as the slug in words.

## Source

A Source is the generator Hydronicus asks for heat or cooling, such as a heat pump, and a Plant has at most one.

Hydronicus reaches it only through generic entities: a request switch, an optional mode select, an optional weather curve switch, and an optional supply temperature number.
An optional running sensor observes the Source independently of the request.

A Plant without a Source still opens valves and runs switched Pumps, which suits a boiler or heat pump that regulates water temperature with its own controls.

## Adapter

An Adapter turns a heat pump's own interface, such as Modbus or a Wi-Fi API, into the generic entities a Source binds.

It holds no control logic and lives outside the integration, in `adapters/`.

## Pump

A Pump is a circulator that Hydronicus switches, or that the Source drives and Hydronicus never commands.

Optional running and flow sensors observe the Pump independently of its command or the Source request.

Every Pump has a minimum flow: `guaranteed` when a Separator gives it a path whatever the Loops do, or `path` when it needs an open Loop while it runs.

## Loop

A Loop is a flow path: zero or more valves that open together, and exactly one Pump.

A Loop with no valve is always an open path, and its Pump is its only control.

A Loop runs in heating, cooling, or both, and it may cool only with a condensation reference: its Pump's supply temperature sensor or its own surface sensor.
A condensation switch on its Pump or on the Loop, a surface minimum, and its Zones' humidity limits only add to that reference; none of them replaces it.

## Zone

A Zone is the space one thermostat controls; it covers zero or more Areas, owns its Loops, and is one `zone` config subentry of its Plant.

Zones reference only Plant-level Pumps and the Source, so removing a Zone removes exactly its own Loops and valves.

## Plant loop

A Plant loop is a Loop that no Zone owns, which runs with the Source or with a set of Zones.

A Loop that several Zones use is a Plant loop that runs with those Zones.

## Area

An Area is a Home Assistant area, usually one physical room, that a Zone covers.

A Zone covers zero or more Areas, and an Area may be covered by several Zones.

A Zone follows the temperature sensor and the humidity sensor that each of its Areas currently names in Home Assistant, in addition to its explicit sensors.

An Area that is missing or names no sensor contributes no reading, and never makes the Plant fail to load.

## Thermostat ownership

Every Zone receives Demand from exactly one thermostat.

The thermostat can be a digital thermostat that Hydronicus provides or one existing external Home Assistant climate entity.

The Zone owns observations and Loops, while the thermostat owns target and Demand state.

External thermostat Demand is accepted from normalized `hvac_action` only, and an external thermostat is never commanded.

A digital thermostat keeps separate heating and cooling comfort targets and presets.
An optional Schedule selects comfort or setback and may start recovery early within an explicit bound.
A manual target change leaves Schedule control until the owner selects it again.
While the Plant is away, every digital thermostat holds its away level without changing its manual target, preset, or schedule control.

## Supply control

Supply control proposes a bounded Source water temperature, fixed by Mode or calculated from an outdoor heating curve.
Its bounds are one minimum and maximum for both Modes, and an optional higher heating minimum for a Source that takes a narrower setpoint range in heating.
The Heating supply is the owner's choice of who owns that temperature in heating: the Source's own weather curve, a fixed setpoint, or Hydronicus's curve.
A change made elsewhere, such as the weather curve switched on the Source's own controller, is adopted as that choice, never reverted; in cooling the weather curve is off and the setpoint is always Hydronicus's.
It never commands equipment directly: arming, observation, condensation guards, and hydraulic sequencing remain authoritative.
A missing or stale outdoor reading blocks an outdoor-compensated heating request, unless the curve names an outdoor fallback; frost protection heats regardless, assuming 0 °C outdoors.
The owner's offset shifts the heating target, the Room trim shifts it within a limit, and above the heating limit the source does not heat while the zones still circulate.
With a stop band, a heating decrease is written in stages that follow the Source's outlet down, so the compressor is not stopped by its own setpoint.

## Room trim

The Room trim is a small, slow shift of Hydronicus's heating curve from the lead zones: the coldest of them calling for heat, or the coldest of all while none calls.
It has a proportional part, from the lead zone's filtered distance from its target, and a learned part, which corrects a curve that is set too low or too high over days and survives a restart.
The learned part never rewrites the curve's line, learns nothing from a change of the lead zone's target such as a setback, holds its value whenever the curve cannot act on it, and the owner can reset it.
It also holds its value while the Plant is away, early return included, and while the lead zone holds its away level, because the curve is set for comfort, not for rooms left to cool.

## Mode

The Mode is Plant-wide: off, heat, cool, or auto with a changeover.

Heating and cooling never run at the same time, and a change of Mode is sequenced through the old Mode's shutdown and a minimum dwell.
With a changeover, the Mode select's auto option chooses heat or cool from an averaged outdoor temperature, with a neutral band and a minimum time between changes.

## Demand

Demand is a Zone's request in the current Mode: an on or off decision.

A Zone's windows act after its thermostat: while one is open, the Zone's Demand is off in either Mode.
Window detection may count a sudden move of the Zone's temperature away from its target as an open window too.

## Response check

A Response check reports a Zone whose temperature does not move toward its target while it is served: it calls, a Loop serving it is observed passing flow, and the Source, if any, is observed running.
It only reports, and never changes Desired state.

## Min-flow path

A Min-flow path is the set of Loops held open so that a Pump without guaranteed flow always has a path while it may run.

A Source-driven Pump with minimum flow `path` names its Min-flow path loops.

## Separator

A Separator is a hydraulic separator, low-loss header, buffer, or bypass that gives a Pump a path whatever the Loops do.

## Desired state

The Desired state is what every output should be now, computed by each evaluation.

## Armed output

An Armed output is an output entity the owner has confirmed Hydronicus may command.

An output entity has exactly one role in one Plant: a valve of one Loop, a Pump switch, or a Source output.

## Plant file

A Plant file is the YAML document that describes one whole Plant, and it uses the same schema as storage.

The config entry's data holds everything except `zones`, and each Zone subentry's data holds that Zone's mapping plus its slug.
Storage lists Pumps and Loops as objects that carry their slugs, so their order survives Home Assistant sorting stored keys.

Importing an exported Plant file rebuilds the Plant with the same Plant ID, object slugs, and entity IDs.
