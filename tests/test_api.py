import json
from datetime import datetime, timedelta, timezone

import boto3
import pytest

from conftest import LOCATION, FakeIot

SIGNED_IN = {"authorizer": {"claims": {"sub": "user-1"}}}


def body(response):
    return json.loads(response["body"])


@pytest.fixture
def actuator(load, aws, monkeypatch):
    module = load("api/actuator-state")
    monkeypatch.setattr(module, "iot", FakeIot())
    aws.Table("Sprinkler_Actuators").put_item(Item={
        "actuator_id": "sprinkler", "location": LOCATION, "last_triggered_event_time_unix": 5})
    return module


def post(module, context=SIGNED_IN, **command):
    return module.lambda_handler(
        {"httpMethod": "POST", "requestContext": context, "body": json.dumps(command)}, None)


def test_manual_command_works_on_the_pi(actuator, pi):
    assert post(actuator, status="ON", duration=60, reason="test")["statusCode"] == 200
    [(topic, message, _)] = actuator.iot.sent
    pi.receive(topic, message)
    assert pi.pass_time(300) == 60
    assert pi.reports[0]["last_on_reason"] == "test"


def test_manual_command_expires_if_the_pi_is_offline(actuator):
    post(actuator, status="ON", duration=60)
    assert actuator.iot.sent[0][2] == 60


def test_manual_command_leaves_the_record_to_the_pi(actuator, aws):
    post(actuator, status="ON", duration=60)
    assert "state" not in aws.Table("Sprinkler_Actuators").get_item(Key={"actuator_id": "sprinkler"})["Item"]


def test_command_without_sign_in_is_refused(actuator):
    assert post(actuator, context={}, status="ON", duration=60, reason="x")["statusCode"] == 401
    assert actuator.iot.sent == []


@pytest.mark.parametrize("command", [
    {"status": "MAYBE", "duration": 60}, {"status": "ON", "duration": 0},
    {"status": "ON", "duration": 99999}, {"status": "ON"}, {"status": "ON", "duration": "60"},
])
def test_bad_command_is_refused(actuator, command):
    assert post(actuator, reason="x", **command)["statusCode"] == 400
    assert actuator.iot.sent == []


@pytest.mark.parametrize("folder", ["api/actuator-state", "api/schedule-fetcher", "api/telemetry-fetcher"])
def test_browser_headers_are_valid(load, folder):
    """Browsers reject a wildcard origin together with credentials."""
    headers = load(folder).lambda_handler({"httpMethod": "GET"}, None)["headers"]
    assert not (headers["Access-Control-Allow-Origin"] == "*" and "Access-Control-Allow-Credentials" in headers)


def test_schedules_come_back_newest_first(load, aws):
    table = aws.Table("Schedules")
    for day in range(10, 30):
        table.put_item(Item={"schedule_id": f"s{day}", "location": LOCATION,
                             "generation_timestamp": f"2025-04-{day}T00:00:00"})
    response = load("api/schedule-fetcher").lambda_handler({"queryStringParameters": {"limit": "3"}}, None)
    assert [item["schedule_id"] for item in body(response)] == ["s29", "s28", "s27"]


def test_telemetry_returns_the_newest_file(load):
    s3 = boto3.client("s3")
    import moto.s3.models as models
    start = datetime(2025, 4, 20, tzinfo=timezone.utc)
    # The newest file sorts first by name, so name order alone would pick the wrong one.
    for hours, name in enumerate(["processed_data_Zed_1.json", "processed_data_Mid_1.json",
                                  "processed_data_Alpha_1.json"]):
        s3.put_object(Bucket="telemetry", Key=name, Body=json.dumps({"processed_timestamp": name}))
        backend = next(b for b in models.s3_backends["123456789012"].values() if "telemetry" in b.buckets)
        backend.buckets["telemetry"].keys[name].last_modified = (start + timedelta(hours=hours)).replace(tzinfo=None)
    # And a name that sorts first but is the oldest.
    s3.put_object(Bucket="telemetry", Key="processed_data_AAA.json", Body='{"processed_timestamp": "oldest"}')
    backend.buckets["telemetry"].keys["processed_data_AAA.json"].last_modified = datetime(2025, 1, 1)
    latest = load("api/telemetry-fetcher").get_latest_sensor_data()
    assert latest["processed_timestamp"] == "processed_data_Alpha_1.json"


def test_telemetry_reads_what_the_planner_writes(load):
    planner = load("predictive-scheduler")
    readings = [{"sensor_id": "s1", "timestamp": "2025-04-20T10:00:00", "voltage": 1.6, "temp_f": 80.0}]
    events = [{"start_time_unix": 1, "duration_seconds": 60}]
    planner.store_processed_data(readings, None, {"voltage": {"avg": 1.6}}, events, LOCATION)
    data = body(load("api/telemetry-fetcher").lambda_handler({}, None))
    assert data["items"] == readings
    assert data["schedule"] == events
    assert data["timestamp"]


def test_errors_do_not_echo_the_request(load, monkeypatch):
    module = load("api/telemetry-fetcher")
    monkeypatch.setattr(module, "get_latest_sensor_data", lambda: 1 / 0)
    response = module.lambda_handler({"headers": {"Authorization": "private-token"}}, None)
    assert response["statusCode"] == 500 and "private-token" not in response["body"]
