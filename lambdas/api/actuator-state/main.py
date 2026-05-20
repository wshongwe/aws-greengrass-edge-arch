## Bridges gap between the core orchestrator (the Brain) and the actuator (the Brawn).

import boto3
import json
import os
from decimal import Decimal
from datetime import datetime

# Initialize AWS clients from environment configuration
dynamodb = boto3.resource('dynamodb')
iot = boto3.client('iot-data')

TABLE_NAME = os.environ.get('ACTUATORS_TABLE', 'Sprinkler_Actuators')
IOT_TOPIC = os.environ.get('ACTUATOR_TOPIC', 'sprinkler/control')
table = dynamodb.Table(TABLE_NAME)

class DecimalEncoder(json.JSONEncoder):
    def default(self, obj):
        if isinstance(obj, Decimal):
            return float(obj)
        return super(DecimalEncoder, self).default(obj)

def get_actuator_state(event, context):
    try:
        response = table.get_item(
            Key={'actuator_id': 'sprinkler'}
        )
        
        if 'Item' not in response:
            return {
                'statusCode': 404,
                'headers': {
                    'Access-Control-Allow-Origin': '*',
                    'Access-Control-Allow-Credentials': True
                },
                'body': json.dumps({'error': 'Actuator not found'})
            }
            
        return {
            'statusCode': 200,
            'headers': {
                'Access-Control-Allow-Origin': '*',
                'Access-Control-Allow-Credentials': True
            },
            'body': json.dumps(response['Item'], cls=DecimalEncoder)
        }
        
    except Exception as e:
        return {
            'statusCode': 500,
            'headers': {
                'Access-Control-Allow-Origin': '*',
                'Access-Control-Allow-Credentials': True
            },
            'body': json.dumps({'error': str(e)})
        }

def update_actuator_state(event, context):
    try:
        body = json.loads(event['body'])
        
        state = {
            'actuator_id': 'sprinkler',
            'status': body['status'],
            'duration': body['duration'],
            'reason': body['reason'],
            'last_updated': datetime.now().isoformat()
        }
        
        table.put_item(Item=state)
        
        iot.publish(
            topic=IOT_TOPIC,
            qos=1,
            payload=json.dumps(state)
        )
        
        return {
            'statusCode': 200,
            'headers': {
                'Access-Control-Allow-Origin': '*',
                'Access-Control-Allow-Credentials': True
            },
            'body': json.dumps(state)
        }
        
    except Exception as e:
        return {
            'statusCode': 500,
            'headers': {
                'Access-Control-Allow-Origin': '*',
                'Access-Control-Allow-Credentials': True
            },
            'body': json.dumps({'error': str(e)})
        }

def lambda_handler(event, context):
    if event['httpMethod'] == 'GET':
        return get_actuator_state(event, context)
    elif event['httpMethod'] == 'POST':
        return update_actuator_state(event, context)
    else:
        return {
            'statusCode': 405,
            'headers': {
                'Access-Control-Allow-Origin': '*',
                'Access-Control-Allow-Credentials': True
            },
            'body': json.dumps({'error': 'Method not allowed'})
        }
