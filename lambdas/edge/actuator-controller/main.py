# actuator_control.py

import boto3
import json
import logging
import os
import time
from datetime import datetime, timezone
from typing import Dict, Optional, Any, Tuple
from botocore.exceptions import ClientError

# Configure logging
logger = logging.getLogger()
logger.setLevel(logging.INFO) # Use INFO for more detailed operational logs

# Initialize AWS clients (outside handler for reuse)
dynamodb = boto3.resource('dynamodb')
iot = boto3.client('iot-data')

# --- Configuration (Fetched from Environment Variables) ---
ACTUATOR_ID = os.environ.get('ACTUATOR_ID', 'actuator_1') # ID of the actuator to control
ACTUATOR_TOPIC = os.environ.get('ACTUATOR_TOPIC', 'sprinkler/control') # MQTT topic
SCHEDULES_TABLE_NAME = os.environ.get('SCHEDULES_TABLE_NAME', 'Schedules')
ACTUATORS_TABLE_NAME = os.environ.get('ACTUATORS_TABLE_NAME', 'Sprinkler_Actuators')
CHECK_INTERVAL_SECONDS = int(os.environ.get('CHECK_INTERVAL_SECONDS', '1500')) # How often lambda runs (e.g., 300s = 5 mins)

schedules_table = dynamodb.Table(SCHEDULES_TABLE_NAME)
actuators_table = dynamodb.Table(ACTUATORS_TABLE_NAME)

## IF STORING PREDICTED WATERING SCHEDULES, USE GSI TO RETRIEVE LATEST SCHEDULE
# def get_latest_schedule(location: str) -> Optional[Dict[str, Any]]:
#     #Fetches the most recent schedule item from DynamoDB for a given location.
#     if not location:
#         logger.error("Cannot fetch schedule without a location.")
#         return None
#     try:
#         logger.info(f"Querying DynamoDB for location: {location}")
#         response = schedules_table.query(
#             IndexName='location-timestamp-index', # Use the GSI
#             KeyConditionExpression='#loc = :loc_val',
#             ExpressionAttributeNames={'#loc': 'location'},  # For handling reserved words
#             ExpressionAttributeValues={':loc_val': location},
#             ScanIndexForward=False,  # Sort by timestamp descending
#             Limit=1
#         )

#         if response.get('Items'):
#             schedule = response['Items'][0]
#             logger.info(f"Fetched latest schedule: {schedule.get('schedule_id')}")
#             return schedule
#         else:
#             logger.info(f"No schedules found for location: {location}")
#             return None
#     except ClientError as e:
#         logger.error(f"Error fetching schedule from DynamoDB: {e}", exc_info=True)
#         return None

## WHEN STORING ONLY ONE ITEM PER LOCATION - Table is a state store, not a historical log
def get_latest_schedule(location: str) -> Optional[Dict[str, Any]]:
    try:
        response = schedules-table.get_item(Key={'location': location})
        return response.get('Item')
    except ClientError as e:
        logger.error(f"Error fetching schedule for location {location}: {e.response['Error']['Message']}")
        return None

def get_current_actuator_state() -> Dict[str, Any]:
    try:
        response = actuators_table.get_item(Key={'actuator_id': ACTUATOR_ID})
        if 'Item' in response:
            state = response['Item'] # type: Dict[str, Any]
            # Ensure essential keys exist, provide defaults if not
            state.setdefault('state', {
                'status': 'OFF',
                'duration': 0
            })
            state.setdefault('last_triggered_event_time_unix', 0)
            state.setdefault('expected_end_time_unix', 0)
            # Fetch location, critical for finding schedules
            if 'location' not in state or not state['location']:
                logger.error(f"Actuator {ACTUATOR_ID} item in DynamoDB is missing the 'location' attribute.")
                # Return a default/empty state indicating failure to get crucial info
                # Alternatively, could raise an exception
                return {'error': 'Missing location in actuator state'}

            logger.info(f"Fetched actuator state: {state}")
            return state
        else:
            logger.error(f"No item found for actuator {ACTUATOR_ID} in {ACTUATORS_TABLE_NAME}. Cannot determine location.")
            # Return state indicating failure
            return {
                'actuator_id': ACTUATOR_ID,
                'location': actuator_location,
                'error': f"DynamoDB error fetching state: {e}",
                'state': { # Provide last known state structure if possible, but indicate error
                    'status': 'OFF',
                    'duration': 0
                },
                'last_triggered_event_time_unix': 0,
                'expected_end_time_unix': 0,
                'last_updated': datetime.now(timezone.utc).isoformat()
            }
    except ClientError as e:
        logger.error(f"Error fetching actuator state: {e}", exc_info=True)
        # Return error state on failure
        return {
            'actuator_id': ACTUATOR_ID,
            'location': actuator_location,
            'error': f"DynamoDB error fetching state: {e}",
            'state': { # Provide last known state structure if possible, but indicate error
                'status': 'OFF',
                'duration': 0
            },
            'last_triggered_event_time_unix': 0,
            'expected_end_time_unix': 0,
            'last_updated': datetime.now(timezone.utc).isoformat()
        }

def update_actuator_state(new_state_values: Dict) -> None:
    """Updates the actuator state in DynamoDB."""
    try:
        logger.info(f"Updating actuator state: {new_state_values}")
        update_expression_parts = []
        expression_attribute_values = {}
        expression_attribute_names = {} # For handling reserved keywords

        # Add mandatory timestamp
        new_state_values['last_updated'] = datetime.now(timezone.utc).isoformat()

        for key, value in new_state_values.items():
            placeholder_name = f"#{key}" # Placeholder for attribute name
            placeholder_value = f":{key}" # Placeholder for attribute value

            # Use the name placeholder in the expression part
            update_expression_parts.append(f"{placeholder_name} = {placeholder_value}")

            # Map the placeholders to actual names and values
            expression_attribute_names[placeholder_name] = key
            expression_attribute_values[placeholder_value] = value

        update_expression = "SET " + ", ".join(update_expression_parts)

        actuators_table.update_item(
            Key={'actuator_id': ACTUATOR_ID},
            UpdateExpression=update_expression,
            ExpressionAttributeValues=expression_attribute_values,
            ExpressionAttributeNames=expression_attribute_names
        )
        logger.info("Actuator state updated successfully.")
    except ClientError as e:
        logger.error(f"Error updating actuator state in DynamoDB: {e}", exc_info=True)

def publish_mqtt_message(payload: Dict) -> None:
    """Publishes a control message to the MQTT topic."""
    try:
        logger.info(f"Publishing MQTT to {ACTUATOR_TOPIC}: {payload}")
        iot.publish(
            topic=ACTUATOR_TOPIC,
            qos=1,
            payload=json.dumps(payload)
        )
        logger.info("MQTT message published successfully.")
    except ClientError as e:
        logger.error(f"Error publishing MQTT message: {e}", exc_info=True)
        # Depending on severity, might want to raise exception here

def lambda_handler(event, context):
    """Main handler for the actuator control lambda."""
    logger.info("ActuatorControlLambda started.")
    current_time_unix = int(time.time())

    # 1. Get current actuator state (which includes location)
    actuator_state = get_actuator_state()
    if 'error' in actuator_state:
        logger.error(f"Failed to get actuator state: {actuator_state['error']}. Exiting.")
        # Consider returning 500 or different status based on error type
        return {'statusCode': 500, 'body': json.dumps(f"Failed to get actuator state: {actuator_state['error']}")}

    actuator_location = actuator_state.get('location') # Location fetched from actuator's state
    if not actuator_location:
        logger.error(f"Location could not be determined for actuator {ACTUATOR_ID}. Exiting.")
        return {'statusCode': 500, 'body': json.dumps(f"Missing location for actuator {ACTUATOR_ID}")}

    # 2. Get the latest schedule for the actuator's specific location
    latest_schedule = get_latest_schedule(actuator_location)
    if not latest_schedule or 'schedule_events' not in latest_schedule:
        logger.info(f"No valid schedule found or schedule has no events for location {actuator_location}. Exiting.")
        return {'statusCode': 200, 'body': json.dumps(f'No schedule found for location {actuator_location}.')}

    schedule_events = latest_schedule['schedule_events']

    # 3. Check for scheduled 'ON' events
    triggered_on_this_run = False
    if actuator_state.get('status', 'OFF') == 'OFF': # Only try to turn ON if currently OFF
        for scheduled_event in schedule_events:
            event_start_time = int(scheduled_event.get('start_time_unix', 0))
            event_duration = int(scheduled_event.get('duration_seconds', 0))

            # Check if event should have started within the check interval AND hasn't been triggered before
            is_due = (current_time_unix - CHECK_INTERVAL_SECONDS) <= event_start_time < current_time_unix
            is_new = event_start_time > int(actuator_state.get('last_triggered_event_time_unix', 0))

            if is_due and is_new and event_duration > 0:
                logger.info(f"Found due event: StartTime={event_start_time}, Duration={event_duration}. CurrentTime={current_time_unix}")

                # Publish MQTT ON message
                mqtt_payload = {
                    'actuator_id': ACTUATOR_ID,
                    'location': actuator_location,
                    'state': {
                        'status': 'ON',
                        'duration': event_duration
                    }
                }
                publish_mqtt_message(mqtt_payload)
                logger.info(f"Published MQTT message: {mqtt_payload}")

                # Update state in DynamoDB
                new_state = {
                    'state': {
                        'status': 'ON',
                        'duration': event_duration
                    },
                    'last_triggered_event_time_unix': event_start_time,
                    'expected_end_time_unix': event_start_time + event_duration,
                    'last_on_reason': scheduled_event.get('reason', 'Scheduled event') # Store reason
                }
                update_actuator_state(new_state)

                triggered_on_this_run = True
                break # Process only the first due event per run

    # 4. Check for scheduled 'OFF' (based on expected end time)
    # Do this check even if we just turned it on, or if it was already ON
    if not triggered_on_this_run and actuator_state.get('status', 'OFF') == 'ON':
        if current_time_unix >= int(actuator_state.get('expected_end_time_unix', 0)):
            logger.info(f"Actuator {ACTUATOR_ID} expected end time {actuator_state['expected_end_time_unix']} reached or passed. CurrentTime={current_time_unix}. Sending OFF command.")

            # Publish MQTT OFF message
            mqtt_payload = {
                'actuator_id': ACTUATOR_ID,
                'location': actuator_location,
                'state': {
                    'status': 'OFF'
                }
            }
            publish_mqtt_message(mqtt_payload)

            # Update state in DynamoDB
            new_state = {
                'state': {
                    'status': 'OFF',
                    'duration': 0
                },
                # Keep last_triggered_event_time_unix and expected_end_time_unix for history
            }
            update_actuator_state(new_state)
        else:
             logger.info(f"Actuator {ACTUATOR_ID} is ON, but expected end time {actuator_state['expected_end_time_unix']} not yet reached. CurrentTime={current_time_unix}")


    logger.info("ActuatorControlLambda finished.")
    return {
        'statusCode': 200,
        'body': json.dumps('Actuator control check complete.')
    }
