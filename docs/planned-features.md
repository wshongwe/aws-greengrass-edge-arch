## In the works:
# 1. ML model that supports forecasts.
A weather forecast can be wrong, so the Pi can still water just before it rains. A small machine learning model that compares the conditions now with past waterings, and decides whether to water or wait will help with this. This will need:
- Enough saved waterings to learn from, in different weather.
- A label for each one: did it rain soon afterwards?
- A test that the model beats the current rules before it controls any water.

# 2. Controlling >2 locations
Current setup with AWS greengrass controls 2 locations, looking to scale this to 4.

# 3. Detecting of local equipment failures:
Sensors are the closest thing to the ground, so the plan starts from them. A broken one can look normal. Planner needs calibrations from existing sensor data.
