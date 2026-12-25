import json
import logging
from datetime import datetime, timedelta, timezone
from threading import Thread

import pytest

from boiler_relay import zone as zone_module
from boiler_relay.config import MQTTConfig, RedisConfig, ValveLimitsConfig, ZoneConfig
from boiler_relay.outputs import GPIOOutput, MQTTRelay
from boiler_relay.zone import Zone

SENSOR = "/home/sensors/a"
STATE = f"{SENSOR}/heating_cooling_state"
CONTROL = f"{SENSOR}/control_value"
REDIS = RedisConfig(host="redis.local", port=6380)
MQTT = MQTTConfig(host="broker.local", port=1883, keep_alive=60)
VALVE = {"type": "gpio", "pin": "P8_10"}
RELAY = {"type": "MQTTRelay", "topic": "cmnd/x/ZbSend", "device": "0xB5EA"}


class FixedPID:
  def __init__(self, value):
    self.value = value
    self.setpoint = None
    self.components = (0, 0, 0)
    self.resets = 0

  def __call__(self, current):
    return self.value

  def reset(self):
    self.resets += 1


class RecordingOutput:
  def __init__(self):
    self.values = []
    self.deactivations = []
    self.stopped = False

  def activate(self, value):
    self.values.append(value)

  def deactivate(self, wait=False):
    self.deactivations.append(wait)

  def status(self):
    return None

  def stop(self):
    self.stopped = True


def timestamp(age=0):
  moment = datetime.now(timezone.utc) - timedelta(seconds=age)
  return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def make_zone(outputs=(), active_low=False, mqtt=MQTT, **changes):
  config = ZoneConfig(
    sensor_path=SENSOR,
    name="Bedrooms",
    outputs=list(outputs),
    pid_interval="10",
    system="hydronic",
    active_low=active_low,
    **changes,
  )
  return Zone(config, REDIS, mqtt)


def make_fixed_zone(value, outputs=(), **changes):
  zone = make_zone(outputs, **changes)
  zone.pid = FixedPID(value)
  return zone


def seed(redis_client, current=None, target=None, state=None, age=0, sample_time=None):
  if current is not None:
    reading = {"value": current, "time": sample_time or timestamp(age)}
    redis_client.set(f"{SENSOR}/current_temperature", json.dumps(reading))
  if target is not None:
    redis_client.set(f"{SENSOR}/target_temperature", json.dumps({"value": target}))
  if state is not None:
    redis_client.set(f"{SENSOR}/target_heatingcooling_state", state)


def published_states(redis_client, run_ticks, zone, ticks):
  states = []
  run_ticks(zone, ticks, on_tick=lambda: states.append(int(redis_client.get(STATE))))
  return states


def test_zone_is_named_and_reads_its_sensor(redis_client, gpio):
  zone = make_zone()

  assert zone.name == "Bedrooms"
  assert zone.input_path == SENSOR
  assert zone.output_path == CONTROL


def test_zone_opens_one_redis_connection_from_the_config(redis_client, redis_connections, gpio):
  make_zone([VALVE])

  assert redis_connections == [{"host": "redis.local", "port": 6380, "db": 0}]


def test_zone_builds_an_output_for_each_config_entry(redis_client, gpio):
  zone = make_zone([VALVE, {"type": "gpio", "pin": "P8_14"}])

  assert [type(output) for output in zone.outputs] == [GPIOOutput, GPIOOutput]
  assert [output.pin for output in zone.outputs] == ["P8_10", "P8_14"]


def test_zone_builds_a_relay_with_the_mqtt_config(redis_client):
  zone = make_zone([RELAY])

  assert isinstance(zone.outputs[0], MQTTRelay)
  assert zone.outputs[0].mqtt_config is MQTT


@pytest.mark.parametrize("active_low", [True, False])
def test_gpio_outputs_inherit_zone_active_low(redis_client, gpio, active_low):
  zone = make_zone([VALVE], active_low=active_low)

  assert zone.outputs[0].active_low is active_low


def test_zone_rejects_an_unsupported_output_type(redis_client, gpio):
  with pytest.raises(ValueError, match="Toaster"):
    make_zone([{"type": "Toaster"}])


def test_zone_rejects_a_relay_without_mqtt_config(redis_client):
  with pytest.raises(ValueError, match="mqtt"):
    make_zone([RELAY], mqtt=None)


def test_zone_without_outputs_has_none(redis_client, gpio):
  assert make_zone().outputs == []


def test_pid_gains_come_from_the_zone_config(redis_client, gpio):
  zone = make_zone(pid={"kp": 2, "ki": 0.5, "kd": 0.25})

  assert (zone.pid.kp, zone.pid.ki, zone.pid.kd) == (2, 0.5, 0.25)
  assert zone.pid.integral_cap == 1.0
  assert zone.pid.sample_time == 10.0


def test_the_integral_cap_comes_from_the_zone_config(redis_client, gpio):
  assert make_zone(pid={"integral_cap": 0.3}).pid.integral_cap == 0.3


def test_duty_window_comes_from_control_interval(redis_client, gpio):
  assert make_zone().duration == 10 * 60 / 5
  assert make_zone(control_interval=5).duration == 5 * 60 / 5


def test_start_starts_outputs_then_the_zone_thread(redis_client, gpio, monkeypatch):
  zone = make_zone()
  started = []
  zone.outputs = [RecordingOutput()]
  monkeypatch.setattr(zone.outputs[0], "start", lambda: started.append("output"), raising=False)
  monkeypatch.setattr(Thread, "start", lambda self: started.append("zone"))

  zone.start()

  assert started == ["output", "zone"]


def test_cold_room_calls_for_heat(redis_client, gpio, run_ticks):
  seed(redis_client, current=15, target=21)
  zone = make_zone()
  zone.pid.sample_time = 0

  run_ticks(zone, 1)

  assert float(redis_client.get(CONTROL)) > 0


def test_warm_room_calls_for_nothing(redis_client, gpio, run_ticks):
  seed(redis_client, current=25, target=21)
  zone = make_zone()
  zone.pid.sample_time = 0

  run_ticks(zone, 1)

  assert float(redis_client.get(CONTROL)) == 0


def test_control_value_is_limited_to_unit_range(redis_client, gpio, run_ticks):
  seed(redis_client, current=-40, target=40)
  zone = make_zone()
  zone.pid.sample_time = 0

  run_ticks(zone, 3)

  assert 0 <= float(redis_client.get(CONTROL)) <= 1


def test_records_sample_time(redis_client, gpio, run_ticks):
  reported = timestamp()
  seed(redis_client, current=18, target=21, sample_time=reported)
  zone = make_zone()

  run_ticks(zone, 1)

  assert zone.last_sample_time == reported


def test_missing_temperature_calls_for_nothing(redis_client, gpio, run_ticks):
  seed(redis_client, target=21, state=1)
  zone = make_zone()

  run_ticks(zone, 1)

  assert float(redis_client.get(CONTROL)) == 0
  assert redis_client.get(STATE) == b"0"


def test_a_stale_reading_at_startup_calls_for_nothing(redis_client, gpio, run_ticks, caplog):
  seed(redis_client, current=14.6, target=21, state=1, age=14 * 24 * 3600)
  zone = make_zone()
  zone.pid.sample_time = 0

  with caplog.at_level(logging.WARNING, logger="boiler_relay.zone"):
    run_ticks(zone, 2)

  assert float(redis_client.get(CONTROL)) == 0
  assert redis_client.get(STATE) == b"0"
  assert [r.getMessage() for r in caplog.records].count("zone Bedrooms: temperature reading is stale since "
    + zone.last_sample_time + ", calling for no heat") == 1


def test_a_reading_inside_the_limit_is_used(redis_client, gpio, run_ticks):
  seed(redis_client, current=15, target=21, age=3600)
  zone = make_zone()
  zone.pid.sample_time = 0

  run_ticks(zone, 1)

  assert float(redis_client.get(CONTROL)) > 0


def test_a_reading_that_stops_changing_goes_stale(redis_client, gpio, run_ticks, monkeypatch):
  clock = [1000.0]
  monkeypatch.setattr(zone_module, "monotonic", lambda: clock[0])
  seed(redis_client, current=15, target=21)
  zone = make_zone()
  zone.pid.sample_time = 0

  run_ticks(zone, 1)
  assert float(redis_client.get(CONTROL)) > 0

  clock[0] += zone_module.STALE_AFTER + 1
  run_ticks(zone, 1)
  assert float(redis_client.get(CONTROL)) == 0


def test_a_new_sample_time_makes_the_reading_fresh_again(redis_client, gpio, run_ticks, monkeypatch):
  clock = [1000.0]
  monkeypatch.setattr(zone_module, "monotonic", lambda: clock[0])
  seed(redis_client, current=15, target=21)
  zone = make_zone()
  zone.pid.sample_time = 0
  run_ticks(zone, 1)

  clock[0] += zone_module.STALE_AFTER + 1
  run_ticks(zone, 1)
  assert float(redis_client.get(CONTROL)) == 0

  seed(redis_client, current=15, target=21, sample_time="2099-01-01T00:00:00Z")
  run_ticks(zone, 1)
  assert float(redis_client.get(CONTROL)) > 0


def test_going_stale_resets_the_pid(redis_client, gpio, run_ticks):
  seed(redis_client, current=15, target=21, age=3 * 3600)
  zone = make_fixed_zone(1)

  run_ticks(zone, 3)

  assert zone.pid.resets == 1


def test_an_unreadable_sample_time_is_treated_as_fresh(redis_client, gpio, run_ticks, caplog):
  seed(redis_client, current=15, target=21, sample_time="t0")
  zone = make_zone()
  zone.pid.sample_time = 0

  with caplog.at_level(logging.WARNING, logger="boiler_relay.zone"):
    run_ticks(zone, 1)

  assert float(redis_client.get(CONTROL)) > 0
  assert "cannot read the sample time" in caplog.text


@pytest.mark.parametrize("value", ["2", "3", "9", "junk"])
def test_unsupported_target_states_are_off_and_warned_once(redis_client, gpio, run_ticks, caplog, value):
  seed(redis_client, current=20, target=21, state=value)
  zone = make_fixed_zone(1)
  output = RecordingOutput()
  zone.outputs = [output]

  with caplog.at_level(logging.WARNING, logger="boiler_relay.zone"):
    run_ticks(zone, 3)

  assert output.values == [0, 0, 0]
  assert redis_client.get(STATE) == b"0"
  assert caplog.text.count("unsupported target state") == 1


def test_a_supported_state_clears_the_warning(redis_client, gpio, run_ticks, caplog):
  seed(redis_client, current=20, target=21, state=2)
  zone = make_fixed_zone(1)

  with caplog.at_level(logging.INFO, logger="boiler_relay.zone"):
    run_ticks(zone, 1)
    seed(redis_client, state=1)
    run_ticks(zone, 1)

  assert "target state is back to normal" in caplog.text


def test_duty_cycle_matches_control_value(redis_client, gpio, run_ticks):
  seed(redis_client, current=20, target=21, state=1)
  zone = make_fixed_zone(0.25)

  states = published_states(redis_client, run_ticks, zone, 120)

  on_ticks = int(0.25 * zone.duration)
  assert states == [1] * on_ticks + [0] * (120 - on_ticks)


def test_cycle_wraps_after_full_duration(redis_client, gpio, run_ticks):
  seed(redis_client, current=20, target=21, state=1)
  zone = make_fixed_zone(0.1)

  states = published_states(redis_client, run_ticks, zone, 121)

  assert states[0] == 1
  assert states[120] == 1


def test_off_state_never_opens_valve(redis_client, gpio, run_ticks):
  seed(redis_client, current=20, target=21, state=0)
  zone = make_fixed_zone(1)

  states = published_states(redis_client, run_ticks, zone, 5)

  assert set(states) == {0}


def test_waits_without_target_state(redis_client, gpio, run_ticks):
  seed(redis_client, current=20, target=21)
  output = RecordingOutput()
  zone = make_fixed_zone(1)
  zone.outputs = [output]

  run_ticks(zone, 3)

  assert redis_client.get(STATE) is None
  assert output.values == []
  assert redis_client.get(CONTROL) == b"1"


def test_publishes_state(redis_client, gpio, run_ticks):
  seed(redis_client, current=20, target=21, state=1)
  zone = make_fixed_zone(1)

  run_ticks(zone, 1)

  assert redis_client.get(STATE) == b"1"


def test_boost_forces_valve_open(redis_client, gpio, run_ticks):
  seed(redis_client, current=22, target=21, state=0)
  redis_client.set(f"{SENSOR}/boost", "true")
  zone = make_fixed_zone(0)

  run_ticks(zone, 1)

  assert redis_client.get(STATE) == b"1"


def test_every_output_follows_the_state_each_tick(redis_client, gpio, run_ticks):
  seed(redis_client, current=20, target=21, state=1)
  first, second = RecordingOutput(), RecordingOutput()
  zone = make_fixed_zone(1)
  zone.outputs = [first, second]

  run_ticks(zone, 3)

  assert first.values == [1, 1, 1]
  assert second.values == [1, 1, 1]


def test_gpio_output_is_driven_by_the_zone(redis_client, gpio, run_ticks):
  seed(redis_client, current=20, target=21, state=1)
  zone = make_zone([VALVE], active_low=True)
  zone.pid = FixedPID(1)

  run_ticks(zone, 1)

  assert gpio == [("P8_10", 1), ("P8_10", 0)]


def test_state_changes_are_logged_once(redis_client, gpio, run_ticks, caplog):
  seed(redis_client, current=20, target=21, state=1)
  zone = make_fixed_zone(1)

  with caplog.at_level(logging.INFO, logger="boiler_relay.zone"):
    run_ticks(zone, 4)

  assert caplog.text.count("zone Bedrooms None -> HeatingCoolingState.HEAT") == 1


def test_a_window_summary_is_logged_at_debug_when_the_cycle_wraps(redis_client, gpio, run_ticks, caplog):
  seed(redis_client, current=20, target=21, state=1)
  zone = make_fixed_zone(0.5, control_interval=0.5)

  with caplog.at_level(logging.DEBUG, logger="boiler_relay.zone"):
    run_ticks(zone, 6)

  assert "zone Bedrooms window control_mean=0.500 on_fraction=0.500 ticks=6" in caplog.text
  assert not [record for record in caplog.records if record.levelno >= logging.INFO and "window control_mean" in record.getMessage()]


def test_a_failed_tick_does_not_stop_the_loop(redis_client, gpio, run_ticks, monkeypatch):
  seed(redis_client, current=20, target=21, state=1)
  zone = make_fixed_zone(1)
  output = RecordingOutput()
  zone.outputs = [output]
  calls = {"count": 0}
  real_get = zone.redis.get

  def flaky_get(key):
    calls["count"] += 1
    if calls["count"] <= 2:
      raise ConnectionError("redis is down")
    return real_get(key)

  monkeypatch.setattr(zone.redis, "get", flaky_get)

  run_ticks(zone, 4)

  assert output.values != []
  assert output.deactivations == []


def test_three_failed_ticks_in_a_row_drive_outputs_inactive(redis_client, gpio, run_ticks, monkeypatch, caplog):
  seed(redis_client, current=20, target=21, state=1)
  zone = make_fixed_zone(1)
  output = RecordingOutput()
  zone.outputs = [output]

  def broken_get(key):
    raise ConnectionError("redis is down")

  monkeypatch.setattr(zone.redis, "get", broken_get)

  with caplog.at_level(logging.ERROR, logger="boiler_relay.zone"):
    run_ticks(zone, 3)

  assert output.values == []
  assert output.deactivations == [False]
  assert "redis is down" in caplog.text


def test_the_zone_resumes_when_ticks_succeed_again(redis_client, gpio, run_ticks, monkeypatch, caplog):
  seed(redis_client, current=20, target=21, state=1)
  zone = make_fixed_zone(1)
  output = RecordingOutput()
  zone.outputs = [output]
  real_get = zone.redis.get
  broken = {"on": True}

  def get(key):
    if broken["on"]:
      raise ConnectionError("redis is down")
    return real_get(key)

  monkeypatch.setattr(zone.redis, "get", get)
  run_ticks(zone, 3)
  broken["on"] = False

  with caplog.at_level(logging.INFO, logger="boiler_relay.zone"):
    run_ticks(zone, 2)

  assert output.values == [1, 1]
  assert "recovered after 3 failed ticks" in caplog.text


def test_an_output_that_raises_counts_as_a_failure(redis_client, gpio, run_ticks):
  seed(redis_client, current=20, target=21, state=1)
  zone = make_fixed_zone(1)
  output = RecordingOutput()

  def activate(value):
    raise OSError("pin failed")

  output.activate = activate
  zone.outputs = [output]

  run_ticks(zone, 3)

  assert output.deactivations == [False]


def test_an_output_that_cannot_be_deactivated_does_not_raise(redis_client, gpio, caplog):
  zone = make_zone()
  output = RecordingOutput()

  def deactivate(wait=False):
    raise OSError("pin failed")

  output.deactivate = deactivate
  zone.outputs = [output, RecordingOutput()]

  with caplog.at_level(logging.ERROR, logger="boiler_relay.zone"):
    zone.deactivate_outputs()

  assert "could not drive an output inactive" in caplog.text
  assert zone.outputs[1].deactivations == [False]


def test_shutdown_drives_outputs_inactive_and_stops_them(redis_client, gpio):
  zone = make_zone()
  output = RecordingOutput()
  zone.outputs = [output]

  zone.shutdown()

  assert zone.stopping.is_set()
  assert output.deactivations == [True]
  assert output.stopped is True


def test_the_loop_exits_when_stopping_is_set(redis_client, gpio, monkeypatch):
  seed(redis_client, current=20, target=21, state=1)
  zone = make_fixed_zone(1)
  monkeypatch.setattr(zone_module, "sleep", lambda _: zone.stopping.set())

  zone.run()

  assert zone.stopping.is_set()


def make_shadow_zone(value, outputs=(VALVE,), **changes):
  config = ZoneConfig(sensor_path=SENSOR, name="Bedrooms", outputs=list(outputs), pid_interval="10", system="hydronic", **changes)
  zone = Zone(config, REDIS, MQTT, mode="shadow")
  zone.pid = FixedPID(value)
  return zone


def test_a_shadow_zone_builds_no_outputs_and_touches_no_gpio(redis_client, gpio):
  zone = make_shadow_zone(1.0, [VALVE, {"type": "gpio", "pin": "P8_14"}])

  assert zone.outputs == []
  assert gpio == []


def test_a_shadow_zone_builds_no_mqtt_relay(redis_client, gpio):
  assert make_shadow_zone(1.0, [RELAY]).outputs == []


def test_a_shadow_zone_writes_only_under_the_shadow_prefix(redis_client, gpio, run_ticks):
  seed(redis_client, current=18, target=21, state=1)
  before = set(redis_client.keys())
  zone = make_shadow_zone(1.0)

  run_ticks(zone, 3)

  written = set(redis_client.keys()) - before
  assert written == {b"heating/shadow/zones/Bedrooms"}
  assert gpio == []
  data = json.loads(redis_client.get("heating/shadow/zones/Bedrooms"))
  assert data["state"] == 1
  assert data["system"] == "hydronic"
  assert data["control_value"] == 1.0


def test_a_shadow_zone_publishes_nothing_on_the_homebridge_channel(redis_client, gpio, run_ticks):
  seed(redis_client, current=18, target=21, state=1)
  channel = redis_client.pubsub()
  channel.subscribe(STATE)
  channel.get_message()

  run_ticks(make_shadow_zone(1.0), 2)

  assert channel.get_message() is None


def test_a_shadow_zone_publishes_a_null_state_before_the_target_state_exists(redis_client, gpio, run_ticks):
  seed(redis_client, current=18, target=21)

  run_ticks(make_shadow_zone(1.0), 1)

  data = json.loads(redis_client.get("heating/shadow/zones/Bedrooms"))
  assert data["state"] is None


def test_a_zone_publishes_the_pid_profile_it_runs(redis_client, gpio, run_ticks):
  seed(redis_client, current=18, target=21, state=1)
  zone = make_shadow_zone(1.0, pid={"kp": 1, "ki": 0.001, "kd": 0, "integral_cap": 0.3})

  run_ticks(zone, 1)

  data = json.loads(redis_client.get("heating/shadow/zones/Bedrooms"))
  assert data["pid"] == {"kp": 1, "ki": 0.001, "kd": 0, "integral_cap": 0.3}


def test_a_zone_publishes_its_pid_profile_before_the_target_state_exists(redis_client, gpio, run_ticks):
  seed(redis_client, current=18, target=21)

  run_ticks(make_shadow_zone(1.0), 1)

  data = json.loads(redis_client.get("heating/shadow/zones/Bedrooms"))
  assert data["pid"] == {"kp": 1, "ki": 0.01, "kd": 0.5, "integral_cap": 1.0}


def test_an_active_zone_also_publishes_under_the_active_prefix(redis_client, gpio, run_ticks):
  seed(redis_client, current=18, target=21, state=1)
  zone = make_fixed_zone(1.0, [VALVE])

  run_ticks(zone, 2)

  data = json.loads(redis_client.get("heating/active/zones/Bedrooms"))
  assert data["state"] == 1
  assert redis_client.get(STATE) is not None


def test_a_zone_knows_whether_it_has_an_end_switch(redis_client, gpio):
  assert make_shadow_zone(0.0, [{**VALVE, "end_switch": "P8_9"}]).has_end_switch
  assert not make_shadow_zone(0.0, [VALVE]).has_end_switch


def test_an_electric_zone_publishes_its_system(redis_client, gpio, run_ticks):
  seed(redis_client, current=18, target=21, state=1)
  config = ZoneConfig(sensor_path=SENSOR, name="Bedrooms", outputs=[RELAY], pid_interval="10", system="electric")
  zone = Zone(config, REDIS, MQTT, mode="shadow")
  zone.pid = FixedPID(1.0)

  run_ticks(zone, 1)

  data = json.loads(redis_client.get("heating/shadow/zones/Bedrooms"))
  assert data["system"] == "electric"
  assert zone.has_end_switch is False


class ConfirmingOutput(RecordingOutput):
  def status(self):
    return {"confirmed": 1, "confirmed_time": "2026-11-08T10:00:00Z", "confirmed_silent": True}


def test_a_zone_publishes_what_its_output_confirmed(redis_client, gpio, run_ticks):
  seed(redis_client, current=18, target=21, state=1)
  zone = make_fixed_zone(1.0)
  zone.outputs = [ConfirmingOutput()]

  run_ticks(zone, 1)

  data = json.loads(redis_client.get("heating/active/zones/Bedrooms"))
  assert data["confirmed"] == 1
  assert data["confirmed_time"] == "2026-11-08T10:00:00Z"
  assert data["confirmed_silent"] is True


def test_a_zone_publishes_the_confirmation_before_the_target_state_exists(redis_client, gpio, run_ticks):
  seed(redis_client, current=18, target=21)
  zone = make_fixed_zone(1.0)
  zone.outputs = [ConfirmingOutput()]

  run_ticks(zone, 1)

  data = json.loads(redis_client.get("heating/active/zones/Bedrooms"))
  assert data["state"] is None
  assert data["confirmed"] == 1


def test_a_gpio_zone_publishes_a_null_confirmation(redis_client, gpio, run_ticks):
  seed(redis_client, current=18, target=21, state=1)

  run_ticks(make_fixed_zone(1.0, [VALVE]), 1)

  data = json.loads(redis_client.get("heating/active/zones/Bedrooms"))
  assert data["confirmed"] is None
  assert data["confirmed_time"] is None
  assert data["confirmed_silent"] is None


def test_a_shadow_zone_publishes_a_null_confirmation(redis_client, gpio, run_ticks):
  seed(redis_client, current=18, target=21, state=1)

  run_ticks(make_shadow_zone(1.0), 1)

  data = json.loads(redis_client.get("heating/shadow/zones/Bedrooms"))
  assert data["confirmed"] is None
  assert data["confirmed_time"] is None
  assert data["confirmed_silent"] is None


LIMITS = ValveLimitsConfig()


def make_limited_zone(value, system="hydronic", mode="shadow", limits=LIMITS, outputs=(VALVE,), **changes):
  config = ZoneConfig(sensor_path=SENSOR, name="Bedrooms", outputs=list(outputs), pid_interval="10", system=system,
                      valve_limits=limits, **changes)
  zone = Zone(config, REDIS, MQTT, mode=mode)
  zone.pid = FixedPID(value)
  return zone


def shadow_states(redis_client, run_ticks, zone, ticks):
  states = []
  run_ticks(zone, ticks, on_tick=lambda: states.append(json.loads(redis_client.get("heating/shadow/zones/Bedrooms"))["state"]))
  return states


def test_a_shadow_zone_without_limits_has_no_limiter(redis_client, gpio):
  assert make_limited_zone(1.0, limits=None).limiter is None


def test_a_shadow_zone_with_limits_converts_minutes_to_seconds(redis_client, gpio):
  zone = make_limited_zone(1.0, limits=ValveLimitsConfig(min_on_time=4, min_off_time=10))

  assert zone.limiter.min_on == 240
  assert zone.limiter.min_off == 600


def test_the_active_zone_builds_a_limiter_from_the_limits(redis_client, gpio):
  assert make_limited_zone(1.0, mode="active").limiter is not None


def test_a_limiter_starts_with_both_minimums_satisfied(redis_client, gpio):
  limiter = make_limited_zone(1.0).limiter

  assert limiter.age >= limiter.min_off
  assert limiter.open is False


def test_an_electric_zone_has_no_limiter(redis_client, gpio):
  assert make_limited_zone(1.0, system="electric", outputs=(RELAY,)).limiter is None


def test_a_small_control_value_never_opens_a_shadow_valve_for_less_than_the_minimum(redis_client, gpio, run_ticks):
  seed(redis_client, current=20.9, target=21, state=1)
  zone = make_limited_zone(0.1)

  states = shadow_states(redis_client, run_ticks, zone, 120 * 10)

  runs = []
  length = 0
  for state in states:
    if state == 1:
      length += 1
    elif length:
      runs.append(length)
      length = 0
  assert runs
  assert all(run * 5 >= 300 for run in runs)
  assert abs(sum(states) - 0.1 * len(states)) <= 0.1 * len(states) * 0.5


def test_the_shadow_zone_off_time_spaces_the_calls(redis_client, gpio, run_ticks):
  seed(redis_client, current=20, target=21, state=1)
  zone = make_limited_zone(0.5)

  states = shadow_states(redis_client, run_ticks, zone, 120 * 6)

  edges = [index for index in range(1, len(states)) if states[index] != states[index - 1]]
  closes = [index for index in edges if states[index] == 0]
  opens = [index for index in edges if states[index] == 1]
  for close, reopen in zip(closes, [index for index in opens if index > closes[0]]):
    assert (reopen - close) * 5 >= 780


def test_boost_bypasses_the_shadow_minimums(redis_client, gpio, run_ticks):
  seed(redis_client, current=20.9, target=21, state=1)
  redis_client.set(f"{SENSOR}/boost", "true")

  states = shadow_states(redis_client, run_ticks, make_limited_zone(0.0), 3)

  assert states == [1, 1, 1]


def test_the_state_follows_the_window_when_no_limits_are_set(redis_client, gpio, run_ticks):
  seed(redis_client, current=20.9, target=21, state=1)

  states = shadow_states(redis_client, run_ticks, make_limited_zone(0.1, limits=None), 120)

  assert states == [1] * 12 + [0] * 108


def test_a_missing_target_state_still_publishes_null_with_limits(redis_client, gpio, run_ticks):
  seed(redis_client, current=20, target=21)

  assert shadow_states(redis_client, run_ticks, make_limited_zone(1.0), 2) == [None, None]


def test_a_target_state_of_off_calls_for_nothing_with_limits(redis_client, gpio, run_ticks):
  seed(redis_client, current=18, target=21, state=0)

  assert shadow_states(redis_client, run_ticks, make_limited_zone(1.0), 10) == [0] * 10


def make_live_zone(value, limits=LIMITS, system="hydronic", **changes):
  zone = make_limited_zone(value, system=system, mode="active", limits=limits, **changes)
  zone.outputs = [RecordingOutput()]
  return zone


def live_values(run_ticks, zone, ticks, on_tick=None):
  seen = []

  def record():
    seen.append(zone.outputs[0].values[-1] if zone.outputs[0].values else None)
    if on_tick:
      on_tick(len(seen))

  run_ticks(zone, ticks, on_tick=record)
  return seen


def test_a_live_zone_opens_at_the_first_tick_after_a_start(redis_client, gpio, run_ticks):
  seed(redis_client, current=20, target=21, state=1)

  assert live_values(run_ticks, make_live_zone(0.5), 3) == [1, 1, 1]


def test_a_restart_in_the_middle_of_a_closed_period_does_not_delay_the_first_call(redis_client, gpio, run_ticks):
  seed(redis_client, current=20, target=21, state=1)
  first = make_live_zone(0.5)
  first.limiter.step(True, True, 5, pending=300)
  first.limiter.cut(5)
  first.shutdown()

  assert live_values(run_ticks, make_live_zone(0.5), 2) == [1, 1]


def test_a_long_outage_by_the_clock_does_not_delay_the_first_call_after_recovery(redis_client, gpio, run_ticks, monkeypatch):
  seed(redis_client, current=20, target=21, state=1)
  clock = [1000.0]
  monkeypatch.setattr(zone_module, "monotonic", lambda: clock[0])
  zone = make_live_zone(1.0)
  zone.limiter.age = 10000
  assert live_values(run_ticks, zone, 3) == [1, 1, 1]

  real_get = zone.redis.get
  monkeypatch.setattr(zone.redis, "get", lambda key: (_ for _ in ()).throw(ConnectionError("redis is down")))
  run_ticks(zone, 3)
  assert zone.limiter.open is False

  clock[0] += 2 * 60 * 60
  monkeypatch.setattr(zone.redis, "get", real_get)
  seed(redis_client, current=20, sample_time="2026-11-14T12:00:00Z")
  zone.outputs[0].values.clear()

  assert live_values(run_ticks, zone, 2) == [1, 1]


def test_a_live_zone_never_opens_for_less_than_the_minimum_on_time(redis_client, gpio, run_ticks):
  seed(redis_client, current=20.9, target=21, state=1)

  values = live_values(run_ticks, make_live_zone(0.1), 120 * 12)

  lengths = []
  length = 0
  for value in values:
    if value == 1:
      length += 1
    elif length:
      lengths.append(length)
      length = 0
  assert lengths
  assert all(length * 5 >= 300 for length in lengths)
  assert abs(sum(values) - 0.1 * len(values)) <= 0.05 * len(values)


def test_a_live_zone_waits_the_off_time_before_it_reopens(redis_client, gpio, run_ticks):
  seed(redis_client, current=20, target=21, state=1)

  values = live_values(run_ticks, make_live_zone(0.5), 120 * 6)

  closes = [index for index in range(1, len(values)) if values[index] == 0 and values[index - 1] == 1]
  opens = [index for index in range(1, len(values)) if values[index] == 1 and values[index - 1] == 0]
  assert closes
  for close in closes:
    later = [index for index in opens if index > close]
    if later:
      assert (later[0] - close) * 5 >= 780


def test_boost_opens_a_live_valve_at_once_and_ignores_the_minimums(redis_client, gpio, run_ticks):
  seed(redis_client, current=20.9, target=21, state=1)
  redis_client.set(f"{SENSOR}/boost", "true")
  zone = make_live_zone(0.0)

  def end_boost(tick):
    if tick == 3:
      redis_client.set(f"{SENSOR}/boost", "false")

  values = live_values(run_ticks, zone, 6, on_tick=end_boost)

  assert values == [1, 1, 1, 0, 0, 0]


def test_turning_a_live_zone_off_closes_it_at_once(redis_client, gpio, run_ticks):
  seed(redis_client, current=20, target=21, state=1)
  zone = make_live_zone(1.0)
  zone.limiter.age = 10000

  def turn_off(tick):
    if tick == 4:
      redis_client.set(f"{SENSOR}/target_heatingcooling_state", 0)

  values = live_values(run_ticks, zone, 8, on_tick=turn_off)

  assert values == [1, 1, 1, 1, 0, 0, 0, 0]
  assert zone.limiter.age < 300


def test_the_off_time_runs_after_a_live_zone_is_turned_off(redis_client, gpio, run_ticks):
  seed(redis_client, current=20, target=21, state=1)
  zone = make_live_zone(1.0)
  zone.limiter.age = 10000

  def toggle(tick):
    if tick == 4:
      redis_client.set(f"{SENSOR}/target_heatingcooling_state", 0)
    if tick == 6:
      redis_client.set(f"{SENSOR}/target_heatingcooling_state", 1)

  values = live_values(run_ticks, zone, 20, on_tick=toggle)

  assert values[6:] == [0] * 14


def test_a_missing_target_state_closes_a_live_valve_at_once(redis_client, gpio, run_ticks):
  seed(redis_client, current=20, target=21, state=1)
  zone = make_live_zone(1.0)
  zone.limiter.age = 10000

  def remove(tick):
    if tick == 3:
      redis_client.delete(f"{SENSOR}/target_heatingcooling_state")

  values = live_values(run_ticks, zone, 6, on_tick=remove)

  assert values == [1, 1, 1, 0, 0, 0]
  assert zone.limiter.open is False


def test_a_stale_sensor_closes_a_live_valve_at_once(redis_client, gpio, run_ticks, monkeypatch):
  seed(redis_client, current=20, target=21, state=1)
  clock = [1000.0]
  monkeypatch.setattr(zone_module, "monotonic", lambda: clock[0])
  zone = make_live_zone(1.0)
  zone.limiter.age = 10000

  def age_the_sensor(tick):
    if tick == 3:
      clock[0] += 3 * 60 * 60

  values = live_values(run_ticks, zone, 6, on_tick=age_the_sensor)

  assert values == [1, 1, 1, 0, 0, 0]
  assert zone.limiter.age < 300


def test_a_missing_reading_keeps_a_live_valve_closed(redis_client, gpio, run_ticks):
  seed(redis_client, target=21, state=1)
  zone = make_live_zone(1.0)
  zone.limiter.age = 10000

  assert live_values(run_ticks, zone, 5) == [0] * 5


def test_deactivating_the_outputs_closes_the_limiter_with_the_off_timer_running(redis_client, gpio):
  zone = make_live_zone(1.0)
  zone.limiter.open = True
  zone.limiter.age = 400

  zone.deactivate_outputs()

  assert zone.limiter.open is False
  assert zone.limiter.age == 0.0


def test_deactivating_a_closed_valve_keeps_its_off_timer(redis_client, gpio):
  zone = make_live_zone(1.0)
  zone.limiter.age = 400

  zone.deactivate_outputs()

  assert zone.limiter.age == 400


def test_three_failed_ticks_close_the_limiter(redis_client, gpio, run_ticks, monkeypatch):
  seed(redis_client, current=20, target=21, state=1)
  zone = make_live_zone(1.0)
  zone.limiter.age = 10000
  live_values(run_ticks, zone, 3)
  assert zone.limiter.open is True

  monkeypatch.setattr(zone.redis, "get", lambda key: (_ for _ in ()).throw(ConnectionError("redis is down")))
  run_ticks(zone, 3)

  assert zone.limiter.open is False
  assert zone.limiter.age == 0.0


def test_an_electric_live_zone_ignores_the_limits(redis_client, gpio, run_ticks):
  seed(redis_client, current=20.9, target=21, state=1)
  zone = make_limited_zone(0.1, system="electric", mode="active", outputs=(RELAY,))
  zone.outputs = [RecordingOutput()]

  values = live_values(run_ticks, zone, 120)

  assert zone.limiter is None
  assert values == [1] * 12 + [0] * 108


def reference_state(control, cycle, target_state, boost, duration=120):
  if boost:
    return 1
  return 1 if target_state == 1 and int(control * duration) > cycle else 0


def week_like_script():
  controls = [0.0, 0.03, 0.1, 0.3, 0.5, 0.8, 1.0, 0.45, 0.07, 0.0]
  script = []
  for tick in range(120 * 60):
    control = controls[(tick // 97) % len(controls)]
    target_state = 0 if 1500 <= tick % 2500 < 1700 else 1
    boost = 3000 <= tick < 3100 or 5000 <= tick < 5024
    script.append((control, target_state, boost))
  return script


def drive(redis_client, run_ticks, zone, script):
  index = 0
  states = []

  def step():
    nonlocal index
    states.append(zone.outputs[0].values[-1])
    index += 1
    if index < len(script):
      apply(script[index])

  def apply(entry):
    control, target_state, boost = entry
    zone.pid.value = control
    redis_client.set(f"{SENSOR}/target_heatingcooling_state", target_state)
    redis_client.set(f"{SENSOR}/boost", "true" if boost else "false")

  apply(script[0])
  run_ticks(zone, len(script), on_tick=step)
  return states


def test_a_live_zone_without_limits_decides_as_the_duty_window_alone(redis_client, gpio, run_ticks):
  seed(redis_client, current=20, target=21, state=1)
  script = week_like_script()
  zone = make_live_zone(0.0, limits=None)

  states = drive(redis_client, run_ticks, zone, script)

  cycle = 0
  expected = []
  for control, target_state, boost in script:
    expected.append(reference_state(control, cycle, target_state, boost))
    cycle = 0 if cycle + 1 > 119 else cycle + 1
  assert zone.limiter is None
  assert states == expected
  assert sum(expected) > 0


def test_a_live_zone_and_a_shadow_zone_decide_alike(redis_client, gpio, run_ticks):
  seed(redis_client, current=20, target=21, state=1)
  script = week_like_script()
  live = make_live_zone(0.0)
  shadow = make_limited_zone(0.0)
  shadow.outputs = [RecordingOutput()]

  assert drive(redis_client, run_ticks, live, script) == drive(redis_client, run_ticks, shadow, script)
