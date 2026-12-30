import boto3
from botocore.config import Config
import json
import logging
import os
from datetime import datetime
from decimal import Decimal

logger = logging.getLogger()
logger.setLevel(logging.INFO)

s3_client = boto3.client('s3', config=Config(signature_version='s3v4'))
BUCKET_NAME = os.environ.get('TELEMETRY_BUCKET', 'sensordata')

class DecimalEncoder(json.JSONEncoder):
    def default(self, obj):
        if isinstance(obj, Decimal):
            return float(obj)
        return super(DecimalEncoder, self).default(obj)

def get_latest_sensor_data():
    try:
        # S3 lists files by name, and names start with the location, so compare dates instead
        paginator = s3_client.get_paginator('list_objects_v2')
        pages = paginator.paginate(Bucket=BUCKET_NAME, Prefix='processed_data_')
        files = [item for page in pages for item in page.get('Contents', [])]
        if not files:
            logger.warning("No processed data files found in bucket.")
            return None
        latest_file = max(files, key=lambda item: item['LastModified'])
        logger.info(f"Found most recent file: {latest_file['Key']}")

        response = s3_client.get_object(Bucket=BUCKET_NAME, Key=latest_file['Key'])
        file_content = response['Body'].read().decode('utf-8')
        return json.loads(file_content, parse_float=Decimal)
        
    except Exception as e:
        logger.error(f"Error fetching latest data from S3: {str(e)}")
        raise e

def lambda_handler(event, context):
    try:
        query_params = event.get('queryStringParameters', {}) or {}
        limit = int(query_params.get('limit', 10))
        
        data = get_latest_sensor_data()
        
        if not data:
            return {
                'statusCode': 404,
                'headers': {
                    'Access-Control-Allow-Origin': '*'
                },
                'body': json.dumps({
                    'message': 'No sensor data found',
                    'timestamp': datetime.now().isoformat()
                })
            }
        
        sorted_readings = sorted(data.get('sensor_readings', []), 
                               key=lambda x: x.get('timestamp', ''), 
                               reverse=True)[:limit]
        
        logger.info(f"Returning {len(sorted_readings)} readings")
        
        return {
            'statusCode': 200,
            'headers': {
                'Access-Control-Allow-Origin': '*'
            },
            'body': json.dumps({
                'timestamp': data.get('processed_timestamp'),
                'items': sorted_readings,
                'trends': data.get('trends'),
                'schedule': data.get('predicted_schedule'),
                'debug': {
                    'total_readings': len(data.get('sensor_readings', [])),
                    'returned_readings': len(sorted_readings)
                }
            }, cls=DecimalEncoder)
        }
        
    except Exception as e:
        logger.error("Error: %s", str(e), exc_info=True)
        return {
            'statusCode': 500,
            'headers': {
                'Access-Control-Allow-Origin': '*'
            },
            'body': json.dumps({
                'error': 'Could not load telemetry'
            })
        }
