# Planned features

What comes next for this project, and what each feature needs.

| Feature | In short |
|---|---|
| [Learn from past waterings](#learn-from-past-waterings) | A model learns when to wait, because rain is coming |
| [Control four locations](#control-four-locations) | One system waters four places, each with its own plan |
| [Broken sensor check](#broken-sensor-check) | The system notices a bad soil reading and doesn't act on it |

## Learn from past waterings

**Why:** a forecast can be wrong, so the Pi can still water just before it rains.

**What it does:** a machine learning model compares the conditions now with past waterings, and decides whether to water or wait.

**Ready:** every watering is saved with the soil reading, the forecast and the real weather at that moment.

**Still needed:**
- Enough saved waterings to learn from, in different weather.
- A label for each one: did it rain soon afterwards?
- A test that the model beats the current rules before it controls any water.

## Control four locations

**Why:** each place has its own soil and weather, so each needs its own plan.

**What it does:** the cloud makes one plan per location, and each Pi only follows its own.

**Ready:** plans are stored by location, and a Pi ignores messages meant for another one.

**Still needed:**
- A planner, dispatcher and manual control that handle a list of locations. Today each is set up for one.
- A location or device name in each sensor upload.
- A separate name for each sprinkler.

## Broken sensor check

**Why:** the soil sensor is the closest thing to the ground, so the plan starts from it. A broken one can look normal. Stuck at 0 V it looks like wet soil, and stuck at 3.3 V it looks like very dry soil.

**What it does:** ignores a reading that real soil can't give, keeps the last good plan, and reports that the sensor needs attention.

**Still needed:**
- The lowest and highest voltage that real soil gives with this sensor.
- The same check in the planner and on the Pi, for when it has no connection.
- A backup soil sensor on each Pi, so watering can go on when one fails.
