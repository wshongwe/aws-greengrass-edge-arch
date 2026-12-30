import pytest

from conftest import LOCATION, FakeIot


@pytest.fixture
def dispatcher(load, aws, monkeypatch):
    module = load("dispatcher")
    monkeypatch.setattr(module, "iot", FakeIot())
    aws.Table("Sprinkler_Actuators").put_item(Item={"actuator_id": "sprinkler", "location": LOCATION})
    return module


def schedule(aws, *starts, made="2025-04-20T10:00:00"):
    aws.Table("Schedules").put_item(Item={
        "schedule_id": f"{LOCATION}_{made}", "location": LOCATION, "generation_timestamp": made,
        "schedule_events": [{"start_time_unix": s, "duration_seconds": 60, "reason": "dry"} for s in starts]})


def test_whole_plan_is_sent_ahead_of_time(dispatcher, aws):
    schedule(aws, 100, 200)
    dispatcher.lambda_handler({"source": "aws.events"}, None)
    [(topic, message, _)] = dispatcher.iot.sent
    assert topic == "sprinkler/schedule"
    assert message == {"actuator_id": "sprinkler", "generation_timestamp": "2025-04-20T10:00:00", "schedule_events": [
        {"start_time_unix": 100, "duration_seconds": 60, "reason": "dry"},
        {"start_time_unix": 200, "duration_seconds": 60, "reason": "dry"}]}


def test_newest_plan_wins(dispatcher, aws):
    schedule(aws, 100, made="2025-04-20T10:00:00")
    schedule(aws, 300, made="2025-04-21T10:00:00")
    dispatcher.lambda_handler({}, None)
    assert dispatcher.iot.sent[0][1]["schedule_events"][0]["start_time_unix"] == 300


def test_unchanged_plan_is_sent_again(dispatcher, aws):
    """The Pi uses these messages to know that it's still connected."""
    schedule(aws)
    dispatcher.lambda_handler({}, None)
    dispatcher.lambda_handler({}, None)
    assert len(dispatcher.iot.sent) == 2


def test_no_plan_sends_nothing(dispatcher):
    assert dispatcher.lambda_handler({}, None)["statusCode"] == 200
    assert dispatcher.iot.sent == []


def test_unknown_actuator_is_a_clear_error(dispatcher, aws):
    aws.Table("Sprinkler_Actuators").delete_item(Key={"actuator_id": "sprinkler"})
    with pytest.raises(RuntimeError, match="sprinkler"):
        dispatcher.lambda_handler({}, None)
