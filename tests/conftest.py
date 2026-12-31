import importlib.util
import json
import os
import types
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

ROOT = Path(__file__).resolve().parents[1]
LOCATION = "Exampleville"


@pytest.fixture
def aws(monkeypatch):
    """A fake AWS account with this project's tables and bucket."""
    for name, value in {
        "AWS_DEFAULT_REGION": "us-west-2",
        "AWS_ACCESS_KEY_ID": "testing",
        "AWS_SECRET_ACCESS_KEY": "testing",
        "WEATHER_API_KEY": "test-weather-key",
        "LOCATION": LOCATION,
        "COUNTRY_CODE": "us",
        "PROCESSED_DATA_BUCKET": "telemetry",
        "TELEMETRY_BUCKET": "telemetry",
        "W_CACHE_DURATION": "43200",
        "ACTUATOR_ID": "sprinkler",
    }.items():
        monkeypatch.setenv(name, value)
    with mock_aws():
        db = boto3.resource("dynamodb")

        def table(name, *keys, **extra):
            names = {key for key, _ in keys} | set(extra.pop("others", ()))
            kinds = {"timestamp": "N", "start_time_unix": "N"}
            return db.create_table(
                TableName=name, BillingMode="PAY_PER_REQUEST",
                KeySchema=[{"AttributeName": k, "KeyType": t} for k, t in keys],
                AttributeDefinitions=[{"AttributeName": n, "AttributeType": kinds.get(n, "S")} for n in names],
                **extra)

        table("WeatherDataCache", ("location", "HASH"), ("timestamp", "RANGE"))
        table("Sensor_Readings", ("reading_id", "HASH"))
        table("Sprinkler_Actuators", ("actuator_id", "HASH"))
        table("Watering_Log", ("actuator_id", "HASH"), ("start_time_unix", "RANGE"))
        table("Schedules", ("schedule_id", "HASH"), others=("location", "generation_timestamp"),
              GlobalSecondaryIndexes=[{
                  "IndexName": "location-timestamp-index",
                  "KeySchema": [{"AttributeName": "location", "KeyType": "HASH"},
                                {"AttributeName": "generation_timestamp", "KeyType": "RANGE"}],
                  "Projection": {"ProjectionType": "ALL"}}])
        boto3.client("s3").create_bucket(
            Bucket="telemetry", CreateBucketConfiguration={"LocationConstraint": "us-west-2"})
        yield db


def import_file(path):
    spec = importlib.util.spec_from_file_location(path.parent.name.replace(".", "_"), path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def load(aws):
    """Import a Lambda from its file, inside the fake AWS account."""
    return lambda folder: import_file(ROOT / "lambdas" / folder / "main.py")


class FakeIot:
    """Stands in for AWS IoT Core, and keeps what was published."""
    def __init__(self):
        self.sent = []

    def publish(self, topic, qos, payload, messageExpiry=None):
        self.sent.append((topic, json.loads(payload), messageExpiry))


class Pi:
    """The real component from greengrass/, with a fake valve and a clock that the test moves."""
    def __init__(self, folder, now):
        self.now, self.watering, self.reports, self.online = now, False, [], True
        self.module = import_file(ROOT / "greengrass" / "com.actuator" / "actuator.py")
        self.module.PLAN_FILE = str(folder / "plan.json")
        self.soil_file = folder / "sensor_data.csv"
        self.module.SOIL_FILE = str(self.soil_file)
        self.module.time = types.SimpleNamespace(time=lambda: self.now, monotonic=lambda: self.now)
        self.start()

    def start(self):
        """Start the component, as after a power cut. Only the plan file survives."""
        self.watering = False
        self.sprinkler = self.module.Sprinkler(self, self.report)

    def on(self):
        self.watering = True

    def off(self):
        self.watering = False

    def report(self, state):
        if not self.online:
            raise ConnectionError("no internet")
        self.reports.append(state)

    def measure(self, voltage, status):
        """Leave a reading where com.unified_sensor leaves it."""
        self.soil_file.write_text(f"timestamp,temp_c,temp_f,moisture_v,status\nnow,25.0,77.0,{voltage},{status}\n")
        os.utime(self.soil_file, (self.now, self.now))

    def receive(self, topic, message):
        self.sprinkler.receive(topic, json.dumps(message).encode())

    def pass_time(self, seconds):
        """Let the component sleep and wake as it asks to, and return the seconds it watered."""
        end, watered = self.now + seconds, 0
        while True:
            pause = self.sprinkler.tick()
            step = min(pause, end - self.now)
            watered += step if self.watering else 0
            self.now += step
            if self.now >= end and pause:
                return watered


@pytest.fixture
def pi(tmp_path):
    return Pi(tmp_path, 1_760_000_000)
