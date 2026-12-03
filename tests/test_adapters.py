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
    assert registers == {0, 1, 2, 4, 5, 6}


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
  Timer: { set: () => 1, clear: () => {} },
};
vm.createContext(context);
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), context);
for (const key of Object.keys(configs)) delete configs[key];
vm.runInContext("onHomeAssistantStatus('homeassistant/status', 'online')", context);
console.log(JSON.stringify(configs));
"""


def announced(tmp_path: Path) -> dict[str, dict[str, Any]]:
    """Every discovery config the bridge announces, by topic."""
    configs: dict[str, dict[str, Any]] = run_node(tmp_path, DISCOVERY_HARNESS)
    return configs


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
        if sent["config"]["state_topic"] == "hydronicus/midea/state"
        and topic.split("/")[1] in {"sensor", "binary_sensor"}
    }
    assert set(expiring) == readings | {"modbus_healthy"}
    assert {"tw_in", "t4", "compressor_hz", "activity", "internal_pump"} <= readings
    assert "handover" not in expiring, "a handover outlasts the bridge"
    assert "write_result" not in expiring, "the last write is an event, not a reading"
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
