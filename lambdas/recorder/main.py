## Recorder - saves what the Pi reports: the sprinkler's current state, and one row per watering.
## Each row holds the soil, the forecast and the real weather at that moment, so that a model can
## later learn when a watering wasn't needed.

import boto3
import json
import logging
import os
import requests
import time
from datetime import datetime, timezone
from decimal import Decimal
from typing import Dict, Optional, Any

logger = logging.getLogger()
logger.setLevel(logging.INFO)

dynamodb = boto3.resource('dynamodb')
actuators_table = dynamodb.Table(os.environ.get('ACTUATORS_TABLE', 'Sprinkler_Actuators'))
weather_cache_table = dynamodb.Table(os.environ.get('WEATHER_CACHE_TABLE', 'WeatherDataCache'))
watering_log_table = dynamodb.Table(os.environ.get('WATERING_LOG_TABLE', 'Watering_Log'))

WEATHER_API_KEY = os.environ.get('WEATHER_API_KEY')
CURRENT_WEATHER_URL = "https://api.openweathermap.org/data/2.5/weather"
REQUEST_TIMEOUT_SECONDS = 10
HALF_AN_HOUR = 1800

# What the Pi may change. Its location is set by hand and never comes from the Pi.
STATE_FIELDS = ('state', 'last_on_reason', 'last_triggered_event_time_unix', 'expected_end_time_unix')

def save_state(report: Dict[str, Any]) -> str:
    """Update the sprinkler's record, and return its location."""
    values = {field: report[field] for field in STATE_FIELDS if field in report}
    values['last_updated'] = datetime.now(timezone.utc).isoformat()
    return actuators_table.update_item(
        Key={'actuator_id': report['actuator_id']},
        UpdateExpression='SET ' + ', '.join(f'#{field} = :{field}' for field in values),
        ConditionExpression='attribute_exists(actuator_id)', # Refuse a report from an unknown device
        ExpressionAttributeNames={f'#{field}': field for field in values},
        ExpressionAttributeValues={f':{field}': value for field, value in values.items()},
        ReturnValues='ALL_NEW'
    )['Attributes']['location']

def conditions(entry: Dict[str, Any]) -> Dict[str, Any]:
    """The same fields for a forecast and for real weather, so that the two can be compared."""
    return {
        'time_unix': entry['dt'],
        'temp_f': entry['main']['temp'],
        'humidity_percent': entry['main'].get('humidity'),
        'pressure_hpa': entry['main'].get('pressure'),
        'wind_mph': entry.get('wind', {}).get('speed'),
        'clouds_percent': entry.get('clouds', {}).get('all'),
        'rain_mm': entry.get('rain', {}).get('1h', 0),
        'rain_chance': entry.get('pop')  # Forecasts only
    }

def get_forecast(location: str, moment: int) -> Optional[Dict[str, Any]]:
    """The newest forecast that the planner had stored at that moment."""
    items = weather_cache_table.query(
        KeyConditionExpression='#loc = :loc AND #ts <= :moment',
        ExpressionAttributeNames={'#loc': 'location', '#ts': 'timestamp'},
        ExpressionAttributeValues={':loc': location, ':moment': moment},
        ScanIndexForward=False, # Newest first
        Limit=1
    )['Items']
    return json.loads(items[0]['data']) if items else None

def get_current_weather(lat: float, lon: float) -> Optional[Dict[str, Any]]:
    """The real weather now. A watering is worth saving without it, so a failure is only logged."""
    try:
        response = requests.get(CURRENT_WEATHER_URL, timeout=REQUEST_TIMEOUT_SECONDS, params={
            'lat': lat, 'lon': lon, 'units': 'imperial', 'appid': WEATHER_API_KEY})
        response.raise_for_status()
        return conditions(response.json())
    except (requests.exceptions.RequestException, KeyError, ValueError) as e:
        # Only the type, because the full message includes the API key
        logger.warning(f"No current weather for this watering ({type(e).__name__})")
        return None

def log_watering(report: Dict[str, Any], location: str) -> None:
    skipped = 'skipped_event_time_unix' in report
    duration = report['state']['duration']
    start = report['skipped_event_time_unix'] if skipped else report['expected_end_time_unix'] - duration

    forecast = get_forecast(location, start)
    hour = min(forecast['list'], key=lambda entry: abs(entry['dt'] - start), default=None) if forecast else None
    if hour and abs(hour['dt'] - start) > HALF_AN_HOUR:
        hour = None
    # A report that was held back while offline is too old for the current weather to describe it.
    is_recent = abs(time.time() - start) <= HALF_AN_HOUR
    observed = get_current_weather(forecast['query_lat'], forecast['query_lon']) if forecast and is_recent else None

    row = {
        'actuator_id': report['actuator_id'],
        'start_time_unix': start,
        'location': location,
        'duration_seconds': duration,
        'skipped': skipped,
        'reason': 'Soil was already wet' if skipped else report.get('last_on_reason'),
        'soil': report.get('soil'),
        'forecast': conditions(hour) if hour else None,
        'observed': observed
    }
    watering_log_table.put_item(Item=json.loads(json.dumps(row), parse_float=Decimal))

def lambda_handler(report, context):
    """Started by an IoT rule on sprinkler/state."""
    location = save_state(report)
    if report['state']['status'] == 'ON' or 'skipped_event_time_unix' in report:
        log_watering(report, location)
    logger.info(f"Recorded {report['state']} for {report['actuator_id']}")
