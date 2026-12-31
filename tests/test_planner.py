import json
import logging

import boto3
import pytest
import requests

from conftest import LOCATION

START = 1_760_000_000
# The columns that greengrass/com.unified_sensor writes.
CSV = ("timestamp,temp_c,temp_f,moisture_v,status\n"
       "2025-04-20T11:00:00.000000Z,27.8,82.0,1.64,dry\n")
FORECAST = {"city": {"timezone": 0},
            "list": [{"dt": START + hour * 3600, "main": {"temp": 80}} for hour in range(96)]}
EVENT = {"Records": [{"s3": {"bucket": {"name": "telemetry"}, "object": {"key": "raw.csv"}}}]}


class Reply:
    def __init__(self, data, status=200, url=""):
        self.data, self.status, self.url = data, status, url

    def json(self):
        return json.loads(json.dumps(self.data))

    def raise_for_status(self):
        if self.status >= 400:
            raise requests.HTTPError(f"{self.status} Client Error for url: {self.url}")


@pytest.fixture
def planner(load, monkeypatch):
    module = load("predictive-scheduler")
    boto3.client("s3").put_object(Bucket="telemetry", Key="raw.csv", Body=CSV)
    module.calls, module.status = [], 200

    def get(url, params, **options):
        module.calls.append((url, options))
        if "/geo/" in url:
            return Reply([{"lat": 1.0, "lon": 2.0, "name": LOCATION}])
        return Reply(FORECAST, module.status, f"{url}?appid={params['appid']}")
    monkeypatch.setattr(module.requests, "get", get)
    monkeypatch.setattr(module.time, "time", lambda: START - 60)
    return module


def test_sensor_file_becomes_a_stored_schedule(planner, aws):
    result = planner.lambda_handler(EVENT, None)
    assert result["statusCode"] == 200
    [schedule] = aws.Table("Schedules").scan()["Items"]
    assert schedule["location"] == LOCATION
    assert all(30 <= event["duration_seconds"] <= 900 for event in schedule["schedule_events"])


def test_second_run_uses_the_cached_forecast(planner):
    planner.lambda_handler(EVENT, None)
    assert planner.lambda_handler(EVENT, None)["statusCode"] == 200
    assert sum("forecast" in url for url, _ in planner.calls) == 1


def test_weather_failure_is_raised_so_lambda_retries(planner):
    planner.status = 500
    with pytest.raises(Exception):
        planner.lambda_handler(EVENT, None)


def test_unknown_location_is_raised(planner, monkeypatch):
    monkeypatch.setattr(planner.requests, "get", lambda *_, **__: Reply([]))
    with pytest.raises(ValueError, match="location"):
        planner.lambda_handler(EVENT, None)


def test_failed_schedule_write_is_not_reported_as_success(planner, aws):
    aws.Table("Schedules").delete()
    with pytest.raises(Exception):
        planner.lambda_handler(EVENT, None)


def test_api_key_never_reaches_the_logs(planner, caplog):
    planner.status = 401
    with caplog.at_level(logging.INFO):
        try:
            planner.lambda_handler(EVENT, None)
        except Exception as error:
            assert "test-weather-key" not in str(error)
    assert "test-weather-key" not in caplog.text


def test_weather_calls_are_encrypted_and_time_limited(planner):
    planner.lambda_handler(EVENT, None)
    assert all(url.startswith("https://") and options.get("timeout") for url, options in planner.calls)


def test_dry_soil_is_watered_and_wet_soil_is_not(planner):
    first_hours = dict(FORECAST, list=FORECAST["list"][:3])
    assert planner.predict_future_watering(1.70, first_hours)[0]["start_time_unix"] == START
    assert planner.predict_future_watering(1.30, first_hours) == []


def test_rain_delays_watering(planner):
    rainy = dict(FORECAST, list=[dict(FORECAST["list"][0], rain={"1h": 4}), *FORECAST["list"][1:]])
    dry = planner.predict_future_watering(1.64, FORECAST)
    wet = planner.predict_future_watering(1.64, rainy)
    assert wet == [] or wet[0]["start_time_unix"] > dry[0]["start_time_unix"]


def test_reused_forecast_never_plans_watering_in_the_past(planner, monkeypatch):
    """With dry soil and an 8-hour-old forecast, the first watering was planned 8 hours ago and never ran."""
    now = START + 8 * 3600 + 60
    monkeypatch.setattr(planner.time, "time", lambda: now)
    first = planner.predict_future_watering(1.70, FORECAST)[0]["start_time_unix"]
    assert now < first <= now + 3600


def test_plan_without_watering_replaces_the_last_plan(planner, aws):
    planner.store_predicted_schedule(LOCATION, [{"start_time_unix": 1, "duration_seconds": 60}])
    planner.store_predicted_schedule(LOCATION, [])
    assert [] in [item["schedule_events"] for item in aws.Table("Schedules").scan()["Items"]]
