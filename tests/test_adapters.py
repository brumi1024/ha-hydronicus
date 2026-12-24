"""The Midea Shelly Modbus adapter keeps the promises its README makes."""

from __future__ import annotations

import importlib
import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

ADAPTER = Path(__file__).parents[1] / "adapters" / "midea-shelly-modbus"
SCAN = ADAPTER / "modbus-scan.shelly.js"


def test_the_scan_script_can_never_write_a_register() -> None:
    source = SCAN.read_text(encoding="utf-8")

    assert "Write" not in source
    methods = set(re.findall(r"'((?:MbRtuClient|Serial)\.\w+)'", source))
    assert methods == {"MbRtuClient.ReadHoldingRegisters", "Serial.GetConfig", "Serial.SetConfig"}


def test_the_scan_script_declares_its_health_component_on_the_first_line() -> None:
    first = SCAN.read_text(encoding="utf-8").splitlines()[0]

    match = re.fullmatch(r"/\* @meta (.*) \*/", first)
    assert match is not None
    meta = json.loads(match.group(1))
    healthy = meta["vc"]["healthy"]
    assert healthy["type"] == "boolean"
    assert healthy["config"]["meta"]["ui"]["view"] == "label"


BRIDGE = ADAPTER / "midea-bridge.shelly.js"


def test_the_bridge_writes_only_whitelisted_registers_with_single_register_writes() -> None:
    source = BRIDGE.read_text(encoding="utf-8")

    methods = set(re.findall(r"modbus\('(\w+)'", source))
    assert methods == {"ReadHoldingRegisters", "WriteSingleRegister"}
    assert "MbRtuClient.Write" not in source, "every call goes through modbus()"
    settings = re.search(r"var SETTINGS = \{(.*?)\n\};", source, re.DOTALL)
    assert settings is not None
    registers = {int(reg) for reg in re.findall(r"reg: (\d+)", settings.group(1))}
    assert registers == {0, 1, 2, 4, 5, 6, 7}


def test_the_bridge_ships_with_writes_off() -> None:
    assert "writesEnabled: false," in BRIDGE.read_text(encoding="utf-8")


def test_the_bridge_checks_request_names_against_its_list_not_object_properties() -> None:
    source = BRIDGE.read_text(encoding="utf-8")

    names = re.search(r"var NAMES = \[(.*?)\];", source)
    settings = re.search(r"var SETTINGS = \{(.*?)\n\};", source, re.DOTALL)
    assert names is not None and settings is not None
    assert set(re.findall(r"'(\w+)'", names.group(1))) == set(
        re.findall(r"^\s+(\w+): \{", settings.group(1), re.MULTILINE)
    )
    assert "if (!writable(name))" in source
    assert "!SETTINGS[" not in source


# Runs the bridge in Node with the Shelly APIs stubbed, then evaluates checks
# against its own state. The script's main() starts, but no timer ever fires.
HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
const source = fs.readFileSync(process.argv[2], 'utf8')
  .replace('writesEnabled: false,', 'writesEnabled: true,');
const store = {};
let uptime = 1000;
function load() {
  const context = {
    print: () => {},
    JSON, Math, Number, Object,
    Shelly: {
      getComponentStatus: () => ({ uptime: uptime / 1000 }),
      getComponentConfig: () => ({ topic_prefix: 'shelly' }),
      getDeviceInfo: () => ({ id: 'shelly', model: 'Pro 3EM' }),
      call: () => {},
    },
    Script: { storage: { getItem: (k) => store[k] ?? null, setItem: (k, v) => { store[k] = v; } } },
    MQTT: {
      setConnectHandler: () => {}, subscribe: () => {}, publish: () => {},
      isConnected: () => false,
    },
    Timer: { set: () => 1, clear: () => {} },
  };
  vm.createContext(context);
  vm.runInContext(source, context);
  vm.runInContext('state.healthy = true; raw[0] = 2; raw[4] = 50;', context);
  return context;
}
const run = (context, code) => vm.runInContext(code, context);
const results = {};
let bridge = load();
const t5s = "refusal({ name: 't5s', value: 49 })";
for (let i = 0; i < 50; i++) {
  uptime += 360000;
  run(bridge, "rememberWrite('t5s'); rememberWrite('heating')");
}
uptime += 360000;
results.spent = run(bridge, t5s);
results.offExempt = run(bridge, "refusal({ name: 'heating', value: false })");
results.handoverExempt = run(bridge, "refusal({ name: 't5s', value: 49, handover: true })");
uptime += 86400000;
results.nextDay = run(bridge, t5s);
for (let i = 0; i < 50; i++) {
  uptime += 360000;
  run(bridge, "rememberWrite('t5s')");
}
uptime = 1000;
bridge = load();
uptime += 360000;
results.afterReboot = run(bridge, t5s);
console.log(JSON.stringify(results));
"""


def run_node(tmp_path: Path, harness: str) -> Any:
    """Runs a harness against the bridge in Node and returns what it printed as JSON."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("the bridge's behavior runs in Node")
    script = tmp_path / "harness.js"
    script.write_text(harness, encoding="utf-8")
    output = subprocess.run(
        [node, str(script), str(BRIDGE)], capture_output=True, text=True, check=True
    ).stdout
    return json.loads(output)


def test_the_bridge_holds_each_setting_to_its_daily_write_budget(tmp_path: Path) -> None:
    results = run_node(tmp_path, HARNESS)

    assert results["spent"].startswith("daily write budget of 50 used for ")
    assert results["offExempt"] is None
    assert results["handoverExempt"] is None
    assert results["nextDay"] is None
    assert results["afterReboot"].startswith("daily write budget of 50 used for 1434 min")


# Drives one request at a time through every write step: the fresh read is
# answered with the register as it stands, the write goes into the register,
# and the read-back answers with it. Every Modbus call and report is recorded.
WRITE_HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
const source = fs.readFileSync(process.argv[2], 'utf8')
  .replace('writesEnabled: false,', 'writesEnabled: true,');
let uptime = 1000;
const calls = [];
const reports = [];
const context = {
  print: (line) => {
    if (line.startsWith('[bridge] write ')) reports.push(JSON.parse(line.slice(15)));
  },
  JSON, Math, Number, Object,
  Shelly: {
    getComponentStatus: () => ({ uptime: uptime / 1000 }),
    getComponentConfig: () => ({ topic_prefix: 'shelly' }),
    getDeviceInfo: () => ({ id: 'shelly', model: 'Pro 3EM' }),
    call: (method, params) => { calls.push({ method, params: { ...params } }); },
  },
  Script: { storage: { getItem: () => null, setItem: () => {} } },
  MQTT: {
    setConnectHandler: () => {}, subscribe: () => {}, publish: () => {},
    isConnected: () => false,
  },
  Timer: { set: () => 1, clear: () => {} },
};
vm.createContext(context);
vm.runInContext(source, context);
const run = (code) => vm.runInContext(code, context);
run('state.healthy = true; raw[0] = 2; raw[4] = 50; raw[5] = 4096;');
// One request, from the queue to its report.
function request(name, value) {
  calls.length = 0;
  run(`state.queue = [{ name: '${name}', value: ${value} }]; nextJob();`);
  run(`afterFreshRead({ values: [raw[SETTINGS['${name}'].reg]] }, null);`);
  const write = calls.find((call) => call.method === 'MbRtuClient.WriteSingleRegister');
  if (write) {
    run(`afterWrite({}, null); afterReadBack({ values: [${write.params.value}] }, null);`);
  }
  return { reason: reports[reports.length - 1].reason, wrote: write !== undefined };
}
const results = {};
results.first = request('curve_enabled', false);
uptime += 1000;
results.second = request('curve_enabled', true);
uptime += 1000;
results.again = request('curve_enabled', true);
run('state.budget.t5s = { start: ' + uptime + ', count: CONFIG.dailyWriteBudget };');
results.spent = request('t5s', 49);
run('state.budget.heating = { start: ' + uptime + ', count: CONFIG.dailyWriteBudget };');
results.heatingOff = request('heating', false);
results.reports = reports.map((report) => report.reason);
console.log(JSON.stringify(results));
"""


def test_the_bridge_writes_a_request_at_once_and_still_refuses_unchanged_and_over_budget(
    tmp_path: Path,
) -> None:
    results = run_node(tmp_path, WRITE_HARNESS)

    assert results["first"] == {"reason": "written", "wrote": True}
    assert results["second"] == {"reason": "written", "wrote": True}, (
        "one second after the last write"
    )
    assert results["again"] == {"reason": "unchanged", "wrote": False}
    assert not results["spent"]["wrote"]
    assert results["spent"]["reason"].startswith("daily write budget of 50 used for ")
    assert results["heatingOff"] == {"reason": "written", "wrote": True}
    assert not any("held" in reason for reason in results["reports"])
    source = BRIDGE.read_text(encoding="utf-8")
    assert "minWriteIntervalMs" not in source
    assert "held for" not in source
    assert "state.held" not in source


# Runs poll cycles every few seconds for ten minutes, first with Modbus healthy
# and then failing, and records when the health and the state are published.
PUBLISH_HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
let uptime = 1000;
const sent = [];
const context = {
  print: () => {},
  JSON, Math, Number, Object,
  Shelly: {
    getComponentStatus: () => ({ uptime: uptime / 1000 }),
    getComponentConfig: () => ({ topic_prefix: 'shelly' }),
    getDeviceInfo: () => ({ id: 'shelly', model: 'Pro 3EM' }),
    call: () => {},
  },
  Script: { storage: { getItem: () => null, setItem: () => {} } },
  MQTT: {
    setConnectHandler: () => {}, subscribe: () => {},
    publish: (topic, message) => { sent.push({ topic, message, at: uptime }); },
    isConnected: () => true,
  },
  Timer: { set: () => 1, clear: () => {} },
};
vm.createContext(context);
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), context);
const run = (code) => vm.runInContext(code, context);
run('raw[0] = 2; raw[101] = 0;');
sent.length = 0;
const start = uptime;
for (let i = 0; i < 2 * 600 / 7; i++) {
  run(i < 600 / 7 ? 'state.ok = true; endCycle();' : 'state.ok = false; endCycle();');
  uptime += 7000;
}
console.log(JSON.stringify({
  start,
  end: uptime,
  republishMs: run('CONFIG.republishMs'),
  pollMs: run('CONFIG.pollMs'),
  sent: sent.filter((m) => !m.topic.startsWith('homeassistant/')),
}));
"""


def test_the_bridge_republishes_its_health_while_nothing_changes(tmp_path: Path) -> None:
    results = run_node(tmp_path, PUBLISH_HARNESS)
    period = results["republishMs"] + results["pollMs"]

    health = [m for m in results["sent"] if m["topic"] == "hydronicus/midea/modbus_healthy"]
    assert [m["message"] for m in health[:2]] == ["ON", "ON"]
    assert health[-1]["message"] == "OFF"
    times = [results["start"], *(m["at"] for m in health), results["end"]]
    assert max(b - a for a, b in zip(times, times[1:], strict=False)) <= period
    healthy_state = [m["at"] for m in results["sent"] if m["topic"] == "hydronicus/midea/state"]
    gaps = [b - a for a, b in zip(healthy_state, healthy_state[1:], strict=False)]
    assert healthy_state and max(gaps) <= period


# Announces every entity and records each discovery config the bridge publishes.
DISCOVERY_HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
const configs = {};
const timers = [];
const context = {
  print: () => {},
  JSON, Math, Number, Object,
  Shelly: {
    getComponentStatus: () => ({ uptime: 1 }),
    getComponentConfig: () => ({ topic_prefix: 'shelly' }),
    getDeviceInfo: () => ({ id: 'shelly', model: 'Pro 3EM' }),
    call: () => {},
  },
  Script: { storage: { getItem: () => null, setItem: () => {} } },
  MQTT: {
    setConnectHandler: () => {}, subscribe: () => {},
    publish: (topic, message, qos, retain) => {
      if (!topic.startsWith('homeassistant/')) return;
      configs[topic] = { config: JSON.parse(message), retain };
    },
    isConnected: () => true,
  },
  Timer: { set: (ms, repeat, fn) => { timers.push(fn); return timers.length; }, clear: () => {} },
};
vm.createContext(context);
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), context);
// Start over from a quiet bridge: nothing announced, no tick pending.
vm.runInContext('state.announceTimer = null', context);
for (const key of Object.keys(configs)) delete configs[key];
timers.length = 0;
// One tick at a time, as the Shelly runs them, counting what each one sends.
const count = () => Object.keys(configs).length;
vm.runInContext("onHomeAssistantStatus('homeassistant/status', 'online')", context);
let before = count();
let largest = before;
let ticks = 0;
while (timers.length && ticks++ < 100) {
  timers.shift()();
  largest = Math.max(largest, count() - before);
  before = count();
}
console.log(JSON.stringify({ configs, largest }));
"""


def announced(tmp_path: Path) -> dict[str, dict[str, Any]]:
    """Every discovery config the bridge announces, by topic."""
    configs: dict[str, dict[str, Any]] = run_node(tmp_path, DISCOVERY_HARNESS)["configs"]
    return configs


def test_the_bridge_announces_a_few_entities_per_tick(tmp_path: Path) -> None:
    """The Shelly's MQTT queue drops what overflows it, so a burst loses entities."""
    results = run_node(tmp_path, DISCOVERY_HARNESS)

    assert results["largest"] <= 3
    assert len(results["configs"]) > 40


def test_the_bridge_forces_an_update_of_every_reading_hydronicus_ages(tmp_path: Path) -> None:
    configs = announced(tmp_path)

    outdoor = configs["homeassistant/sensor/shelly_midea/t4/config"]
    assert outdoor["retain"], "a retained config reaches Home Assistant after its restart"
    assert outdoor["config"]["force_update"] is True
    assert outdoor["config"]["value_template"] == "{{ value_json.t4 }}"
    assert outdoor["config"]["device_class"] == "temperature"
    forced = {
        topic.split("/")[3] for topic, sent in configs.items() if sent["config"].get("force_update")
    }
    assert forced == {"tw_in", "tw_out", "t4", "compressor_hz"}


def test_no_entity_follows_the_shellys_own_mqtt_connection(tmp_path: Path) -> None:
    configs = announced(tmp_path)

    assert configs
    assert not [topic for topic, sent in configs.items() if "availability" in sent["config"]]
    assert not [
        topic
        for topic, sent in configs.items()
        if any(key.startswith("avty") or key.startswith("availability") for key in sent["config"])
    ]


def test_the_health_and_the_readings_expire_after_three_republish_periods(
    tmp_path: Path,
) -> None:
    configs = announced(tmp_path)
    republish_ms = re.search(r"republishMs: (\d+)", BRIDGE.read_text(encoding="utf-8"))
    assert republish_ms is not None

    expiring = {}
    for topic, sent in configs.items():
        _, component, _, object_id, _ = topic.split("/")
        if "expire_after" in sent["config"]:
            assert component in {"sensor", "binary_sensor"}, topic
            expiring[object_id] = sent["config"]["expire_after"]
    readings = {
        topic.split("/")[3]
        for topic, sent in configs.items()
        if sent["config"]["state_topic"]
        in {"hydronicus/midea/state", "hydronicus/midea/bridge", "hydronicus/midea/diag"}
        and topic.split("/")[1] in {"sensor", "binary_sensor"}
    }
    assert set(expiring) == readings | {"modbus_healthy"}
    assert {"tw_in", "t4", "compressor_hz", "activity", "internal_pump"} <= readings
    assert {"started", "modbus_errors", "fan_speed", "compressor_hours"} <= readings
    assert "handover" not in expiring, "a handover outlasts the bridge"
    assert "write_result" not in expiring, "the last write is an event, not a reading"
    assert "changed" not in expiring, "a change at the controller is an event, not a reading"
    assert set(expiring.values()) == {3 * int(republish_ms.group(1)) // 1000}


PLATFORMS = ("sensor", "binary_sensor", "switch", "select", "number")


async def test_home_assistant_accepts_every_key_of_every_discovery_config(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    configs = announced(tmp_path)
    schemas = {
        platform: importlib.import_module(
            f"homeassistant.components.mqtt.{platform}"
        ).DISCOVERY_SCHEMA
        for platform in PLATFORMS
    }

    for topic, sent in configs.items():
        component = topic.split("/")[1]
        # A discovery schema drops a key it does not know, so every key sent
        # must still be there once it is validated.
        validated = schemas[component](dict(sent["config"]))
        assert set(sent["config"]) <= set(validated), topic
        assert set(sent["config"]["device"]) <= set(validated["device"]), topic


async def test_home_assistant_reads_the_bridge_start_as_a_timestamp(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    from homeassistant.helpers.template import Template
    from homeassistant.util import dt as dt_util

    config = announced(tmp_path)["homeassistant/sensor/shelly_midea/started/config"]["config"]
    template = Template(config["value_template"], hass)

    rendered = template.async_render({"value_json": {"started": 1764849600}}, parse_result=False)
    assert dt_util.parse_datetime(rendered) == dt_util.utc_from_timestamp(1764849600)
    unknown = template.async_render({"value_json": {"started": None}}, parse_result=False)
    assert unknown == "None", "an MQTT sensor reads None as unknown"


def test_the_bridge_reports_the_release_it_ships_with(tmp_path: Path) -> None:
    manifest = Path(__file__).parents[1] / "custom_components" / "hydronicus" / "manifest.json"
    version = json.loads(manifest.read_text(encoding="utf-8"))["version"]
    configs = announced(tmp_path)

    assert f"var VERSION = '{version}';" in BRIDGE.read_text(encoding="utf-8")
    assert {sent["config"]["device"]["sw_version"] for sent in configs.values()} == {version}
    contributing = Path(__file__).parents[1] / "CONTRIBUTING.md"
    assert "midea-bridge.shelly.js" in contributing.read_text(encoding="utf-8"), (
        "a release bumps the bridge's version too"
    )


# Stubs the Shelly APIs, records every MQTT publish and Modbus call, and drives
# polls and writes through the bridge's own Modbus path by answering its calls.
DRIVER = r"""
const fs = require('fs');
const vm = require('vm');
const source = fs.readFileSync(process.argv[2], 'utf8')
  .replace('writesEnabled: false,', 'writesEnabled: true,');
let uptime = 1000;
let unixtime = 0;
let connectHandler = null;
const sent = [];
const calls = [];
const context = {
  print: () => {},
  JSON, Math, Number, Object,
  Shelly: {
    getComponentStatus: () => ({ uptime: uptime / 1000, unixtime: unixtime || null }),
    getComponentConfig: () => ({ topic_prefix: 'shelly' }),
    getDeviceInfo: () => ({ id: 'shelly', model: 'Pro 3EM' }),
    call: (method, params, cb) => { calls.push({ method, params: { ...params }, cb }); },
  },
  Script: { storage: { getItem: () => null, setItem: () => {} } },
  MQTT: {
    setConnectHandler: (fn) => { connectHandler = fn; }, subscribe: () => {},
    publish: (topic, message, qos, retain) => {
      sent.push({ topic, message, retain, at: uptime });
    },
    isConnected: () => true,
  },
  Timer: { set: () => 1, clear: () => {} },
};
vm.createContext(context);
vm.runInContext(source, context);
const run = (code) => vm.runInContext(code, context);
const topic = (name) => sent.filter((m) => m.topic === 'hydronicus/midea/' + name);
// Answers the last Modbus call with these register values, or with an error.
function answer(values) {
  const call = calls[calls.length - 1];
  if (values) call.cb({ values }, 0, '');
  else call.cb(null, -104, 'timeout');
}
// Heating on, mode heat, zone 1 at 35 °C, DHW at 50 °C, the curve on at 5.
const settings = () => [2, 3, 35, 0, 50, 4096, 5, 0, 0, 0, 0];
const slow = (n) => Array.from({ length: 32 }, (_, i) => (i === 1 ? 3 : i === 7 ? 2 : n + i));
// One poll cycle: block 0, then block 1 if block 0 answered, then its end.
function poll(block0, block1) {
  run('state.block = 0; step();');
  answer(block0);
  if (block0) {
    run('step();');
    answer(block1 === undefined ? slow(0) : block1);
  }
  run('step();');
}
// One request, from the queue through the fresh read (answered with fresh),
// the write and the read-back, which confirms the written value.
function request(job, fresh) {
  run('state.queue = [' + job + ']; nextJob();');
  answer([fresh]);
  const write = calls[calls.length - 1];
  if (write.method !== 'MbRtuClient.WriteSingleRegister') return false;
  write.cb({}, 0, '');
  run('readBack();');
  answer([write.params.value]);
  return true;
}
"""


def drive(tmp_path: Path, steps: str) -> Any:
    """Runs the driver and then steps, which prints its results as JSON."""
    return run_node(tmp_path, DRIVER + steps)


CHANGES = r"""
const changed = () => topic('changed')
  .map((m) => ({ ...JSON.parse(m.message), retain: m.retain }));
const results = {};
poll(settings());
results.firstRead = changed();
const outside = settings();
outside[4] = 48;
poll(outside);
results.outside = changed();
sent.length = 0;
results.wrote = request("{ name: 't5s', value: 45 }", 48);
const written = settings();
written[4] = 45;
poll(written);
results.ownWrite = changed();
// Heating switched off at the controller, then the handover turns it back on.
const off = written.slice();
off[0] = 0;
poll(off);
results.heatingOff = changed();
sent.length = 0;
run('handOver();');
results.handoverWrote = request(run('JSON.stringify(state.queue[0])'), 0);
run('state.queue = [];');
poll(written);
results.handover = changed();
// DHW switched on at the controller shows first in the fresh read of a request.
sent.length = 0;
results.freshWrote = request("{ name: 'dhw', value: true }", 6);
results.fresh = changed();
console.log(JSON.stringify(results));
"""


def test_the_bridge_reports_a_setting_changed_at_the_controller(tmp_path: Path) -> None:
    results = drive(tmp_path, CHANGES)

    assert results["firstRead"] == [], "the first read only learns the settings"
    assert results["outside"] == [{"name": "t5s", "from": 50, "to": 48, "retain": False}]
    assert results["wrote"] is True
    assert results["ownWrite"] == [], "a confirmed write of the bridge's is never reported"
    assert results["heatingOff"] == [
        {"name": "heating", "from": True, "to": False, "retain": False}
    ]
    assert results["handoverWrote"] is True
    assert results["handover"] == [], "nor is a confirmed write of the handover"
    assert results["freshWrote"] is False
    assert results["fresh"] == [{"name": "dhw", "from": False, "to": True, "retain": False}], (
        "a change first seen by a request's fresh read, which ends as unchanged"
    )


BRIDGE_TOPIC = r"""
const bridge = () => topic('bridge')
  .map((m) => ({ ...JSON.parse(m.message), at: m.at, retain: m.retain }));
const results = { start: uptime };
poll(settings());
results.beforeClock = bridge();
connectHandler();
connectHandler();
unixtime = 1764849600;
sent.length = 0;
const failingFrom = uptime;
results.polls = 0;
for (let i = 0; i < 600 / 7; i++) {
  uptime += 7000;
  poll(null);
  results.polls++;
}
results.failing = bridge();
run('publishBridge(true);');
results.final = bridge().pop();
results.failingFrom = failingFrom;
results.end = uptime;
results.unixtime = unixtime;
results.republishMs = run('CONFIG.republishMs');
results.pollMs = run('CONFIG.pollMs');
console.log(JSON.stringify(results));
"""


def test_the_bridge_reports_its_start_errors_and_connects_while_modbus_fails(
    tmp_path: Path,
) -> None:
    results = drive(tmp_path, BRIDGE_TOPIC)

    assert results["beforeClock"], "published at the start, before the clock is known"
    assert all(m["started"] is None for m in results["beforeClock"])
    assert results["beforeClock"][-1]["modbus_errors"] == 0
    failing = results["failing"]
    assert failing and all(m["retain"] for m in failing)
    times = [results["failingFrom"], *(m["at"] for m in failing), results["end"]]
    assert max(b - a for a, b in zip(times, times[1:], strict=False)) <= (
        results["republishMs"] + results["pollMs"]
    )
    errors = [m["modbus_errors"] for m in failing]
    assert errors == sorted(errors) and errors[0] > 0
    last = results["final"]
    assert last["modbus_errors"] == results["polls"], "one failed call per poll"
    assert last["mqtt_connects"] == 2
    elapsed_s = (failing[0]["at"] - results["start"]) / 1000
    assert last["started"] == round(results["unixtime"] - elapsed_s), (
        "the start, worked back from the uptime once the clock is known"
    )


DIAG = r"""
const results = { republishMs: run('CONFIG.republishMs') };
sent.length = 0;
for (let i = 0; i < 600 / 10; i++) {
  poll(settings(), slow(i));
  uptime += 10000;
}
results.diag = topic('diag').map((m) => ({ ...JSON.parse(m.message), at: m.at, retain: m.retain }));
results.state = Object.keys(JSON.parse(topic('state').pop().message));
// A poll whose slow block fails publishes no diag, however long since the last.
uptime += 120000;
sent.length = 0;
poll(settings(), null);
results.afterSlowFailure = topic('diag').length;
console.log(JSON.stringify(results));
"""


def test_the_bridge_publishes_slow_readings_at_most_once_per_republish_period(
    tmp_path: Path,
) -> None:
    results = drive(tmp_path, DIAG)

    diag = results["diag"]
    assert len(diag) >= 9 and all(m["retain"] for m in diag)
    times = [m["at"] for m in diag]
    assert min(b - a for a, b in zip(times, times[1:], strict=False)) >= results["republishMs"]
    # slow(n) holds n + i at H:(100 + i), so these registers show the poll.
    first = diag[0]
    assert {
        key: first[key] for key in ("fan_speed", "t3", "high_pressure", "compressor_hours")
    } == {
        "fan_speed": 2,
        "t3": 6,
        "high_pressure": 16,
        "compressor_hours": 22,
    }
    assert set(first) - {"at", "retain"} == {
        "fan_speed",
        "expansion_valve",
        "t3",
        "tp",
        "th",
        "t2",
        "t2b",
        "high_pressure",
        "outdoor_current",
        "compressor_hours",
    }
    assert results["afterSlowFailure"] == 0
    assert set(results["state"]) == {
        "heating",
        "dhw",
        "fast_dhw",
        "forced_dhw",
        "mode_set",
        "mode",
        "t1s",
        "t5s",
        "curve_enabled",
        "curve",
        "compressor_hz",
        "operating_mode",
        "activity",
        "dhw_valve",
        "tw_in",
        "tw_out",
        "t4",
        "t1",
        "t5",
        "fault",
        "defrost",
        "internal_pump",
        "external_pump",
        "alarm",
        "running",
        "backup_heater",
        "tank_heater",
    }, "the slow readings stay out of the state"


def test_the_bridge_reads_the_electric_heaters_from_h129(tmp_path: Path) -> None:
    results = drive(
        tmp_path,
        r"""
const flags = (h129) => {
  const block = slow(0);
  block[29] = h129;
  poll(settings(), block);
  const s = JSON.parse(run('JSON.stringify(snapshot())'));
  return [s.backup_heater, s.tank_heater, s.running];
};
console.log(JSON.stringify([flags(0), flags(1), flags(2), flags(4), flags(0x2000)]));
""",
    )

    assert results == [
        [False, False, False],
        [True, False, False],
        [True, False, False],
        [False, True, False],
        [False, False, True],
    ]


FAST_DHW = r"""
const results = {};
poll(settings());
results.resting = JSON.parse(run('JSON.stringify(snapshot())'));
results.onWrote = request("{ name: 'fast_dhw', value: true }", 0);
results.onValue = calls[calls.length - 2].params;
results.on = JSON.parse(run('JSON.stringify(snapshot())'));
results.repeated = request("{ name: 'fast_dhw', value: true }", 1);
results.offWrote = request("{ name: 'fast_dhw', value: false }", 1);
results.offValue = calls[calls.length - 2].params;
results.off = JSON.parse(run('JSON.stringify(snapshot())'));
results.invalid = run("parse('fast_dhw', '1')");
// The heat pump ends a forced run by itself, which is a change at the controller.
const forced = settings();
forced[7] = 1;
poll(forced);
sent.length = 0;
poll(settings());
results.ended = topic('changed').map((m) => JSON.parse(m.message));
console.log(JSON.stringify(results));
"""


def test_the_bridge_forces_dhw_heating_on_with_1_and_off_with_2(tmp_path: Path) -> None:
    results = drive(tmp_path, FAST_DHW)

    assert results["resting"]["fast_dhw"] is False
    assert results["resting"]["forced_dhw"] == 0
    assert results["onWrote"] is True
    assert results["onValue"]["addr"] == 7
    assert results["onValue"]["value"] == 1
    assert results["on"]["fast_dhw"] is True
    assert results["repeated"] is False, "a request for what it already shows is not written"
    assert results["offWrote"] is True
    assert results["offValue"]["value"] == 2
    assert results["off"]["fast_dhw"] is False
    assert results["off"]["forced_dhw"] == 2, "the code is published as the register reads"
    assert results["invalid"] is None
    assert results["ended"] == [{"name": "fast_dhw", "from": True, "to": False}]


def test_the_bridge_announces_fast_dhw_as_a_switch_and_its_code_as_a_diagnostic(
    tmp_path: Path,
) -> None:
    configs = announced(tmp_path)

    switch = configs["homeassistant/switch/shelly_midea/fast_dhw/config"]["config"]
    assert switch["command_topic"] == "hydronicus/midea/set/fast_dhw"
    assert switch["state_topic"] == "hydronicus/midea/state"
    code = configs["homeassistant/sensor/shelly_midea/forced_dhw/config"]["config"]
    assert code["entity_category"] == "diagnostic"
    assert code["expire_after"] == 180


def test_the_bridge_announces_every_diagnostic_entity(tmp_path: Path) -> None:
    configs = announced(tmp_path)
    by_object = {
        topic.split("/")[3]: (topic.split("/")[1], sent) for topic, sent in configs.items()
    }

    expected = {
        "running": "state",
        "backup_heater": "state",
        "tank_heater": "state",
        "started": "bridge",
        "modbus_errors": "bridge",
        "mqtt_connects": "bridge",
        "fan_speed": "diag",
        "expansion_valve": "diag",
        "t3": "diag",
        "tp": "diag",
        "th": "diag",
        "t2": "diag",
        "t2b": "diag",
        "high_pressure": "diag",
        "outdoor_current": "diag",
        "compressor_hours": "diag",
        "changed": "changed",
    }
    for object_id, topic in expected.items():
        component, sent = by_object[object_id]
        config = sent["config"]
        assert sent["retain"], object_id
        assert config["state_topic"] == f"hydronicus/midea/{topic}", object_id
        assert "force_update" not in config, object_id
        if topic == "changed":
            assert "expire_after" not in config
            assert config["json_attributes_topic"] == "hydronicus/midea/changed"
        else:
            assert config["expire_after"] == 180, object_id
            assert config["entity_category"] == "diagnostic", object_id
        if topic == "state":
            assert component == "binary_sensor", object_id
    assert by_object["started"][1]["config"]["device_class"] == "timestamp"
    for object_id in ("modbus_errors", "mqtt_connects", "compressor_hours"):
        assert by_object[object_id][1]["config"]["state_class"] == "total_increasing"
