## Lets a signed-in person read the sprinkler's state or switch it by hand.

import boto3
import json
import logging
import os
from decimal import Decimal

logger = logging.getLogger()
logger.setLevel(logging.INFO)

# Initialize AWS clients from environment configuration
dynamodb = boto3.resource('dynamodb')
iot = boto3.client('iot-data')

TABLE_NAME = os.environ.get('ACTUATORS_TABLE', 'Sprinkler_Actuators')
ACTUATOR_ID = os.environ.get('ACTUATOR_ID', 'sprinkler')
IOT_TOPIC = os.environ.get('ACTUATOR_TOPIC', 'sprinkler/control')
COMMAND_EXPIRES_SECONDS = 60
MAX_WATERING_DURATION = int(os.environ.get('MAX_WATERING_DURATION', '900'))
table = dynamodb.Table(TABLE_NAME)

class DecimalEncoder(json.JSONEncoder):
    def default(self, obj):
        if isinstance(obj, Decimal):
            return float(obj)
        return super(DecimalEncoder, self).default(obj)

def respond(status_code, body):
    return {
        'statusCode': status_code,
        'headers': {'Access-Control-Allow-Origin': '*'},
        'body': json.dumps(body, cls=DecimalEncoder)
    }

def is_signed_in(event):
    """True if API Gateway checked the caller, with an authorizer or IAM."""
    context = event.get('requestContext') or {}
    return bool(context.get('authorizer') or (context.get('identity') or {}).get('userArn'))

def read_command(event):
    """Return the requested state, or None if the request is not valid."""
    try:
        body = json.loads(event.get('body') or '')
    except json.JSONDecodeError:
        return None
    if not isinstance(body, dict):
        return None
    if body.get('status') == 'OFF':
        return {'status': 'OFF', 'duration': 0}
    duration = body.get('duration')
    if body.get('status') == 'ON' and type(duration) is int and 0 < duration <= MAX_WATERING_DURATION:
        return {'status': 'ON', 'duration': duration}
    return None

def get_actuator_state():
    item = table.get_item(Key={'actuator_id': ACTUATOR_ID}).get('Item')
    return respond(200, item) if item else respond(404, {'error': 'Actuator not found'})

def update_actuator_state(event):
    if not is_signed_in(event):
        return respond(401, {'error': 'Sign in to control the sprinkler'})
    state = read_command(event)
    if state is None:
        return respond(400, {'error': f'Send status OFF, or ON with a duration of 1 to {MAX_WATERING_DURATION} seconds'})
    iot.publish(
        topic=IOT_TOPIC,
        qos=1,
        # If the Pi is offline, drop the command. Water must not start by surprise hours later.
        messageExpiry=COMMAND_EXPIRES_SECONDS,
        payload=json.dumps({
            'actuator_id': ACTUATOR_ID,
            'state': state,
            'reason': str(json.loads(event['body']).get('reason') or 'Manual command')[:200]
        })
    )
    # The table isn't updated here. It changes when the Pi reports what it really did.
    return respond(200, state)

def lambda_handler(event, context):
    try:
        if event['httpMethod'] == 'GET':
            return get_actuator_state()
        if event['httpMethod'] == 'POST':
            return update_actuator_state(event)
        return respond(405, {'error': 'Method not allowed'})
    except Exception:
        logger.exception("Actuator request failed")
        return respond(500, {'error': 'Could not reach the sprinkler'})
