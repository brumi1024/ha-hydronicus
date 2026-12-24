// Phase 2 of the Hydronicus Modbus bridge: a Midea heat pump on MQTT.
//
// In cooling, the handover switches zone 1 off instead of on: the wired
// controller knows no dew point, so it must not cool unattended.
//
// It polls the heat pump's holding registers through the Shelly Pro Modbus
// Add-on, publishes them to Home Assistant over MQTT with discovery, and
// executes whitelisted write requests from Home Assistant. It holds no control
// logic of its own except the handover: once Home Assistant's heartbeat has
// been missing for CONFIG.handoverMs, it restores each fallback setting once,
// so the wired controller runs the heat pump by itself, and then writes nothing
// until a heartbeat returns.
//
// Writes are off until CONFIG.writesEnabled is true. Every write reads the
// register first and changes only its own bit or byte, is sent only when the
// value differs, is held to a daily budget per setting (turning heating or DHW
// off counts but is never refused), and is read back after CONFIG.settleMs;
// the result is published. A request that passes is written at once.
//
// No entity is bound to the Shelly's MQTT connection, so a short reconnect
// changes nothing in Home Assistant. The health and the readings expire
// instead, EXPIRE_AFTER_S after their last publish, which shows a bridge that
// is really gone as unavailable. A reconnect is counted on <base>/bridge.
//
// Topics, with <base> = CONFIG.base:
//   <base>/state          retained JSON of every mapped value, at least every
//                         CONFIG.republishMs while Modbus answers
//   <base>/modbus_healthy retained ON or OFF, at least every CONFIG.republishMs
//   <base>/handover       retained ON or OFF
//   <base>/write_result   JSON of the last write or refusal
//   <base>/bridge         retained JSON about the bridge itself: when it started,
//                         failed Modbus calls and MQTT connects since; at least
//                         every CONFIG.republishMs, whether or not Modbus answers
//   <base>/diag           retained JSON of slow diagnostic readings, from a good
//                         poll and at most once per CONFIG.republishMs
//   <base>/changed        JSON {name, from, to} of a setting that changed without
//                         a write of the bridge's
//   <base>/set/<name>     a requested value from Home Assistant
//   <base>/heartbeat      any message from Home Assistant, at least every minute
//
// Shelly scripts have no hoisting, at most 5 timers and 5 RPC calls in
// progress, so Modbus calls go strictly one at a time. Deeply nested callbacks
// can crash a Shelly, so callbacks stay shallow. The script's heap is about
// 25 KB and running out of it stops the script, so nothing is allocated per
// poll that need not be, and JSON is built only when it is published.

// Equals the Hydronicus release this script ships with; sent as sw_version.
var VERSION = '4.1.0';

var CONFIG = {
  serialId: 100,
  slaveId: 16, // the address the register scan found
  base: 'hydronicus/midea',
  discoveryPrefix: 'homeassistant',
  pollMs: 10000,
  gapMs: 100,
  rpcTimeoutMs: 10000,
  failuresBeforeUnhealthy: 3,
  writesEnabled: false,
  // The controller keeps written settings across a power cycle, so every write
  // wears its memory: at most this many writes per setting within a day.
  dailyWriteBudget: 50,
  settleMs: 1500, // before the read-back
  handoverMs: 600000, // without a heartbeat
  // Restored once at handover, by the mode the heat pump is set to: heating
  // goes back to the wired controller, cooling stops.
  fallback: { heat: { heating: true }, cool: { heating: false } },
  // t1s takes t1s_cool while the mode is cool; ceilings condense below about 16 °C.
  limits: { t5s: [40, 55], t1s: [25, 50], t1s_cool: [16, 22], curve: [1, 9] },
  republishMs: 60000 // the state and the health are published at least this often
};

// Home Assistant marks the health and the readings unavailable this long after
// their last publish: three republish periods, so one late or lost publish
// never expires a value, and a bridge that is gone shows within minutes.
var EXPIRE_AFTER_S = 3 * CONFIG.republishMs / 1000;

// The whitelist: each writable setting, its register, and its bits or byte.
var SETTINGS = {
  heating: { reg: 0, mask: 0x0002, kind: 'bit', offSafe: true },
  mode: { reg: 1, mask: 0xffff, kind: 'mode' },
  dhw: { reg: 0, mask: 0x0004, kind: 'bit', offSafe: true },
  curve_enabled: { reg: 5, mask: 0x1000, kind: 'bit' },
  t1s: { reg: 2, mask: 0x00ff, kind: 'byte' },
  curve: { reg: 6, mask: 0x00ff, kind: 'byte' },
  t5s: { reg: 4, mask: 0xffff, kind: 'word' },
  // Forced DHW heating, the wired controller's fast DHW: 1 forces it on and 2
  // off, after the community register lists; the heat pump ends it by itself
  // once the tank is at its setpoint.
  fast_dhw: { reg: 7, mask: 0xffff, kind: 'forced' }
};

// The names a request may use, checked as a list so that a topic such as
// set/constructor can never match a property every object inherits.
var NAMES = ['heating', 'mode', 'dhw', 'curve_enabled', 't1s', 'curve', 't5s', 'fast_dhw'];

// The modes a request may set; auto is left to the wired controller, since
// Hydronicus sequences every change between heating and cooling itself.
var MODES = { Heat: 3, Cool: 2 };

function modeName(value) {
  if (value === 3) return 'Heat';
  if (value === 2) return 'Cool';
  if (value === 1) return 'Auto';
  return null;
}

function writable(name) {
  return NAMES.indexOf(name) >= 0;
}

var BLOCKS = [[0, 11], [100, 32]];

var raw = {};
var state = {
  healthy: null,
  failures: 0,
  handover: false,
  heartbeatAt: 0,
  budget: {}, // setting -> {start: uptime ms its day began, count: writes since}
  queue: [], // pending {name, value, handover}
  job: null, // the write in progress
  handoverFailed: false, // a fallback write of this handover was not confirmed
  published: '',
  publishedAt: 0,
  healthAt: 0, // uptime ms of the last health publish
  seq: 0,
  watchdog: null,
  timer: null,
  announceAt: 0, // where the next discovery config starts in entities()
  announceTimer: null,
  block: 0,
  ok: false,
  slow: false, // the slow block, H:100 to H:131, was read in this cycle
  diagAt: null, // uptime ms of the last diag publish
  bridgeAt: null, // uptime ms of the last bridge publish
  startMs: 0, // uptime ms when the script started
  started: null, // unix time the script started, once the clock is known
  errors: 0, // failed Modbus calls since the start
  connects: 0, // MQTT connects since the start
  seen: {} // setting -> the value the bridge last saw, or null to learn it again
};

function uptimeMs() {
  return Shelly.getComponentStatus('sys').uptime * 1000;
}

function signed16(v) {
  return v >= 32768 ? v - 65536 : v;
}

function bit(reg, mask) {
  return raw[reg] === undefined ? null : (raw[reg] & mask) !== 0;
}

function lo(reg) {
  return raw[reg] === undefined ? null : raw[reg] & 255;
}

function word(reg) {
  return raw[reg] === undefined ? null : signed16(raw[reg]);
}

function current(name) {
  var s = SETTINGS[name];
  if (s.kind === 'bit') return bit(s.reg, s.mask);
  if (s.kind === 'byte') return lo(s.reg);
  if (s.kind === 'forced') return raw[s.reg] === undefined ? null : raw[s.reg] === 1;
  return word(s.reg);
}

function cooling() {
  return word(1) === 2;
}

// What the heat pump does, in words. The operating mode, H:101, reads 3 through a
// DHW run on a 2018 controller and 0 while it switches over, so a DHW run shows
// only as SV1, the valve to the tank coil (H:129 bit 4).
var ACTIVITIES = ['fault', 'defrost', 'standby', 'dhw', 'heating', 'cooling', 'other'];

function activity() {
  var mode = word(101);
  if (mode === null) return null;
  if (word(124)) return 'fault';
  if (bit(128, 0x0002)) return 'defrost';
  if (mode === 0) return 'standby';
  if (bit(129, 0x0010)) return 'dhw';
  if (mode === 3) return 'heating';
  if (mode === 2) return 'cooling';
  return 'other';
}

function snapshot() {
  return {
    heating: bit(0, 0x0002),
    dhw: bit(0, 0x0004),
    mode_set: word(1),
    mode: modeName(word(1)),
    t1s: lo(2),
    t5s: word(4),
    curve_enabled: bit(5, 0x1000),
    curve: lo(6),
    fast_dhw: current('fast_dhw'),
    forced_dhw: word(7),
    compressor_hz: word(100),
    operating_mode: word(101),
    activity: activity(),
    dhw_valve: bit(129, 0x0010),
    tw_in: word(104),
    tw_out: word(105),
    t4: word(107),
    t1: word(110),
    t5: word(115),
    fault: word(124),
    defrost: bit(128, 0x0002),
    internal_pump: bit(129, 0x0008),
    external_pump: bit(129, 0x0040),
    alarm: bit(129, 0x1000),
    running: bit(129, 0x2000),
    backup_heater: bit(129, 0x0003), // IBH1 or IBH2
    tank_heater: bit(129, 0x0004) // TBH
  };
}

function publish(topic, message, retain) {
  if (MQTT.isConnected()) MQTT.publish(CONFIG.base + '/' + topic, message, 1, retain);
}

function publishState() {
  // Nothing is published before the first good read: a state of nulls would
  // show every switch off for a moment, which Home Assistant would log and
  // Hydronicus could take for a real change.
  if (raw[0] === undefined || raw[101] === undefined) return;
  var text = JSON.stringify(snapshot());
  // An unchanged state is sent again now and then, so that Home Assistant
  // sees a fresh reading of a temperature that has not moved.
  if (text === state.published && uptimeMs() - state.publishedAt < CONFIG.republishMs) return;
  state.published = text;
  state.publishedAt = uptimeMs();
  publish('state', text, true);
}

// The health is sent on every change and again once CONFIG.republishMs has
// passed, so that its expiry never runs out while the bridge is alive.
function publishHealth(force) {
  if (state.healthy === null) return;
  if (!force && uptimeMs() - state.healthAt < CONFIG.republishMs) return;
  state.healthAt = uptimeMs();
  publish('modbus_healthy', state.healthy ? 'ON' : 'OFF', true);
}

// The bridge about itself, sent like the health. The start time is worked
// back from the uptime once the clock is known, so a late clock still gives it.
function publishBridge(force) {
  var now;
  if (!force && state.bridgeAt !== null && uptimeMs() - state.bridgeAt < CONFIG.republishMs) return;
  state.bridgeAt = uptimeMs();
  if (state.started === null) {
    now = Shelly.getComponentStatus('sys').unixtime;
    if (now) state.started = Math.round(now - (state.bridgeAt - state.startMs) / 1000);
  }
  publish('bridge', JSON.stringify({ started: state.started, modbus_errors: state.errors, mqtt_connects: state.connects }), true);
}

// The slow readings change every poll, so they are kept out of the state,
// whose every change is a publish and a recorder row of the fresh readings,
// and sent at most once per CONFIG.republishMs, from a poll that read them.
function publishDiag() {
  if (!state.slow || (state.diagAt !== null && uptimeMs() - state.diagAt < CONFIG.republishMs)) return;
  state.diagAt = uptimeMs();
  publish('diag', JSON.stringify({
    fan_speed: raw[102],
    expansion_valve: raw[103],
    t3: word(106),
    tp: word(108),
    th: word(109),
    t2: word(112),
    t2b: word(113),
    high_pressure: raw[116],
    outdoor_current: raw[118],
    compressor_hours: raw[122]
  }), true);
}

function shown(name, value) {
  return name === 'mode' ? modeName(value) || value : value;
}

// Reports each setting that reads differently from what the bridge last saw.
// The first read of a setting only learns it, and a write of the bridge's that
// its read-back confirms is learned before this runs, so it is never reported.
function noticeChanges() {
  var i, name, now, was;
  for (i = 0; i < NAMES.length; i++) {
    name = NAMES[i];
    now = current(name);
    if (now === null) continue;
    was = state.seen[name];
    if (was !== undefined && was !== null && was !== now) {
      print('[bridge] ' + name + ' changed without the bridge');
      publish('changed', JSON.stringify({ name: name, from: shown(name, was), to: shown(name, now) }), false);
    }
    state.seen[name] = now;
  }
}

function setHealthy(value) {
  if (state.healthy === value) return;
  state.healthy = value;
  print('[bridge] modbus_healthy = ' + value);
  publishHealth(true);
}

function report(name, requested, readBack, ok, reason) {
  var result = { name: name, requested: requested, read_back: readBack, ok: ok, reason: reason };
  print('[bridge] write ' + JSON.stringify(result));
  publish('write_result', JSON.stringify(result), false);
}

function later(ms, fn) {
  if (state.timer !== null) Timer.clear(state.timer);
  state.timer = Timer.set(ms, false, function () {
    state.timer = null;
    fn();
  });
}

function stopWatchdog() {
  if (state.watchdog !== null) Timer.clear(state.watchdog);
  state.watchdog = null;
}

// One Modbus call; done(result, error) runs exactly once.
function modbus(method, params, done) {
  state.seq++;
  var seq = state.seq;
  function finish(result, error) {
    if (seq !== state.seq) return;
    state.seq++;
    if (error) state.errors++;
    stopWatchdog();
    done(result, error);
  }
  function onTimeout() {
    state.watchdog = null;
    finish(null, 'no callback');
  }
  function onResult(result, code, message) {
    if (code !== 0) finish(null, 'error ' + code + ': ' + message);
    else finish(result || {}, null);
  }
  params.id = CONFIG.serialId;
  params.sid = CONFIG.slaveId;
  state.watchdog = Timer.set(CONFIG.rpcTimeoutMs, false, onTimeout);
  try {
    Shelly.call('MbRtuClient.' + method, params, onResult);
  } catch (e) {
    finish(null, 'refused: ' + e.message);
  }
}

// The value to write into a register that holds old, or null if invalid.
function encode(s, old, value) {
  if (s.kind === 'bit') return value ? old | s.mask : old & (0xffff ^ s.mask);
  if (s.kind === 'byte') return (old & 0xff00) | (value & 0xff);
  if (s.kind === 'forced') return value ? 1 : 2;
  return value & 0xffff; // a word or a mode
}

function parse(name, text) {
  var s = SETTINGS[name];
  if (s.kind === 'bit' || s.kind === 'forced') {
    if (text === 'ON') return true;
    if (text === 'OFF') return false;
    return null;
  }
  if (s.kind === 'mode') return MODES[text] === 2 || MODES[text] === 3 ? MODES[text] : null;
  var n = Number(text);
  if (!(n === Math.floor(n))) return null;
  // Every numeric setting has limits; one without them is never written.
  var range = name === 't1s' && cooling() ? CONFIG.limits.t1s_cool : CONFIG.limits[name];
  if (!range || !(n >= range[0] && n <= range[1])) return null;
  return n;
}

var DAY_MS = 86400000;

// This setting's day of writes, begun anew once a day has passed.
function budgetDay(name) {
  var day = state.budget[name];
  if (day === undefined || uptimeMs() - day.start >= DAY_MS) {
    day = { start: uptimeMs(), count: 0 };
    state.budget[name] = day;
  }
  return day;
}

// Checks a request; returns why it is refused, or null. A handover write skips
// only the handover and budget checks.
function refusal(job) {
  var name = job.name;
  var value = job.value;
  var s = SETTINGS[name];
  if (!CONFIG.writesEnabled) return 'writes disabled';
  if (!state.healthy) return 'modbus unhealthy';
  if (state.handover && !job.handover) return 'handover active';
  if (current(name) === value) return 'unchanged';
  var exempt = job.handover || (s.offSafe && value === false);
  var day = budgetDay(name);
  if (!exempt && day.count >= CONFIG.dailyWriteBudget) {
    return 'daily write budget of ' + CONFIG.dailyWriteBudget + ' used for ' + Math.ceil((DAY_MS - (uptimeMs() - day.start)) / 60000) + ' min';
  }
  return null;
}

// Every write counts against the budget, an exempt one too, since it wears the
// memory just the same.
function rememberWrite(name) {
  budgetDay(name).count++;
  try {
    Script.storage.setItem('b', JSON.stringify(state.budget));
  } catch (e) {
    print('[bridge] could not store the write budget');
  }
}

// A write runs as a chain of top-level steps on state.job, since deeply nested
// callbacks can crash a Shelly: read, modify only this setting's bits, write,
// wait CONFIG.settleMs, read back, report.
function finishJob() {
  var job = state.job;
  if (job.handover && !job.ok) state.handoverFailed = true;
  state.job = null;
  publishState();
  later(CONFIG.gapMs, step);
}

function afterReadBack(result, error) {
  var job = state.job;
  var s = SETTINGS[job.name];
  if (error) {
    // Whether the write took is unknown, so the next read learns it again.
    state.seen[job.name] = null;
    report(job.name, job.value, null, false, 'read-back failed: ' + error);
  } else {
    raw[s.reg] = result.values[0];
    var back = current(job.name);
    job.ok = back === job.value;
    // What the setting reads now follows the bridge's own write, taken or not.
    state.seen[job.name] = back;
    noticeChanges();
    report(job.name, job.value, back, job.ok, job.ok ? 'written' : 'not taken by the heat pump');
  }
  finishJob();
}

function readBack() {
  modbus('ReadHoldingRegisters', { addr: SETTINGS[state.job.name].reg, qty: 1 }, afterReadBack);
}

function afterWrite(result, error) {
  var job = state.job;
  if (error) {
    state.seen[job.name] = null;
    report(job.name, job.value, current(job.name), false, 'write failed: ' + error);
    finishJob();
    return;
  }
  rememberWrite(job.name);
  later(CONFIG.settleMs, readBack);
}

function afterFreshRead(result, error) {
  var job = state.job;
  var s = SETTINGS[job.name];
  if (error) {
    report(job.name, job.value, null, false, 'read failed: ' + error);
    finishJob();
    return;
  }
  raw[s.reg] = result.values[0];
  // A change at the controller may first show here, and would otherwise end
  // as an unchanged request.
  noticeChanges();
  var why = refusal(job);
  if (why) {
    job.ok = why === 'unchanged';
    report(job.name, job.value, current(job.name), job.ok, why);
    finishJob();
    return;
  }
  modbus('WriteSingleRegister', { addr: s.reg, value: encode(s, raw[s.reg], job.value) }, afterWrite);
}

// Queues the fallback writes; the handover counts as done only once every one
// of them is confirmed, and endCycle queues them again until then.
function handOver() {
  var fallback = cooling() ? CONFIG.fallback.cool : CONFIG.fallback.heat;
  var names = Object.keys(fallback);
  var i;
  for (i = 0; i < state.queue.length; i++) {
    if (state.queue[i].last) return;
  }
  print('[bridge] no heartbeat for ' + CONFIG.handoverMs / 1000 + ' s: handing over to the wired controller' + (cooling() ? ' with cooling stopped' : ''));
  state.handoverFailed = false;
  for (i = 0; i < names.length; i++) state.queue.push({ name: names[i], value: fallback[names[i]], handover: true });
  state.queue.push({ name: '', last: true });
}

function nextJob() {
  var job = state.queue.splice(0, 1)[0];
  if (job.last) {
    if (state.handoverFailed) {
      print('[bridge] handover not confirmed; retrying next cycle');
    } else {
      state.handover = true;
      publish('handover', 'ON', true);
    }
    later(CONFIG.gapMs, step);
    return;
  }
  state.job = job;
  modbus('ReadHoldingRegisters', { addr: SETTINGS[job.name].reg, qty: 1 }, afterFreshRead);
}

function endCycle() {
  if (state.ok) {
    state.failures = 0;
    setHealthy(true);
    publishState();
    publishDiag();
  } else {
    state.failures++;
    if (state.failures >= CONFIG.failuresBeforeUnhealthy) setHealthy(false);
  }
  publishHealth(false);
  publishBridge(false);
  if (!state.handover && CONFIG.writesEnabled && uptimeMs() - state.heartbeatAt > CONFIG.handoverMs) handOver();
  state.block = 0;
  state.ok = false;
  state.slow = false;
  later(state.queue.length ? CONFIG.gapMs : CONFIG.pollMs, step);
}

function onBlock(result, error) {
  var block = BLOCKS[state.block];
  var i;
  if (result && result.values && result.values.length === block[1]) {
    for (i = 0; i < block[1]; i++) raw[block[0] + i] = result.values[i];
    if (state.block === 0) {
      state.ok = true;
      noticeChanges();
    } else {
      state.slow = true;
    }
  } else if (state.block === 0) {
    print('[bridge] read failed: ' + error);
  }
  state.block++;
  later(CONFIG.gapMs, step);
}

// The sequencer: pending writes first, between blocks, then the next block.
function step() {
  if (state.queue.length) {
    nextJob();
    return;
  }
  if (state.block >= BLOCKS.length || (state.block > 0 && !state.ok)) {
    endCycle();
    return;
  }
  var block = BLOCKS[state.block];
  modbus('ReadHoldingRegisters', { addr: block[0], qty: block[1] }, onBlock);
}

function onSet(topic, message) {
  var name = topic.slice(topic.lastIndexOf('/') + 1);
  if (!writable(name)) {
    report(name, message, null, false, 'not writable');
    return;
  }
  var value = parse(name, message);
  if (value === null) {
    report(name, message, current(name), false, 'invalid or outside limits');
    return;
  }
  state.queue.push({ name: name, value: value });
  // Between polls nothing is in flight, so start at once instead of waiting.
  if (state.job === null && state.watchdog === null) later(CONFIG.gapMs, step);
}

function onHeartbeat() {
  state.heartbeatAt = uptimeMs();
  if (state.handover) {
    state.handover = false;
    print('[bridge] heartbeat returned: Home Assistant has control again');
    publish('handover', 'OFF', true);
  }
}

// The water temperatures are Hydronicus's condensation reference, the
// compressor frequency gives it the compressor's starts and cycle length, and
// the outdoor reading feeds its heating curve and heating limit. It ages a
// reading by its last report. Home Assistant reports an MQTT sensor only when
// its value changes unless force_update is set, so without it a steady reading
// would look stale: cooling would block, a steady compressor would look
// unknown, and the heating curve would fall back or withhold its target on a
// calm night.
var FRESH = ['tw_in', 'tw_out', 't4', 'compressor_hz'];

// Every entity, one per ';', its fields split by '|': component, object id,
// name, topic under CONFIG.base, template, unit, device class, state class, and
// D for a diagnostic entity. The template is f for an ON or OFF flag, v for the
// value of the object id, another word for the value of that key, m for the
// mode, or empty for none. One string, built only while announcing and read
// one entity at a time, so it holds no memory between announcements.
function entities() {
  return 'switch|heating|Zone 1 heating or cooling|state|f;' +
    'select|mode|Mode|state|m;' +
    'switch|dhw|DHW|state|f;' +
    'switch|curve_enabled|Weather curve|state|f;' +
    'switch|fast_dhw|Fast DHW|state|f;' +
    'number|t5s|DHW setpoint|state|v|°C|temperature;' +
    'number|t1s|Zone 1 water setpoint|state|v|°C|temperature;' +
    'number|curve|Weather curve number|state|v;' +
    'sensor|tw_in|Water inlet|state|v|°C|temperature|measurement;' +
    'sensor|tw_out|Water outlet|state|v|°C|temperature|measurement;' +
    'sensor|t4|Outdoor|state|v|°C|temperature|measurement;' +
    'sensor|t1|Total water outlet|state|v|°C|temperature|measurement;' +
    'sensor|t5|DHW tank|state|v|°C|temperature|measurement;' +
    'sensor|compressor_hz|Compressor frequency|state|v|Hz|frequency|measurement;' +
    'sensor|activity|Activity|state|v||enum;' +
    'sensor|operating_mode|Operating mode code|state|v||||D;' +
    'sensor|forced_dhw|Forced DHW code|state|v||||D;' +
    'sensor|fault|Fault code|state|v;' +
    'binary_sensor|internal_pump|Internal pump|state|f||running;' +
    'binary_sensor|external_pump|External pump|state|f||running;' +
    'binary_sensor|defrost|Defrost|state|f||running;' +
    'binary_sensor|dhw_valve|DHW valve|state|f||opening;' +
    'binary_sensor|alarm|Alarm|state|f||problem;' +
    'binary_sensor|running|Running|state|f||running||D;' +
    'binary_sensor|backup_heater|Backup heater|state|f||heat||D;' +
    'binary_sensor|tank_heater|Tank heater|state|f||heat||D;' +
    'binary_sensor|modbus_healthy|Modbus healthy|modbus_healthy|||connectivity;' +
    'binary_sensor|handover|Handover to controller|handover;' +
    'sensor|write_result|Last write|write_result|reason;' +
    'sensor|changed|Last change at the controller|changed|name;' +
    'sensor|started|Bridge started|bridge|t||timestamp||D;' +
    'sensor|modbus_errors|Modbus errors|bridge|v|||total_increasing|D;' +
    'sensor|mqtt_connects|MQTT connects|bridge|v|||total_increasing|D;' +
    'sensor|fan_speed|Fan speed|diag|v|rpm||measurement|D;' +
    'sensor|expansion_valve|Expansion valve|diag|v|||measurement|D;' +
    'sensor|t3|Coil T3|diag|v|°C|temperature|measurement|D;' +
    'sensor|tp|Discharge Tp|diag|v|°C|temperature|measurement|D;' +
    'sensor|th|Suction Th|diag|v|°C|temperature|measurement|D;' +
    'sensor|t2|Refrigerant liquid T2|diag|v|°C|temperature|measurement|D;' +
    'sensor|t2b|Refrigerant gas T2B|diag|v|°C|temperature|measurement|D;' +
    'sensor|high_pressure|High pressure|diag|v|kPa|pressure|measurement|D;' +
    'sensor|outdoor_current|Outdoor unit current|diag|v|A|current|measurement|D;' +
    'sensor|compressor_hours|Compressor run time|diag|v|h|duration|total_increasing|D';
}

// The handover, the last write and the last change do not expire. The
// handover describes the heat pump's own settings, which outlast the bridge: a
// handover that happened stays true after the bridge is gone, and expiring it
// would read as no handover. The other two are events, not readings.
var EVENTS = ['handover', 'write_result', 'changed'];

function entityConfig(r) {
  var base = CONFIG.base;
  var c = { name: r[2], state_topic: base + '/' + r[3] };
  var t = r[4];
  var limits = CONFIG.limits[r[1]];
  if (t === 'f') c.value_template = "{{ 'ON' if value_json." + r[1] + " else 'OFF' }}";
  else if (t === 'm') c.value_template = "{{ value_json.mode if value_json.mode in ['Heat', 'Cool'] else 'None' }}";
  else if (t === 't') c.value_template = '{{ as_datetime(value_json.' + r[1] + ') if value_json.' + r[1] + ' else None }}';
  else if (t) c.value_template = '{{ value_json.' + (t === 'v' ? r[1] : t) + ' }}';
  if (r[5]) c.unit_of_measurement = r[5];
  if (r[6]) c.device_class = r[6];
  if (r[7]) c.state_class = r[7];
  if (r[8]) c.entity_category = 'diagnostic';
  if (r[0] === 'sensor' || r[0] === 'binary_sensor') {
    if (EVENTS.indexOf(r[3]) < 0) c.expire_after = EXPIRE_AFTER_S;
    else if (r[3] !== 'handover') c.json_attributes_topic = c.state_topic;
  } else {
    c.command_topic = base + '/set/' + r[1];
  }
  if (FRESH.indexOf(r[1]) >= 0) c.force_update = true;
  if (r[1] === 'mode') c.options = ['Heat', 'Cool'];
  if (r[1] === 'activity') c.options = ACTIVITIES;
  if (r[0] === 'number') {
    c.min = r[1] === 't1s' ? CONFIG.limits.t1s_cool[0] : limits[0];
    c.max = limits[1];
    c.step = 1;
    c.mode = 'box';
  }
  return c;
}

// Each entity is sent as a retained discovery config, a few per tick: the
// Shelly's MQTT queue is short and silently drops what overflows it, and a
// dropped config is an entity Home Assistant never creates.
var ANNOUNCE_BATCH = 3;
var ANNOUNCE_GAP_MS = 200;

function announceSome() {
  state.announceTimer = null;
  var id = Shelly.getDeviceInfo().id;
  var device = { identifiers: [id + '_midea'], name: 'Midea heat pump', manufacturer: 'Midea', sw_version: VERSION };
  var list = entities();
  var at = state.announceAt;
  var sent = 0;
  var end, r, c;
  while (at < list.length && sent < ANNOUNCE_BATCH) {
    end = list.indexOf(';', at);
    if (end < 0) end = list.length;
    r = list.slice(at, end).split('|');
    at = end + 1;
    c = entityConfig(r);
    c.unique_id = id + '_midea_' + r[1];
    c.device = device;
    MQTT.publish(CONFIG.discoveryPrefix + '/' + r[0] + '/' + id + '_midea/' + r[1] + '/config', JSON.stringify(c), 1, true);
    sent++;
  }
  state.announceAt = at;
  if (at < list.length) state.announceTimer = Timer.set(ANNOUNCE_GAP_MS, false, announceSome);
}

// Begins again from the first entity; a round already under way restarts at
// its next tick instead of running twice.
function announce() {
  state.announceAt = 0;
  if (state.announceTimer === null) announceSome();
}

function onConnect() {
  print('[bridge] MQTT connected');
  announce();
  state.published = '';
  state.diagAt = null;
  publishHealth(true);
  publishBridge(true);
  publish('handover', state.handover ? 'ON' : 'OFF', true);
  publishState();
}

function onMqttConnect() {
  state.connects++;
  onConnect();
}

function onHomeAssistantStatus(topic, message) {
  if (message === 'online') onConnect();
}

function main() {
  try {
    var budget = Script.storage.getItem('b');
    if (budget) state.budget = JSON.parse(budget);
  } catch (e) {
    state.budget = {};
  }
  // Uptime restarts with a reboot, so a day of writes keeps its count and
  // begins again now, and a reboot never frees the budget early.
  var names = Object.keys(state.budget);
  var i;
  for (i = 0; i < names.length; i++) state.budget[names[i]].start = uptimeMs();
  state.heartbeatAt = uptimeMs();
  state.startMs = uptimeMs();
  try {
    MQTT.setConnectHandler(onMqttConnect);
    MQTT.subscribe(CONFIG.base + '/set/+', onSet);
    MQTT.subscribe(CONFIG.base + '/heartbeat', onHeartbeat);
    MQTT.subscribe(CONFIG.discoveryPrefix + '/status', onHomeAssistantStatus);
  } catch (e) {
    print('[bridge] MQTT is not enabled: set the broker in the Shelly settings, then start this script again (' + e.message + ')');
    return;
  }
  if (MQTT.isConnected()) onConnect();
  print('[bridge] started; writes ' + (CONFIG.writesEnabled ? 'enabled' : 'disabled'));
  step();
}

main();
