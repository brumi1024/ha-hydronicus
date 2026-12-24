# Shelly Modbus bridge

A Shelly Pro with the Shelly Pro Modbus Add-on can bridge a heat pump's Modbus RTU registers to Home Assistant, where Hydronicus binds them as ordinary entities.
The bridge holds no control logic: it reads registers and, in a later phase, executes whitelisted requests from Home Assistant.
These scripts are not part of the Hydronicus release; you install them on the Shelly yourself.

## Phase 1: register scan

`modbus-scan.shelly.js` only reads.
It contains no Modbus write call, and `tests/test_adapters.py` keeps it that way.
The only configuration it changes is the Shelly's own Serial component, when `configureSerial` is true.

It polls the holding registers in `CONFIG.blocks` with FC03, by default 0 to 10, 100 to 131, 200 to 246 and 255 to 260, the ones a 2018 M-Thermal controller answers, every 10 seconds, at 9600 baud 8N1 like the community setups that work on these controllers.
The table labels each register with what community register lists, such as [svenar-iot/esphome-heatpump](https://github.com/svenar-iot/esphome-heatpump), say it holds on R32 controllers; the scan exists to confirm those labels on your unit.
The first block is the health probe: three failed probes in a row turn the `Modbus healthy` component off, and the next good one turns it on.
A later block that the heat pump refuses is read one register at a time from then on, so an unsupported address only marks itself.

### Install

1. Wire the add-on to the heat pump's RS-485 terminals, and keep the Shelly the only Modbus client on the bus.
2. In the Shelly's web interface, enable the Modbus add-on and reboot if it asks.
3. Create a script, paste the whole file, and keep the `@meta` comment as its first line, since the firmware creates the `Modbus healthy` component from it.
4. Set the add-on's Serial component to **Modbus Client**, 9600 baud, 8N1, or leave `configureSerial` on and let the script set it and read the setting back; `CONFIG.serialId` is that component's instance, 100 on the devices Shelly documents.
   The console then shows `Serial 100: Modbus client, 9600 baud, 8N1`, or says that the setting did not take.
5. Leave `CONFIG.slaveId` at 0 to search for the heat pump's address, or set the address of rotary switch S3, where position 0 is reported to mean address 1.
6. Start the script and watch its console.

### Find the address

With `slaveId: 0` the script reads one register at each address from `searchFrom` to `searchTo`, 1 to 247, and reads the first address that answers.
It tries the address it found last time first, then 1, which working community setups use, then 16, which Midea's service manual gives for S3 at position 0, so a restart or a default address is found at once.
Each quiet address takes as long as the add-on waits for an answer, a few seconds, so a search through every address may take ten minutes or more; a heat pump at address 1 is found at once.
If no address answers, the console says so with the last error, and the script searches again a minute later; check the wiring, swap A and B, and check the baud rate and format.
Once the address is known, you may set it in `slaveId` to skip the search.

### Read the registers

- `http://<shelly>/script/<script id>/registers?text` shows a table: each register in decimal, hex, bits, signed, low and high byte, how often it changed, and the last error.
- `http://<shelly>/script/<script id>/registers` returns the same as JSON, with the last 40 changes.
- The console logs every change with its old and new value.

### Validate the map

Change one thing at a time on the wired controller, wait two poll cycles, and note which register moved:

1. Space heating on and off, and DHW on and off: which bits of H:0 change.
2. The zone 1 water setpoint and, if zone 2 exists, its setpoint: which byte of H:2 holds which.
3. The DHW setpoint: H:4.
4. A DHW run, a defrost, and the compressor starting: the operating state, the compressor frequency, the tank temperature T5, and anything that shows the internal pump.
5. Note register 131, which newer Midea controllers use for the controller version, and register 5, whose bit 12 shows an active weather curve on newer units.

The community map for newer Midea units and Shelly's own Midea guide already disagree on the DHW bit of H:0, bit 3 against bit 2, so trust only what the scan shows on your unit.

## Phase 2: the bridge

`midea-bridge.shelly.js` replaces the scan once the register map is confirmed.
It polls the heat pump every 10 seconds, publishes its values and its Modbus health to Home Assistant over MQTT with discovery, at least once a minute even when nothing changed so that a steady temperature stays fresh, and executes write requests from Home Assistant.
It ships with `writesEnabled: false`, so it only reads until you change that.

### Fresh readings

Home Assistant updates an MQTT sensor's state, and so its last report, only when the value changes, unless the discovery config sets `force_update`.
Hydronicus ages a reading by its last report, so the bridge sets `force_update` on the sensors whose age it checks: the water inlet and outlet, which are the condensation reference, the compressor frequency, from which it counts the compressor's starts and the length of its cycles, and the outdoor temperature, which feeds the heating curve and the heating limit.
The water outlet is also the supply's `outlet_sensor`, which a staged heating decrease follows with `stop_band` set to the unit's dT1SH.
The outdoor reading is whole degrees, so on a calm night it can stay the same for hours; without `force_update` it would go stale past the supply's `max_age` of an hour, and the curve would fall back or withhold its target.
The cost is that Home Assistant writes a state for each of these four sensors every minute, which the MQTT sensor documentation discourages for that reason.
Four sensors at one row a minute is a small load on the recorder, and it is what lets every check that ages these readings use its default `max_age`.
The other sensors are only shown, so they report on change.

### When the bridge is gone

No entity follows the Shelly's own MQTT connection, so a reconnect of a second or two changes nothing in Home Assistant.
The **Modbus healthy** sensor and every reading expire instead: Home Assistant shows one as unavailable 180 seconds after its last publish.
That is three times `CONFIG.republishMs`, and the script derives it from that value, so one late or lost publish never expires a value, and a bridge that is really gone shows within three minutes.
The bridge publishes the health on every change and again every minute while it stays the same, like the readings, so neither expires while the bridge runs.

- When the Shelly, its script, or its MQTT link is gone for more than three minutes, the health and the readings turn unavailable.
- When only Modbus fails, the health turns off after three failed polls and keeps being published, and the readings, which are published only from a good poll, turn unavailable three minutes after the last one.
- The switches, the mode, and the numbers cannot expire, since Home Assistant accepts `expire_after` only on sensors and binary sensors; they keep their last state while the bridge is gone.
  The health sensor is the liveness signal: bind it as the Plant's `health_sensor`, and Hydronicus starts the heat pump only while it is on.
- The **Defrost** sensor expires like the readings, and Hydronicus reads it unavailable as no defrost.
  Bind it as the Plant's `defrost_sensor`, so Hydronicus does not release the request in the middle of a defrost, which the heat pump would answer by dropping the defrost and stopping its compressor.
- The **Handover to controller** sensor does not expire.
  It describes the heat pump's own settings, which outlast the bridge: once the bridge has handed over, the wired controller runs the heat pump whether or not the bridge is still there, and the loops must keep taking its heat.
  Expired, it would read as no handover, which Hydronicus would take as control it does not have.
- The **Last write** sensor is the result of one write, not a reading, so it does not expire either.
- When Home Assistant restarts while the bridge is gone, the broker delivers the retained health and state once more, which starts the three minutes again; after that they turn unavailable.
- The fresh readings with `force_update` behave the same: every publish restarts their expiry, whether or not the value changed.

### Diagnostics

The bridge presents more than Hydronicus binds, so that a stop or a restart of the heat pump can be explained afterwards.
None of these entities is meant for a Plant; they are diagnostic entities on the **Midea heat pump** device, and all but the last change expire like the readings.

| Entity | Source | Notes |
| --- | --- | --- |
| Bridge started | the Shelly's clock | When the script started; unknown until the Shelly knows the time. |
| Modbus errors | the bridge | Failed Modbus calls since the script started. |
| MQTT connects | the bridge | MQTT connects since the script started; each reconnect raises it, a connection that was already up at the start does not count. |
| Running | H:129 bit 13 | Seen on while the compressor runs; not known what it reads while the compressor rests, so do not bind it as a Plant's `running_sensor`. |
| Backup heater | H:129 bit 0 or 1 | IBH1 or IBH2. Unconfirmed on older controllers. |
| Tank heater | H:129 bit 2 | TBH. On a 2018 controller it comes on with the wired controller's fast DHW. |
| Forced DHW code | H:7 | The register **Fast DHW** writes, as it reads: 1 forced on, 2 forced off after the community register lists. |
| Fan speed | H:102 | r/min. |
| Expansion valve | H:103 | Steps, no unit. |
| Coil T3 | H:106 | °C. |
| Discharge Tp | H:108 | °C. |
| Suction Th | H:109 | °C. |
| Refrigerant liquid T2 | H:112 | °C. |
| Refrigerant gas T2B | H:113 | °C. |
| High pressure | H:116 | kPa. |
| Outdoor unit current | H:118 | A. |
| Compressor run time | H:122 | Hours, counting up. |
| Last change at the controller | the bridge | A setting that changed without a write of the bridge's. |

The labels come from the community register list for R32 controllers, which is wrong in places for older units.
On a 2018 controller the registers H:102 to H:122 in the table hold plausible live values, and bit 13 of H:129 follows the compressor, and bit 2 comes on with the wired controller's fast DHW, but the backup heater bits have not yet been seen on, so the backup heater is unconfirmed there.

The bridge's own entities, `started`, `modbus_errors` and `mqtt_connects`, are published to `<base>/bridge` at least once a minute, whether or not Modbus answers, so they stay available while the heat pump does not.
The heat pump's slow readings are published to `<base>/diag` from a good poll and at most once a minute, even though they move every poll.
They stay out of `<base>/state`, since every change of the state publishes it and records a row for each of the four fresh readings.
The **Device info** of the **Midea heat pump** device shows the script's version, which equals the Hydronicus release it ships with.

#### Last change at the controller

When a writable setting reads differently from what the bridge saw last, and the bridge did not write it, the bridge publishes `{"name": ..., "from": ..., "to": ...}` to `<base>/changed`, not retained, and the **Last change at the controller** sensor shows the setting's name with the change as attributes.
It does not expire, since it is an event, not a reading.

- The first read after the script starts only learns each setting, so a change made while the bridge was stopped is not reported.
- A write of the bridge's, the handover's included, is never reported, nor what its read-back shows for that setting.
- A change the bridge first learns of in the fresh read before one of its own writes is reported, even when the request then ends as unchanged.
- After a write whose result is unknown, because the write or its read-back failed, the next read learns that setting again without a report.
- The bridge reads the settings every 10 seconds, so a change and its reversal between two polls are not seen at all.
- A change of another setting that the heat pump makes by itself, for example in response to a write of the bridge's, is reported as a change at the controller.

### What it writes

Only these settings, each changing only its own bits:

| Setting | Register | Values |
| --- | --- | --- |
| `heating` | H:0 bit 1, zone 1 heating or cooling | `ON`, `OFF` |
| `mode` | H:1 | `Heat`, `Cool`; auto stays on the wired controller |
| `dhw` | H:0 bit 2 | `ON`, `OFF` |
| `curve_enabled` | H:5 bit 12 | `ON`, `OFF` |
| `t1s` | H:2 low byte | 25 to 50 °C while heating, 16 to 22 °C while cooling |
| `curve` | H:6 low byte | 1 to 9 |
| `t5s` | H:4 | 40 to 55 °C |
| `fast_dhw` | H:7, forced DHW heating | `ON` writes 1, `OFF` writes 2 |

Every write reads the register first, is skipped when the value already matches, and is read back 1.5 seconds later.
**Fast DHW** is the wired controller's fast DHW, which runs the compressor harder and switches the tank heater output until the tank is at its setpoint, and then ends by itself.
Its values come from the community register lists and are not confirmed on a 2018 controller: the switch reads on only while H:7 reads 1, so check **Forced DHW code** and **Last write** after the first request, and press fast DHW on the wired controller once to see whether **Last change at the controller** reports it.
A request that passes every check is written at once; the bridge does not pace requests, since Hydronicus already paces its writes to the source with the Plant's `write_interval`.
Two things protect the heat pump's memory.
A Midea controller keeps a setting written over Modbus across a power cycle, so it stores it in non-volatile memory with a limited number of write cycles.

- A request for the value the heat pump already shows is refused as unchanged and costs nothing, so a person who flips a switch back, or an automation that repeats itself, writes only real changes.
- Each setting is held to `CONFIG.dailyWriteBudget` writes a day, 50 by default; a request beyond it is refused with the minutes until its day ends.
  Turning heating or DHW off and the handover's writes are never refused for it, though they count.

Normal control writes a setting a few times a day.
One write takes about two seconds with its read-back, so a misbehaving automation that alternates two values could write one setting about 40,000 times a day, some 15 million a year; the budget cuts that to 50 a day, about 18,000 a year.
Turning heating or DHW off is exempt, but it needs the setting on, and turning it on is budgeted, so the unchanged check holds the exempt writes to about the same 50 a day.
The day of each setting begins with its first write and is stored, and a reboot keeps its count and starts it again, so a restart never frees the budget early.
The result, including a value the heat pump did not take, such as a zone 1 setpoint while the weather curve is on, is published to `<base>/write_result` and shown by the **Last write** sensor.
Anything else, a value outside its limits, and every request while Modbus is unhealthy are refused and reported.

### The handover

Home Assistant publishes to `<base>/heartbeat` at least once a minute.
If no heartbeat arrives for 10 minutes, the bridge writes the fallback settings once, publishes `<base>/handover` as `ON`, and refuses requests until a heartbeat returns.
While the heat pump is set to heat, the fallback switches zone 1 on, so the wired controller runs the heating by itself; while it is set to cool, the fallback switches zone 1 off, because the wired controller knows no dew point and must not cool unattended.
The handover counts as done only once every fallback write is confirmed, and is retried every cycle until then.
Set up the heartbeat before you enable writes, or the bridge hands over 10 minutes after it starts.
An automation like this one sends it:

```yaml
automation:
  - alias: "Heat pump bridge heartbeat"
    triggers:
      - trigger: time_pattern
        seconds: 0
    actions:
      - action: mqtt.publish
        data:
          topic: hydronicus/midea/heartbeat
          payload: "1"
```

### Install

1. In the Shelly's settings, enable MQTT with the broker Home Assistant uses and its login.
2. Stop the scan script, create a new script, and paste `midea-bridge.shelly.js`; set `CONFIG.slaveId` to the address the scan found.
3. Start it with writes off and check the **Midea heat pump** device in Home Assistant: its temperatures, mode, and switches should match the wired controller.
4. Add the heartbeat automation.
5. Only then set `writesEnabled: true`, restart the script, and try one change, such as the DHW setpoint, while you watch the wired controller.

### Update

Stop the script, replace its code, and start it again.
The bridge announces every entity again whenever it connects to MQTT and whenever Home Assistant comes online, as retained discovery configs, and Home Assistant applies a changed config to the existing entity, keeping its entity ID and history.
It sends them three at a time, 200 ms apart, because the Shelly's MQTT queue is short and drops what overflows it, so a round takes a few seconds.
So restarting the script is the whole upgrade; to announce again without a restart, restart Home Assistant or publish `online` to `homeassistant/status`.
After the update that added the outdoor temperature to the fresh readings, that sensor's `last_reported`, as a template such as `{{ states.sensor.<outdoor sensor>.last_reported }}` shows it, moves at least every minute.
The update that replaced the MQTT availability with expiry keeps every unique ID and topic, so the entities and their history stay; right after it, the health and the readings may show unavailable until the bridge publishes them again, within a minute.
New entities, such as the diagnostics, appear once the restarted script announces them; existing entities keep their unique IDs and topics.

To load a new version through the Shelly's RPC instead of pasting it, stop the script, send the code with `Script.PutCode` in chunks of raw UTF-8, read it back with `Script.GetCode`, and only then start it.
The firmware does not decode `\u` escapes, so a JSON encoder that escapes non-ASCII text turns the `°C` units into garbage.
