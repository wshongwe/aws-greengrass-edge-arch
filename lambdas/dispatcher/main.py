## Dispatcher - sends the planner's schedule to the Pi, on a timer.
## The Pi does the timing itself (greengrass/com.actuator), so watering doesn't wait for the cloud.

import boto3
import json
import logging
import os
from typing import Dict, Optional, Any

# Configure logging
logger = logging.getLogger()
logger.setLevel(logging.INFO) # Use INFO for more detailed operational logs

# Initialize AWS clients (outside handler for reuse)
dynamodb = boto3.resource('dynamodb')
iot = boto3.client('iot-data')

# --- Configuration (Fetched from Environment Variables) ---
ACTUATOR_ID = os.environ.get('ACTUATOR_ID', 'sprinkler') # ID of the actuator to control
SCHEDULE_TOPIC = os.environ.get('SCHEDULE_TOPIC', 'sprinkler/schedule') # MQTT topic the Pi listens to
SCHEDULES_TABLE_NAME = os.environ.get('SCHEDULES_TABLE', 'Schedules')
ACTUATORS_TABLE_NAME = os.environ.get('ACTUATORS_TABLE', 'Sprinkler_Actuators')

schedules_table = dynamodb.Table(SCHEDULES_TABLE_NAME)
actuators_table = dynamodb.Table(ACTUATORS_TABLE_NAME)

def get_latest_schedule(location: str) -> Optional[Dict[str, Any]]:
    """Fetch the most recent schedule for a location."""
    items = schedules_table.query(
        IndexName='location-timestamp-index', # Use the GSI
        KeyConditionExpression='#loc = :loc_val',
        ExpressionAttributeNames={'#loc': 'location'},  # For handling reserved words
        ExpressionAttributeValues={':loc_val': location},
        ScanIndexForward=False,  # Newest first
        Limit=1
    ).get('Items')
    return items[0] if items else None

def get_actuator_location() -> str:
    """The actuator's location decides which schedule applies."""
    item = actuators_table.get_item(Key={'actuator_id': ACTUATOR_ID}).get('Item')
    if not item:
        raise RuntimeError(f"Actuator {ACTUATOR_ID} is not in {ACTUATORS_TABLE_NAME}")
    if not item.get('location'):
        raise RuntimeError(f"Actuator {ACTUATOR_ID} has no location")
    return item['location']

def send_schedule() -> str:
    """Publish the whole plan, even if it hasn't changed. The Pi ignores a plan it already has,
    but a regular message is also how it knows that it's still connected."""
    location = get_actuator_location()
    schedule = get_latest_schedule(location)
    if not schedule:
        return f'No schedule found for location {location}.'
    events = [{
        'start_time_unix': int(event['start_time_unix']),
        'duration_seconds': int(event['duration_seconds']),
        'reason': event.get('reason', 'Scheduled event')
    } for event in schedule['schedule_events']]
    iot.publish(topic=SCHEDULE_TOPIC, qos=1, payload=json.dumps({
        'actuator_id': ACTUATOR_ID,
        'generation_timestamp': schedule['generation_timestamp'],
        'schedule_events': events
    }))
    return f"Sent {schedule['schedule_id']} with {len(events)} watering events."

def lambda_handler(event, context):
    result = send_schedule()
    logger.info(result)
    return {'statusCode': 200, 'body': json.dumps(result)}
