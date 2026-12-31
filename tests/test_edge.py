"""The Pi's component on its own, and then together with the cloud functions."""
import json
import sys
from unittest.mock import MagicMock

import boto3
import pytest

from conftest import LOCATION, ROOT, FakeIot, Pi, import_file
from test_planner import EVENT, FORECAST, START, Reply, planner  # noqa: F401 (planner is a fixture)

HOUR = 3600
SCHEDULE, CONTROL = "sprinkler/schedule", "sprinkler/control"


def plan(pi, *hours, duration=60, made="2025-04-20T10:00:00"):
    pi.receive(SCHEDULE, {"actuator_id": "sprinkler", "generation_timestamp": made, "schedule_events": [
        {"start_time_unix": int(pi.now + hour * HOUR), "duration_seconds": duration, "reason": "dry"} for hour in hours]})


def manual(pi, status, **state):
    pi.receive(CONTROL, {"actuator_id": "sprinkler", "state": {"status": status, **state}})


def test_pi_follows_the_plan_for_four_days_without_internet(pi):
    plan(pi, 1, 40, 95)
    pi.online = False
    assert pi.pass_time(96 * HOUR) == 3 * 60
    assert not pi.watering


def test_plan_survives_a_restart(pi):
    plan(pi, 2)
    pi.pass_time(HOUR)
    pi.start()
    assert pi.pass_time(2 * HOUR) == 60


def test_restart_during_watering_does_not_water_twice(pi):
    plan(pi, 1)
    pi.pass_time(HOUR + 30)
    assert pi.watering
    pi.start()
    assert pi.pass_time(HOUR) == 0


def test_watering_missed_during_a_long_power_cut_is_skipped(pi):
    plan(pi, 1, 5)
    pi.now += 4 * HOUR
    pi.start()
    assert pi.pass_time(2 * HOUR) == 60


def disconnected_at_watering_time(pi):
    plan(pi, 1)
    pi.pass_time(HOUR - 60)  # The last message was an hour ago


def connected_at_watering_time(pi):
    plan(pi, 1)
    pi.pass_time(HOUR - 60)
    plan(pi, 1)  # The dispatcher repeats the plan, and the Pi hears it


def test_wet_soil_stops_watering_when_disconnected(pi):
    disconnected_at_watering_time(pi)
    pi.measure(1.29, "wet")
    assert pi.pass_time(HOUR) == 0
    assert pi.reports[-1]["skipped_event_time_unix"] and pi.reports[-1]["soil"]["voltage"] == 1.29


def test_dry_soil_is_watered_when_disconnected(pi):
    disconnected_at_watering_time(pi)
    pi.measure(1.66, "dry")
    assert pi.pass_time(HOUR) == 60


def test_plan_is_followed_as_sent_when_connected(pi):
    connected_at_watering_time(pi)
    pi.measure(1.29, "wet")
    assert pi.pass_time(HOUR) == 60


def test_old_soil_reading_is_not_trusted(pi):
    pi.measure(1.29, "wet")
    disconnected_at_watering_time(pi)
    assert pi.pass_time(HOUR) == 60


@pytest.mark.parametrize("content", ["", "timestamp,temp_c\n", "timestamp,temp_f,moisture_v,status\nnow,x,y,wet\n"])
def test_unreadable_soil_file_follows_the_plan(pi, content):
    disconnected_at_watering_time(pi)
    pi.measure(1.29, "wet")
    pi.soil_file.write_text(content)
    pi.module.os.utime(pi.soil_file, (pi.now, pi.now))
    assert pi.pass_time(HOUR) == 60


def test_pi_reads_the_file_that_the_sensor_component_writes(pi, monkeypatch, tmp_path):
    """Runs the sensor's real save step, so the two components can't drift apart."""
    for name in ("w1thermsensor", "spidev"):
        monkeypatch.setitem(sys.modules, name, MagicMock())
    sensor = import_file(ROOT / "greengrass" / "com.unified_sensor" / "unified_sensor.py")
    station = sensor.UnifiedSensor.__new__(sensor.UnifiedSensor)
    station.data_file, station.data_format = str(tmp_path / "sensor_data"), "csv"
    assert station._store_data({"timestamp": "now", "temperature": {"c": 25.0, "f": 77.0},
                                "moisture": {"voltage": 1.3, "status": "wet"}})
    pi.module.os.utime(pi.soil_file, (pi.now, pi.now))
    assert pi.module.read_soil() == {"voltage": 1.3, "temp_f": 77.0, "status": "wet"}


def test_new_plan_replaces_the_old_one(pi):
    plan(pi, 1, 2, 3)
    plan(pi, made="2025-04-20T11:00:00")
    assert pi.pass_time(5 * HOUR) == 0


def test_older_or_repeated_plan_is_ignored(pi):
    plan(pi, 1, made="2025-04-20T11:00:00")
    plan(pi, 1, 2, 3, made="2025-04-20T10:00:00")
    assert pi.pass_time(5 * HOUR) == 60


def test_pi_stores_no_more_than_96_hours(pi):
    plan(pi, 95, 97)
    assert len(json.load(open(pi.module.PLAN_FILE))["schedule_events"]) == 1


def test_watering_never_lasts_longer_than_the_limit(pi):
    plan(pi, 1, duration=99999)
    assert pi.pass_time(3 * HOUR) == 900


@pytest.mark.parametrize("status", ["on", "ON"])
def test_on_works_in_either_case(pi, status):
    """The first actuator only understood "on", but the cloud has always sent "ON"."""
    manual(pi, status, duration=60)
    assert pi.pass_time(HOUR) == 60


def test_correcting_the_clock_does_not_extend_watering(pi):
    manual(pi, "ON", duration=60)
    monotonic = pi.now
    pi.module.time.monotonic = lambda: monotonic + 61
    pi.now -= 10 * HOUR
    pi.sprinkler.tick()
    assert not pi.watering


def test_manual_off_stops_planned_watering(pi):
    plan(pi, 1)
    pi.pass_time(HOUR + 10)
    assert pi.watering
    manual(pi, "OFF", duration=0)
    assert not pi.watering
    assert pi.pass_time(HOUR) == 0


@pytest.mark.parametrize("payload", [b"", b"[]", b"{}", b'{"actuator_id": "sprinkler"}', b"\xff",
                                     b'{"actuator_id": "sprinkler", "state": {"status": "ON"}}'])
def test_unreadable_message_changes_nothing(pi, payload):
    plan(pi, 1)
    pi.sprinkler.receive(SCHEDULE, payload)
    pi.sprinkler.receive(CONTROL, payload)
    assert pi.pass_time(2 * HOUR) == 60


def test_message_for_another_node_is_ignored(pi):
    pi.receive(CONTROL, {"actuator_id": "greenhouse", "state": {"status": "ON", "duration": 60}})
    assert not pi.watering


def test_full_disk_does_not_stop_the_watering(pi):
    pi.module.PLAN_FILE = "/nowhere/plan.json"
    plan(pi, 1)
    assert pi.pass_time(2 * HOUR) == 60


def test_broken_plan_file_does_not_stop_the_component(pi):
    open(pi.module.PLAN_FILE, "w").write("{half a pl")
    pi.start()
    plan(pi, 1)
    assert pi.pass_time(2 * HOUR) == 60


def test_from_sensor_file_to_watering_and_back(planner, load, aws, pi, monkeypatch):  # noqa: F811
    """The whole path, using each part's real messages: planner, dispatcher, Pi and recorder."""
    dispatcher, recorder = load("dispatcher"), load("recorder")
    monkeypatch.setattr(dispatcher, "iot", FakeIot())
    actuators = aws.Table("Sprinkler_Actuators")
    actuators.put_item(Item={"actuator_id": "sprinkler", "location": LOCATION})

    planner.lambda_handler(EVENT, None)
    dispatcher.lambda_handler({}, None)
    [(topic, message, _)] = dispatcher.iot.sent
    assert message["schedule_events"]
    pi.receive(topic, message)
    watered = pi.pass_time(96 * HOUR)
    assert watered == sum(event["duration_seconds"] for event in message["schedule_events"])

    for report in pi.reports:
        recorder.lambda_handler(json.loads(json.dumps(report)), None)
    record = actuators.get_item(Key={"actuator_id": "sprinkler"})["Item"]
    assert record["state"]["status"] == "OFF"
    assert record["last_triggered_event_time_unix"] == message["schedule_events"][-1]["start_time_unix"]
    log = aws.Table("Watering_Log").scan()["Items"]
    assert [row["duration_seconds"] for row in log] == [e["duration_seconds"] for e in message["schedule_events"]]
    assert all(row["forecast"]["temp_f"] == 80 for row in log)


def test_two_locations_each_follow_their_own_plan(load, aws, monkeypatch, tmp_path):
    """One planner, dispatcher and Pi per location, sharing the tables and topics."""
    iot, pis, planned = FakeIot(), {}, {}
    s3 = boto3.client("s3")
    for node, place, voltage in (("north", "Northville", 1.70), ("south", "Southville", 1.60)):
        monkeypatch.setenv("LOCATION", place)
        monkeypatch.setenv("ACTUATOR_ID", node)
        s3.create_bucket(Bucket=node, CreateBucketConfiguration={"LocationConstraint": "us-west-2"})
        s3.put_object(Bucket=node, Key="raw.csv", Body=f"timestamp,temp_c,temp_f,moisture_v,status\nnow,25,77,{voltage},x\n")
        aws.Table("Sprinkler_Actuators").put_item(Item={"actuator_id": node, "location": place})
        planner, dispatcher = load("predictive-scheduler"), load("dispatcher")
        monkeypatch.setattr(planner.requests, "get", lambda url, params, name=place, **_: Reply(
            [{"lat": 1.0, "lon": 2.0, "name": name}] if "/geo/" in url else FORECAST))
        monkeypatch.setattr(planner.time, "time", lambda: START - 60)
        monkeypatch.setattr(dispatcher, "iot", iot)
        planner.lambda_handler({"Records": [{"s3": {"bucket": {"name": node}, "object": {"key": "raw.csv"}}}]}, None)
        dispatcher.lambda_handler({}, None)
        (tmp_path / node).mkdir()
        pis[node] = Pi(tmp_path / node, START - 60)

    for topic, message, _ in iot.sent:
        planned[message["actuator_id"]] = [e["start_time_unix"] for e in message["schedule_events"]]
        for pi in pis.values():  # Every Pi hears every message
            pi.receive(topic, message)
    assert planned["north"] != planned["south"]
    for node, pi in pis.items():
        pi.pass_time(97 * HOUR)
        starts = [r["last_triggered_event_time_unix"] for r in pi.reports if r["state"]["status"] == "ON"]
        assert starts == planned[node]
