import json

import pytest
import requests
from botocore.exceptions import ClientError

from conftest import LOCATION

NOW = 1_760_000_000
SOIL = {"voltage": 1.66, "temp_f": 77.0, "status": "dry"}


def weather(rain=0, **extra):
    return {"dt": NOW, "main": {"temp": 80.5, "humidity": 40, "pressure": 1009}, "wind": {"speed": 3.1},
            "clouds": {"all": 90}, **({"rain": {"1h": rain}} if rain else {}), **extra}


@pytest.fixture
def recorder(load, aws, monkeypatch):
    module = load("recorder")
    module.calls = []

    class Reply:
        def raise_for_status(self):
            pass

        def json(self):
            return weather(rain=2.5)

    def get(url, params, timeout):
        module.calls.append((url, params))
        return Reply()
    monkeypatch.setattr(module.requests, "get", get)
    monkeypatch.setattr(module.time, "time", lambda: NOW + 5)
    aws.Table("Sprinkler_Actuators").put_item(Item={"actuator_id": "sprinkler", "location": LOCATION})
    aws.Table("WeatherDataCache").put_item(Item={"location": LOCATION, "timestamp": NOW - 7200, "data": json.dumps(
        {"query_lat": 1.0, "query_lon": 2.0, "list": [weather(pop=0.1), weather() | {"dt": NOW + 3600}]})})
    return module


def report(start=NOW, **extra):
    return {"actuator_id": "sprinkler", "state": {"status": "ON", "duration": 60}, "last_on_reason": "dry",
            "expected_end_time_unix": start + 60, "soil": SOIL, **extra}


def log(aws):
    return aws.Table("Watering_Log").scan()["Items"]


def test_watering_is_saved_with_soil_forecast_and_real_weather(recorder, aws):
    recorder.lambda_handler(report(), None)
    [row] = log(aws)
    assert (row["start_time_unix"], row["duration_seconds"], row["location"]) == (NOW, 60, LOCATION)
    assert float(row["soil"]["voltage"]) == 1.66
    assert row["forecast"]["rain_mm"] == 0 and float(row["forecast"]["rain_chance"]) == 0.1
    assert float(row["observed"]["rain_mm"]) == 2.5 and row["observed"]["pressure_hpa"] == 1009


def test_state_is_updated_but_not_the_location(recorder, aws):
    recorder.lambda_handler(report(location="Elsewhere"), None)
    item = aws.Table("Sprinkler_Actuators").get_item(Key={"actuator_id": "sprinkler"})["Item"]
    assert item["state"]["status"] == "ON" and item["location"] == LOCATION


def test_switching_off_adds_no_row(recorder, aws):
    recorder.lambda_handler({"actuator_id": "sprinkler", "state": {"status": "OFF", "duration": 0}}, None)
    assert log(aws) == [] and recorder.calls == []


def test_skipped_watering_is_saved_too(recorder, aws):
    recorder.lambda_handler({"actuator_id": "sprinkler", "state": {"status": "OFF", "duration": 0},
                             "skipped_event_time_unix": NOW, "soil": SOIL | {"status": "wet"}}, None)
    [row] = log(aws)
    assert row["skipped"] is True and row["duration_seconds"] == 0 and row["soil"]["status"] == "wet"


def test_late_report_does_not_get_the_wrong_weather(recorder, aws, monkeypatch):
    monkeypatch.setattr(recorder.time, "time", lambda: NOW + 6 * 3600)
    recorder.lambda_handler(report(), None)
    [row] = log(aws)
    assert row["observed"] is None and recorder.calls == []
    assert row["forecast"]["time_unix"] == NOW


def test_weather_failure_keeps_the_watering_and_hides_the_key(recorder, aws, monkeypatch, caplog):
    def fail(url, params, timeout):
        raise requests.HTTPError(f"401 for {url}?appid={params['appid']}")
    monkeypatch.setattr(recorder.requests, "get", fail)
    recorder.lambda_handler(report(), None)
    assert log(aws)[0]["observed"] is None
    assert "test-weather-key" not in caplog.text


def test_same_report_twice_is_one_row(recorder, aws):
    recorder.lambda_handler(report(), None)
    recorder.lambda_handler(report(), None)
    assert len(log(aws)) == 1


def test_unknown_device_is_refused(recorder, aws):
    with pytest.raises(ClientError):
        recorder.lambda_handler(report(actuator_id="other"), None)
    assert log(aws) == []
