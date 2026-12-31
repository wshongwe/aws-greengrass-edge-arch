# Predictive irrigation at the edge, with AWS IoT Greengrass

This project waters plants before the soil dries out, and moves the work as close to the plants as it can. The cloud makes a watering plan for the next four days. A Raspberry Pi stores the plan and carries it out by itself, so watering starts and stops on time even when the internet is down.

The Pi does as little as possible on purpose. Its power and memory are meant for the sensors and sprinklers around it, so the forecasting stays in the cloud, and the Pi only keeps up to 96 hours of schedule.

Today the planner follows rules and a simple drying estimate. A machine learning model is a planned update.

## How it works

```mermaid
flowchart LR
  subgraph Pi [Raspberry Pi]
    N[Sensors]
    F[Stored plan, up to 96 h]
    V[Sprinkler]
    F -->|on time, offline too| V
  end
  subgraph Cloud [AWS]
    S[(S3)]
    L[Planner]
    D[(DynamoDB)]
    C[Dispatcher]
    R[Recorder]
    S --> L --> D --> C
  end
  W[OpenWeather] -->|forecast| L
  W -->|real weather| R
  N -->|latest reading| S
  C -->|whole plan| F
  V -->|what it did, and the soil| R
  R --> D
  U[API] -->|manual on or off| V
```

1. **Sense, on the Pi.** `greengrass/com.unified_sensor` reads the soil and temperature every 3 minutes, and uploads the latest reading to S3 every 30 minutes.
2. **Plan, in the cloud.** Each upload starts the planner (`lambdas/predictive-scheduler`). For each of the next 96 hours, it estimates how much heat dries the soil and how much rain wets it. When the soil would get too dry, it plans 30 to 900 seconds of watering, and saves the plan in DynamoDB.
3. **Send.** On a timer, the dispatcher (`lambdas/dispatcher`) sends the newest plan to the Pi.
4. **Act, on the Pi.** `greengrass/com.actuator` stores the plan in one small file and follows it by its own clock.
5. **Record.** The Pi reports each watering, and the recorder (`lambdas/recorder`) saves it with the soil reading, the forecast, and the real weather at that moment if the Pi was online.

Three API functions (`lambdas/api`) return the latest readings and schedules, and let a signed-in person switch the sprinkler by hand.

## What happens when things go wrong

| If | Then |
|---|---|
| The internet goes down | The Pi follows its stored plan for up to 96 hours. Before each watering it checks its own soil reading, and skips the watering if the soil is already wet. Greengrass holds its reports and sends them later |
| The Pi restarts | It reads the plan back from its file, and doesn't repeat a watering that had started |
| The power was out at watering time | It still waters if it's less than 25 minutes late, and otherwise skips to the next event |
| A plan asks for too much water | The Pi stops after 15 minutes, whatever the message says |
| Someone sends a manual command while the Pi is offline | The command expires after a minute, so water never starts by surprise later |

## Messages

| Topic | From | To | Content |
|---|---|---|---|
| `sprinkler/schedule` | Dispatcher | Pi | `{"actuator_id": "sprinkler", "generation_timestamp": "…", "schedule_events": [{"start_time_unix": 1760000000, "duration_seconds": 60, "reason": "…"}]}` |
| `sprinkler/control` | API | Pi | `{"actuator_id": "sprinkler", "state": {"status": "ON", "duration": 60}, "reason": "…"}` |
| `sprinkler/state` | Pi | Recorder | `{"actuator_id": "sprinkler", "state": {"status": "ON", "duration": 60}, "soil": {"voltage": 1.66, "temp_f": 77.0, "status": "dry"}, …}` |

## Try it locally before AWS

You can check the logic on a laptop first, with a leaner version: just the planner's calculation and the Pi's timing.

- **Get ready:** install `boto3` and `requests`, and set `AWS_DEFAULT_REGION` to any region. You don't need an AWS account, a weather key or a Pi.
- **Plan:** call the planner's `predict_future_watering()` with a soil voltage, such as 1.70 for dry soil, and a small made-up forecast. It returns the watering events.
- **Water:** give the `Sprinkler` class in `actuator.py` a stand-in valve whose `on()` and `off()` only print.
- **Connect them:** pass the events to `receive()` as a `sprinkler/schedule` message, with the first one a few seconds away. Then call `run()` and watch the valve switch on and off.
- **Restart it:** stop the program before the watering and start it again. It picks the plan up from `plan.json`.
- **Add AWS last:** once that works, install `requirements-dev.txt` and run `python -m pytest`, which uses a fake AWS account. Then follow the setup below one part at a time.

## Setup

**On the Pi:** put `actuator.py` in your own bucket, replace `YOUR_BUCKET` in `greengrass/com.actuator/recipe.json`, and deploy it as version 2.0.0 of `com.actuator`. It needs the Python packages `awsiotsdk`, `gpiozero` and `lgpio`.

**In AWS:**

- A timer that runs the dispatcher every 25 minutes. The Pi counts itself as disconnected after 30 minutes without a message, so for a slower timer, raise `OFFLINE_AFTER` on the Pi.
- An IoT rule that passes the Pi's reports to the recorder: `SELECT * FROM 'sprinkler/state'`.
- An index on `Schedules` named `location-timestamp-index`, with `location` and `generation_timestamp` as its keys.
- A `Watering_Log` table, with `actuator_id` (text) and `start_time_unix` (number) as its keys.
- A record for the sprinkler in `Sprinkler_Actuators`, with a `location` that matches the one the planner saves, such as `Exampleville`.
- An authorizer or IAM sign-in on the API's `POST`. Without one, the function refuses every command.
- A trigger that starts the planner only for raw sensor files (`readings/`). If its own results also start it, it runs in a loop.

**For a second location:** add another planner, dispatcher and sensor bucket, with that place's `LOCATION` and its own `ACTUATOR_ID`. In the run commands on its Pi, set the same `ACTUATOR_ID`, and set `S3_BUCKET` to its bucket. Both locations share the tables, the topics and the recorder. To switch it by hand, add another actuator API too.

| Variable | Used by | Meaning |
|---|---|---|
| `WEATHER_API_KEY` | planner, recorder | OpenWeather key |
| `LOCATION`, `COUNTRY_CODE` | planner | The place to forecast |
| `W_CACHE_DURATION` | planner | Seconds to reuse a forecast, such as `43200` |
| `PROCESSED_DATA_BUCKET` | planner | Bucket for its results |
| `TELEMETRY_BUCKET` | telemetry API | The same bucket |
| `SCHEDULES_TABLE` | planner, dispatcher, schedule API | Default `Schedules` |
| `ACTUATORS_TABLE` | dispatcher, recorder, actuator API | Default `Sprinkler_Actuators` |
| `ACTUATOR_ID` | dispatcher, actuator API | Default `sprinkler` |
| `WATERING_LOG_TABLE` | recorder | Default `Watering_Log` |
| `SCHEDULE_TOPIC`, `ACTUATOR_TOPIC` | dispatcher, actuator API | Defaults `sprinkler/schedule`, `sprinkler/control`, which the Pi expects |

## Planned updates

- **Learn from past waterings.** A forecast can be wrong, so the Pi can still water just before it rains. Every watering is saved with the soil and weather around it, and once there's enough data, a model will learn when to wait.
- **Control four locations** instead of two.

See [planned features](docs/planned-features.md) for the details.
