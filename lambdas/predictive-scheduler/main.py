import boto3
import csv
import io
import logging
import os
import requests
import json
import time
from typing import Dict, List, Optional, Tuple
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from botocore.exceptions import ClientError
import math # Added for potential ET calculations

# Configure logging for AWS Lambda
logger = logging.getLogger()
logger.setLevel(logging.INFO)

# Remove any existing handlers to avoid duplicate logs
for handler in logger.handlers:
    logger.removeHandler(handler)

# Add a StreamHandler to send logs to CloudWatch
handler = logging.StreamHandler()
handler.setFormatter(logging.Formatter('%(asctime)s - %(levelname)s - %(message)s'))
logger.addHandler(handler)

# Initialize AWS clients outside the handler for reuse
s3 = boto3.client('s3')
dynamodb = boto3.resource('dynamodb')

# Environment Configuration
def validate_environment() -> None:
    """Validates that all required environment variables are set."""
    required_vars = [
        "WEATHER_API_KEY",
        "LOCATION",
        "COUNTRY_CODE",
        "PROCESSED_DATA_BUCKET",
        "WEATHER_DATA",
        "SCHEDULES_DATA_TABLE",
        "SENSOR_READINGS_TABLE",
        "DEFAULT_EDGE_DEVICE"
    ]
    missing_vars = [var for var in required_vars if os.environ.get(var) is None]
    if missing_vars:
        raise ValueError(f"Missing environment variables: {missing_vars}")

# Weather API Configuration
WEATHER_API_KEY = os.environ.get('WEATHER_API_KEY')
WEATHER_API_URL = "https://pro.openweathermap.org/data/2.5/forecast/hourly"
GEOCODING_API_URL = "http://api.openweathermap.org/geo/1.0/direct"
GEOCODING_ZIP_API_URL = "http://api.openweathermap.org/geo/1.0/zip"
# Explicitly request 96 hourly forecasts (4 days)
HOURLY_FORECAST_COUNT = 96
LOCATION = os.environ.get('LOCATION')
COUNTRY_CODE = os.environ.get('COUNTRY_CODE', 'us')

# Watering Thresholds & Parameters
# DRY_THRESHOLD = float(os.environ.get('DRY_THRESHOLD', '1.6')) # Voltage corresponding to dry soil - Now MOISTURE_HIGH
# WET_THRESHOLD = float(os.environ.get('WET_THRESHOLD', '1.3')) # Target voltage after watering - Now MOISTURE_LOW / TARGET_VOLTAGE
MOISTURE_LOW = float(os.environ.get('MOISTURE_LOW', '1.45')) # Lower bound of ideal moisture (voltage)
MOISTURE_HIGH = float(os.environ.get('MOISTURE_HIGH', '1.65')) # Upper bound of ideal moisture / trigger point (voltage)
TARGET_VOLTAGE = float(os.environ.get('TARGET_VOLTAGE', '1.50')) # Target voltage within the ideal range after watering

BASE_WATERING_DURATION = int(os.environ.get('BASE_WATERING_DURATION', '60')) # Base seconds (consider if this needs adjustment)
TEMP_WATERING_FACTOR = int(os.environ.get('TEMP_WATERING_FACTOR', '10')) # Extra seconds per degree F over threshold
TEMP_THRESHOLD = float(os.environ.get('TEMP_THRESHOLD', '77.0')) # Temp threshold for longer watering
# RAIN_DURATION_FACTOR = float(os.environ.get('RAIN_DURATION_FACTOR', '0.5')) # Reduction if rain likely (used in old logic, might remove)
# RAIN_PROBABILITY_THRESHOLD = float(os.environ.get('RAIN_PROBABILITY_THRESHOLD', '50.0')) # % (used in old logic, might remove)
MIN_WATERING_DURATION = int(os.environ.get('MIN_WATERING_DURATION', '30')) # Minimum seconds to water
MAX_WATERING_DURATION = int(os.environ.get('MAX_WATERING_DURATION', '900')) # Maximum seconds (e.g., 15 mins) to prevent extreme values

# Recalibrate based on new target range and base duration
# Assumes BASE_WATERING_DURATION brings voltage from MOISTURE_HIGH down to TARGET_VOLTAGE
if BASE_WATERING_DURATION > 0:
    VOLTAGE_DECREASE_PER_SECOND = (MOISTURE_HIGH - TARGET_VOLTAGE) / BASE_WATERING_DURATION
else:
    VOLTAGE_DECREASE_PER_SECOND = 0.001 # Default small decrease if base duration is 0

# ET Calculation Parameters (Example - adjust based on chosen model)
ET_CROP_FACTOR = float(os.environ.get('ET_CROP_FACTOR', '0.7')) # Kc value (adjust for plant type)
ET_REFERENCE_LATITUDE = float(os.environ.get('ET_REFERENCE_LATITUDE', '34.0')) # Latitude for ET calculation (if needed)

# Constants for Indoor ET Estimation (REQUIRE CALIBRATION)
# Base voltage increase per hour at the reference temperature due to drying
INDOOR_ET_BASE_VOLTAGE_DROP_PER_HOUR = float(os.environ.get('INDOOR_ET_BASE_V_DROP', '0.003')) # CALIBRATE
# Reference temperature in Fahrenheit for the base drop
INDOOR_ET_BASE_TEMP_F = float(os.environ.get('INDOOR_ET_BASE_TEMP_F', '73.0')) # CALIBRATE (typical indoor temp)
# Additional voltage drop per hour for each degree F above the base temp
INDOOR_ET_TEMP_SENSITIVITY = float(os.environ.get('INDOOR_ET_TEMP_SENSITIVITY', '0.00015')) # CALIBRATE

# Weather Cache Configuration
WEATHER_CACHE = {}
WEATHER_CACHE_TTL = 43200  # 12 hours in seconds, matching the sensor data upload cycle
weather_table_name = os.environ.get('WEATHER_DATA', 'weather_data')
WEATHER_CACHE_TABLE = dynamodb.Table(weather_table_name)

# AWS Resource Configuration
PROCESSED_DATA_BUCKET = os.environ.get('PROCESSED_DATA_BUCKET', 'processed-sensor-data')
SCHEDULES_TABLE = os.environ.get('SCHEDULES_DATA_TABLE')

def store_sensor_readings(readings: List[Dict]) -> None:
    """Store multiple sensor readings in DynamoDB using batch writes."""
    default_sensor_id = os.environ.get('DEFAULT_EDGE_DEVICE', 'UNKNOWN DEVICE')    # If not found, call it an unknown device.
    try:
        table_name_str = os.environ.get('SENSOR_READINGS_TABLE', "Sensor_Readings")
        table = dynamodb.Table(table_name_str)
        with table.batch_writer() as batch:
            for reading in readings:
                # Ensure required fields are present
                if 'sensor_id' not in reading:
                    reading['sensor_id'] = default_sensor_id  # Default sensor ID
                    
                if 'timestamp' not in reading:
                    reading['timestamp'] = datetime.now().isoformat()
                    
                # Convert float values to Decimal for DynamoDB
                reading['voltage'] = Decimal(str(reading['voltage']))
                reading['temp_f'] = Decimal(str(reading['temp_f']))
                
                # Create a composite sort key using timestamp
                reading['reading_id'] = f"{reading['sensor_id']}#{reading['timestamp']}"
                
                batch.put_item(Item=reading)
        logger.info(f"Stored {len(readings)} sensor readings in batch")
    except Exception as e:
        logger.error(f"Error storing sensor readings: {str(e)}", exc_info=True)
        raise

def _get_canonical_location(location_query: str, api_key: str, country_code: str) -> Tuple[Optional[str], Optional[float], Optional[float]]:
    """Attempts to find coordinates and a canonical city name for a given query (city or zip)."""
    lat: Optional[float] = None
    lon: Optional[float] = None
    city_name: Optional[str] = None
    canonical_location: Optional[str] = None

    try:
        # 1. Try geocoding (handles both zip and city name)
        # Try zip code format first
        if location_query.isdigit() and country_code:
            geo_params = {'zip': f"{location_query},{country_code}", 'appid': api_key}
            api_url = GEOCODING_ZIP_API_URL
            logger.info(f"Attempting geocode via ZIP: {location_query},{country_code}")
        else:
            geo_params = {'q': location_query, 'appid': api_key, 'limit': 1}
            api_url = GEOCODING_API_URL
            logger.info(f"Attempting geocode via Query: {location_query}")

        geo_response = requests.get(api_url, params=geo_params)
        geo_response.raise_for_status() # Raise HTTP errors
        geo_data = geo_response.json()

        if geo_data:
            if isinstance(geo_data, list): # Response from city query
                if geo_data:
                    lat = geo_data[0].get('lat')
                    lon = geo_data[0].get('lon')
                    city_name = geo_data[0].get('name')
            elif isinstance(geo_data, dict): # Response from zip query
                lat = geo_data.get('lat')
                lon = geo_data.get('lon')
                city_name = geo_data.get('name') # OWM Zip API returns city name

        if lat is not None and lon is not None:
            logger.info(f"Geocoded '{location_query}' to City: {city_name}, Lat: {lat}, Lon: {lon}")
            # Construct canonical name
            if city_name:
                if location_query.isdigit(): # If original query was zip
                    canonical_location = f"{city_name}_{location_query}"
                else:
                    canonical_location = city_name
            else:
                 # Fallback if city name couldn't be determined
                 logger.warning(f"Could not determine city name for {location_query}, using original query.")
                 canonical_location = location_query
        else:
            logger.warning(f"Geocoding failed for query: {location_query}")
            return None, None, None

    except requests.exceptions.RequestException as e:
        logger.error(f"Geocoding API request failed for '{location_query}': {e}", exc_info=True)
        return None, None, None # Return None on API error
    except Exception as e:
        logger.error(f"Unexpected error during geocoding for '{location_query}': {e}", exc_info=True)
        return None, None, None # Return None on other errors

    return canonical_location, lat, lon

def get_cached_weather_data(location: str) -> Optional[Dict]:
    """Get weather data from DynamoDB cache using the canonical location name."""
    try:
        response = WEATHER_CACHE_TABLE.query(
            KeyConditionExpression="#loc = :loc",
            ExpressionAttributeNames={"#loc": "location"},  # placeholder #loc defined.
            ExpressionAttributeValues={
                ":loc": location
                },
            ScanIndexForward=False, #latest item first
            Limit=1
        )
        if response['Items']:
            cache_entry = response['Items'][0]
            cache_age = time.time() - float(cache_entry['timestamp'])
            if cache_age < WEATHER_CACHE_TTL:
                return json.loads(cache_entry['data'])
            else:
                logger.info(f"DynamoDB cache expired (age: {cache_age/3600:.1f}h)")
            return None
        
    except ClientError as e:
        logger.error(f"Error querying DynamoDB cache: {str(e)}", exc_info=True)
        return None

def cache_weather_data(location: str, weather_data: Dict) -> None:
    """Cache weather data with current timestamp using the canonical location name."""
    try:
        WEATHER_CACHE_TABLE.put_item(
            Item={
                'location': location, # Use the canonical location name
                'timestamp': int(time.time()),
                'data': json.dumps(weather_data)
            }
        )
        logger.info(f"Cached weather data for {location}") # Log canonical name
    except ClientError as e:
        logger.error(f"Error caching weather data for {location}: {str(e)}", exc_info=True)
        raise

def get_weather_data(location_query: str) -> Optional[Dict]:
    """Get 4-day hourly weather forecast data using canonical location and coordinates."""
    canonical_location, lat, lon = _get_canonical_location(location_query, WEATHER_API_KEY, COUNTRY_CODE)

    if not canonical_location or lat is None or lon is None:
        logger.error(f"Could not determine location/coordinates for query: {location_query}")
        return None

    try:
        # Try to get cached data using the canonical name first
        cached_data = get_cached_weather_data(canonical_location)
        if cached_data:
            logger.info(f"Using cached weather data for {canonical_location}")
            return cached_data

        # If no cached data, fetch from API using obtained coordinates
        logger.info(f"Fetching 4-day hourly weather data for {canonical_location} (Lat: {lat}, Lon: {lon})")

        weather_params = {
            'lat': lat,
            'lon': lon,
            'appid': WEATHER_API_KEY,
            'units': 'imperial',
            'cnt': HOURLY_FORECAST_COUNT
        }

        weather_response = requests.get(WEATHER_API_URL, params=weather_params)
        weather_response.raise_for_status()
        weather_data = weather_response.json()

        if weather_data and 'list' in weather_data:
            logger.info(f"Successfully fetched {len(weather_data['list'])} hourly forecast points for {canonical_location}.")
            # Add the canonical name and coordinates to the data before caching
            weather_data['canonical_location'] = canonical_location
            weather_data['query_lat'] = lat
            weather_data['query_lon'] = lon
            # Cache the freshly fetched data using the canonical name
            cache_weather_data(canonical_location, weather_data)
            return weather_data
        else:
            logger.error(f"Weather API response missing 'list' data for {canonical_location}. Response: {weather_data}")
            return None

    except requests.exceptions.RequestException as e:
        logger.error(f"Error fetching weather data for {canonical_location}: {str(e)}", exc_info=True)
        return None
    except Exception as e:
        logger.error(f"Unexpected error in get_weather_data for {canonical_location}: {str(e)}", exc_info=True)
        return None

def process_s3_event(event: Dict) -> Tuple[str, str]:
    """Process S3 event and return bucket and object key."""
    try:
        bucket_name = event['Records'][0]['s3']['bucket']['name']
        object_key = event['Records'][0]['s3']['object']['key']
        logger.info(f"Processing S3 event: bucket={bucket_name}, key={object_key}")
        return bucket_name, object_key
    except KeyError as e:
        logger.error(f"Invalid S3 event structure: {str(e)}", exc_info=True)
        raise ValueError(f"Invalid S3 event structure: {str(e)}")

def get_s3_csv_data(bucket_name: str, object_key: str) -> str:
    """Retrieve CSV data from S3."""
    try:
        logger.info(f"Retrieving CSV from S3: {bucket_name}/{object_key}")
        response = s3.get_object(Bucket=bucket_name, Key=object_key)
        content = response['Body'].read().decode('utf-8')
        logger.info(f"Retrieved CSV content length: {len(content)} characters")
        return content
    except s3.exceptions.NoSuchKey as e:
        logger.error(f"S3 object not found: {str(e)}", exc_info=True)
        raise ValueError(f"S3 object not found: {str(e)}")
    except Exception as e:
        logger.error(f"Error retrieving CSV data from S3: {str(e)}", exc_info=True)
        raise

def parse_csv_data(csv_content: str) -> Tuple[List[Dict], List[str], List[str]]:
    """Parse CSV data from S3."""
    try:
        # Remove BOM if present
        if csv_content.startswith('\ufeff'):
            csv_content = csv_content[1:]
            
        # Split content into lines and remove empty lines
        lines = [line.strip() for line in csv_content.split('\n') if line.strip()]
        
        if not lines:
            raise ValueError("CSV file is empty")
            
        # Parse cleaned_headers
        cleaned_headers = [h.strip() for h in lines[0].split(',')]
        logger.info(f"Parsed CSV headers: {cleaned_headers}")

        # Parse data rows
        data = []
        for line in lines[1:]:
            values = [v.strip() for v in line.split(',')]
            if len(values) == len(cleaned_headers):
                row = dict(zip(cleaned_headers, values))
                data.append(row)
        
        logger.info(f"Number of rows read from CSV: {len(data)}")
        if data:
            logger.info(f"Sample row: {json.dumps(data[0])}")
            
        return data, cleaned_headers
    except Exception as e:
        logger.error(f"Error parsing CSV data: {str(e)}", exc_info=True)
        raise

def process_sensor_data(sensor_data: List[Dict], cleaned_headers: List[str]) -> List[Dict]:
    """Process sensor data from CSV."""
    try:
        sensor_readings = []
        row_count = 0
        
        # Default sensor ID if not provided in the data
        default_sensor_id = os.environ.get('DEFAULT_EDGE_DEVICE')
        
        for row in sensor_data:
            row_count += 1
            try:
                # Convert values and clean up the reading
                reading = {
                    'sensor_id': row.get('sensor_id', default_sensor_id),  # Use sensor_id from CSV if available
                    'timestamp': row['timestamp'].strip(),
                    'voltage': float(row['moisture_v'].strip()),
                    'temp_f': float(row['temp_f'].strip()),
                    'moisture_status': row.get('status', '').strip()
                   # 'action': row.get('action', '').strip()
                }
                sensor_readings.append(reading)
            except (ValueError, KeyError) as e:
                logger.warning(f"Skipping invalid row {row_count}: {e}, row data: {json.dumps(row)}")
                continue
        
        logger.info(f"Successfully processed {len(sensor_readings)} sensor readings")
            
        return sensor_readings
    except Exception as e:
        logger.error(f"Error processing sensor data: {str(e)}", exc_info=True)
        raise

def analyze_sensor_trends(sensor_readings: List[Dict]) -> Dict:
    """Analyze trends in sensor readings."""
    if not sensor_readings:
        return {"error": "No sensor readings available"}
    
    voltages = [float(reading.get('voltage', 0)) for reading in sensor_readings if reading.get('voltage')]
    temperatures = [float(reading.get('temp_f', 0)) for reading in sensor_readings if reading.get('temp_f')]
    
    trends = {
        "voltage": {
            "min": min(voltages) if voltages else 0,
            "max": max(voltages) if voltages else 0,
            "avg": sum(voltages) / len(voltages) if voltages else 0,
            "trend": "increasing" if len(voltages) > 1 and voltages[-1] > voltages[0] else "decreasing"
        },
        "temperature": {
            "min": min(temperatures) if temperatures else 0,
            "max": max(temperatures) if temperatures else 0,
            "avg": sum(temperatures) / len(temperatures) if temperatures else 0,
            "trend": "increasing" if len(temperatures) > 1 and temperatures[-1] > temperatures[0] else "decreasing"
        }
    }
    
    logger.info(f"Sensor trends analyzed: {json.dumps(trends)}")
    return trends

# <<< NEW PREDICTION FUNCTIONS >>>

def estimate_hourly_et(
    temp_f: float,
    humidity: Optional[float] = None,
    wind_speed: Optional[float] = None,
    solar_rad: Optional[float] = None,
    latitude: Optional[float] = None,
    is_outdoors: bool = False # Flag to switch logic later
    ) -> float:
    """Estimate hourly evapotranspiration (ET) in equivalent voltage increase.

    Currently implements a simple calibrated model for indoor conditions.
    Future extension planned for outdoor conditions using a more complex model.

    Args:
        temp_f: Temperature in Fahrenheit.
        humidity: Relative humidity (%). (Used for outdoor)
        wind_speed: Wind speed (e.g., mph). (Used for outdoor)
        solar_rad: Solar radiation (e.g., W/m^2). (Used for outdoor)
        latitude: Latitude for calculations. (Used for outdoor)
        is_outdoors: Flag indicating if outdoor calculations should be used.

    Returns:
        Estimated voltage *increase* per hour due to ET (drying).
    """
    if is_outdoors:
        # Placeholder for future outdoor ET model (e.g., Hargreaves)
        # This would use temp_f, latitude, solar_rad (estimated if None), etc.
        # Example: return calculate_hargreaves_et_voltage_equivalent(...)
        logger.warning("Outdoor ET calculation not yet implemented, using indoor logic.")
        # Fallback to indoor logic for now if outdoor is requested but not implemented

    # --- Indoor ET Logic ---
    # Calculate temperature difference from the calibrated base
    temp_diff = temp_f - INDOOR_ET_BASE_TEMP_F

    # Calculate temperature-adjusted voltage drop
    # Ensure drop doesn't go below a minimum (e.g., zero or a very small value)
    # Add the base drop and the temperature-dependent adjustment
    et_voltage_increase = INDOOR_ET_BASE_VOLTAGE_DROP_PER_HOUR + max(0, temp_diff * INDOOR_ET_TEMP_SENSITIVITY)

    # Ensure a minimum non-negative value
    et_voltage_increase = max(0.0, et_voltage_increase)

    # logger.debug(f"Estimated ET voltage increase: {et_voltage_increase:.5f} V/hr at {temp_f:.1f}F")
    return et_voltage_increase

def predict_future_watering(current_voltage: float, forecast_data: Dict) -> List[Dict]:
    """Predict watering needs for the next 4 days based on forecast.

    Args:
        current_voltage: The most recent soil moisture sensor voltage.
        forecast_data: The 4-day hourly forecast dictionary from OpenWeatherMap.

    Returns:
        A list of dictionaries, each representing a scheduled watering event:
        [{'start_time_unix': int, 'start_time_local': str, 'duration_seconds': int, 'reason': str}, ...]
    """
    if not forecast_data or 'list' not in forecast_data:
        logger.warning("No forecast data available for prediction.")
        return []

    schedule = []
    predicted_voltage = float(current_voltage) # Ensure float
    hourly_forecasts = forecast_data['list']

    # Get timezone offset from forecast data (in seconds from UTC)
    tz_offset_seconds = forecast_data.get('city', {}).get('timezone', 0)
    local_tz = timezone(timedelta(seconds=tz_offset_seconds))
    logger.info(f"Using timezone offset: {tz_offset_seconds} seconds (Local TZ: {local_tz})")

    logger.info(f"Starting prediction with initial voltage: {predicted_voltage:.3f}")
    logger.info(f"Watering thresholds: Low={MOISTURE_LOW:.2f}V, High={MOISTURE_HIGH:.2f}V, Target={TARGET_VOLTAGE:.2f}V")

    for i, hour_forecast in enumerate(hourly_forecasts):
        forecast_time_unix = hour_forecast['dt']
        forecast_dt_utc = datetime.fromtimestamp(forecast_time_unix, tz=timezone.utc)
        forecast_dt_local = forecast_dt_utc.astimezone(local_tz)

        temp_f = hour_forecast.get('main', {}).get('temp', TEMP_THRESHOLD) # Default to threshold if missing
        humidity = hour_forecast.get('main', {}).get('humidity')
        wind_speed = hour_forecast.get('wind', {}).get('speed')
        # solar_rad = ... # Extract if available from API/chosen model

        # 1. Estimate water loss due to ET (Voltage Increases)
        et_voltage_increase = estimate_hourly_et(
            temp_f=temp_f,
            humidity=humidity,
            wind_speed=wind_speed,
            # solar_rad=... # Extract if available from API/chosen model
            latitude=ET_REFERENCE_LATITUDE,
            is_outdoors=False # Explicitly use indoor logic for now
        )
        previous_voltage = predicted_voltage
        predicted_voltage += et_voltage_increase
        # logger.debug(f"Hour {i+1} ({forecast_dt_local.isoformat()}): ET Increase: {et_voltage_increase:.5f}V. Voltage: {previous_voltage:.3f} -> {predicted_voltage:.3f}")

        # 2. Account for precipitation (reduces voltage / increases moisture)
        rain_mm = hour_forecast.get('rain', {}).get('1h', 0) # Rain in last hour
        if rain_mm > 0:
            # Convert rain (mm) to approximate voltage reduction
            # This is highly dependent on sensor calibration and soil type - NEEDS CALIBRATION
            voltage_reduction_per_mm = 0.05 # CALIBRATE THIS!
            rain_voltage_reduction = rain_mm * voltage_reduction_per_mm
            predicted_voltage -= rain_voltage_reduction
            # Ensure voltage doesn't go below the absolute minimum physically possible (e.g., 0 or slightly higher)
            predicted_voltage = max(predicted_voltage, 0.0) # Prevent negative voltage
            logger.info(f"Hour {i+1}: Rain detected ({rain_mm}mm). Reducing voltage by {rain_voltage_reduction:.3f}V. New voltage: {predicted_voltage:.3f}")


        # 3. Check if watering is needed (Voltage crossed HIGH threshold)
        if predicted_voltage > MOISTURE_HIGH:
            logger.info(f"Hour {i+1} ({forecast_dt_local.isoformat()}): Predicted voltage {predicted_voltage:.3f} > {MOISTURE_HIGH:.2f}V. Watering needed.")

            # Calculate duration needed to reach TARGET_VOLTAGE
            voltage_to_reduce = predicted_voltage - TARGET_VOLTAGE
            if VOLTAGE_DECREASE_PER_SECOND > 0:
                duration = int(voltage_to_reduce / VOLTAGE_DECREASE_PER_SECOND)
            else:
                duration = BASE_WATERING_DURATION # Fallback if calibration is zero

            # Adjust duration based on temperature
            temp_over_threshold = temp_f - TEMP_THRESHOLD
            reason_base = f"Predicted dry ({predicted_voltage:.3f}V > {MOISTURE_HIGH:.2f}V)"
            if temp_over_threshold > 0:
                # Apply temp factor *proportionally* to calculated duration?
                # Or just add it like before? Let's add for simplicity for now.
                additional_duration = int(temp_over_threshold * TEMP_WATERING_FACTOR)
                duration += additional_duration
                reason_base += f" and hot ({temp_f:.1f}F > {TEMP_THRESHOLD:.1f}F)."
            else:
                 reason_base += f" and cool ({temp_f:.1f}F <= {TEMP_THRESHOLD:.1f}F)."

            # Apply Min/Max duration limits
            duration = max(MIN_WATERING_DURATION, duration)
            duration = min(MAX_WATERING_DURATION, duration)

            # Simulate effect of watering
            voltage_change_from_watering = duration * VOLTAGE_DECREASE_PER_SECOND
            predicted_voltage -= voltage_change_from_watering

            # CRITICAL: Ensure voltage doesn't drop below the minimum desired level after watering
            predicted_voltage = max(predicted_voltage, MOISTURE_LOW)

            logger.info(f"Hour {i+1}: Scheduling watering for {duration}s. Estimated voltage after watering: {predicted_voltage:.3f}V (Target: {TARGET_VOLTAGE:.2f}V, Min: {MOISTURE_LOW:.2f}V)")

            schedule.append({
                'start_time_unix': forecast_time_unix,
                'start_time_local': forecast_dt_local.isoformat(), # Add local timestamp
                'duration_seconds': duration,
                'reason': reason_base
            })
        # else: logger.debug(f"Hour {i+1} ({forecast_dt_local.isoformat()}): Predicted voltage {predicted_voltage:.3f} <= {MOISTURE_HIGH:.2f}V. No watering needed.")

    logger.info(f"Prediction complete. Generated {len(schedule)} watering events.")
    return schedule

def store_predicted_schedule(canonical_location: str, predicted_schedule: List[Dict]) -> None:
    """Store the predicted watering schedule in DynamoDB using the canonical location."""
    if not predicted_schedule:
        logger.info("No watering events predicted, skipping storage.")
        return

    schedule_table_name = os.environ.get('SCHEDULES_DATA_TABLE', 'Schedules')
    schedules_table = dynamodb.Table(schedule_table_name)
                                         
    try:
        now = datetime.now()
        # Use canonical location in the schedule ID
        schedule_id = f"{canonical_location}_{now.strftime('%Y%m%d%H%M%S')}"
        timestamp_iso = now.isoformat()

        item_to_store = {
            'schedule_id': schedule_id,
            'location': canonical_location, # Store canonical location
            'generation_timestamp': timestamp_iso,
            'schedule_events': predicted_schedule,
            'ttl': int((now + timedelta(days=5)).timestamp())
        }

        schedules_table.put_item(Item=item_to_store)
        logger.info(f"Stored predicted schedule {schedule_id} to SCHEDULES_TABLE.")

    except ClientError as e:
        if e.response['Error']['Code'] == 'ValidationException':
             logger.error(f"DynamoDB Validation Error storing schedule: {e}. Item: {json.dumps(item_to_store, indent=2)}", exc_info=True)
        else:
            logger.error(f"Error storing predicted schedule to DynamoDB: {str(e)}", exc_info=True)
        # Decide if this error should halt the lambda - potentially raise
    except Exception as e:
        logger.error(f"Unexpected error storing predicted schedule: {str(e)}", exc_info=True)
        # Decide if this error should halt the lambda - potentially raise

# <<< END NEW PREDICTION FUNCTIONS >>>

class DecimalEncoder(json.JSONEncoder):
    """Custom JSON encoder for Decimal objects."""
    def default(self, obj):
        if isinstance(obj, Decimal):
            return str(obj)
        return super(DecimalEncoder, self).default(obj)

def store_processed_data(sensor_readings: List[Dict], weather_data: Optional[Dict], trends: Dict, predicted_schedule: List[Dict], canonical_location: Optional[str]) -> None:
    """Store processed data and the predicted schedule in S3."""
    try:
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        # Include canonical location in filename for clarity
        loc_part = canonical_location.replace(" ", "_").replace(",", "") if canonical_location else "unknown_location"
        file_key = f"processed_data_{loc_part}_{timestamp}.json"

        latest_reading = sensor_readings[-1] if sensor_readings else None

        data = {
            "processed_timestamp": datetime.now().isoformat(),
            "location_query": LOCATION, # Original query from env var
            "canonical_location": canonical_location, # Resolved location name
            "latest_reading_timestamp": latest_reading.get('timestamp') if latest_reading else None,
            "latest_voltage": float(latest_reading.get('voltage')) if latest_reading else None,
            "latest_temp_f": float(latest_reading.get('temp_f')) if latest_reading else None,
            "sensor_readings_count": len(sensor_readings),
            "trends": trends,
            "predicted_schedule": predicted_schedule
        }

        s3.put_object(
            Bucket=PROCESSED_DATA_BUCKET,
            Key=file_key,
            Body=json.dumps(data, cls=DecimalEncoder, indent=2),
            ContentType="application/json"
        )

        logger.info(f"Stored processed data and prediction in S3: {file_key}")
    except Exception as e:
        logger.error(f"Error storing processed data: {str(e)}", exc_info=True)
        # Decide whether to raise based on severity

def lambda_handler(event: Dict, context: Dict) -> Dict:
    """Main Lambda function handler."""
    global LOCATION # Allow modification if needed, though typically set by env
    try:
        logger.info("Lambda function started")

        # Validate environment variables
        validate_environment()
        # Get the raw location query from environment
        location_query = os.environ.get('LOCATION')
        if not location_query:
             raise ValueError("LOCATION environment variable must be set.")

        # --- Get Canonical Location Early --- (New)
        canonical_location, _, _ = _get_canonical_location(location_query, WEATHER_API_KEY, COUNTRY_CODE)
        if not canonical_location:
            logger.error(f"Failed to resolve location for query '{location_query}'. Aborting.")
            return {
                'statusCode': 400,
                'body': json.dumps({'message': f"Failed to resolve location: {location_query}"})
            }
        logger.info(f"Using canonical location: {canonical_location}")
        # Update global LOCATION if you need other functions to see the canonical name?
        # Or pass canonical_location explicitly where needed.
        # Let's pass it explicitly for clarity.

        # Process S3 event
        bucket_name, object_key = process_s3_event(event)

        # Get and process CSV data
        csv_content = get_s3_csv_data(bucket_name, object_key)
        sensor_data, cleaned_headers = parse_csv_data(csv_content)

        # Process all sensor readings
        sensor_readings = process_sensor_data(sensor_data, cleaned_headers)

        latest_reading = None
        current_voltage = None

        if sensor_readings:
            # Store all readings in DynamoDB using batch writes
            store_sensor_readings(sensor_readings)
            # Get the latest sensor reading for the prediction start point
            latest_reading = sensor_readings[-1]
            current_voltage = float(latest_reading['voltage'])
            logger.info(f"Using latest sensor reading for prediction: voltage={current_voltage:.3f}V")
        else:
            logger.warning("No valid sensor readings found after processing CSV. Attempting prediction with default voltage.")
            # Use a default starting voltage - assume it's near the dry threshold
            current_voltage = MOISTURE_HIGH
            # Skip storing empty sensor readings
            # Decide if we should proceed without readings, maybe just store forecast?
            # For now, let's attempt prediction based on default.

        # Ensure we have a voltage to proceed (either from sensor or default)
        if current_voltage is None:
             logger.error("Critical error: Could not determine a starting voltage for prediction.")
             return {
                 'statusCode': 500,
                 'body': json.dumps({'message': 'Cannot proceed with prediction without a starting voltage.'})
             }

        # Get 4-day weather forecast using the original query (get_weather_data handles internal geocoding/caching)
        weather_forecast = get_weather_data(location_query)

        if not weather_forecast:
            # Handle case where weather data is unavailable
            logger.error(f"Failed to retrieve weather forecast for {canonical_location}, cannot generate prediction.")
            trends = analyze_sensor_trends(sensor_readings)
            # Pass canonical_location to store_processed_data
            store_processed_data(sensor_readings, None, trends, [], canonical_location)
            return {
                'statusCode': 503, # Service Unavailable (weather API)
                'body': json.dumps({'message': f'Weather service unavailable for {canonical_location}, processed sensor data only.'})
            }

        # Analyze trends
        trends = analyze_sensor_trends(sensor_readings)

        # --- Predictive Scheduling ---
        # Pass the actual weather forecast data to the prediction function
        predicted_schedule = predict_future_watering(current_voltage, weather_forecast)

        # Store the generated schedule in the Schedules table using canonical_location
        store_predicted_schedule(canonical_location, predicted_schedule)

        # Store processed data including the PREDICTED schedule in S3, using canonical_location
        store_processed_data(sensor_readings, weather_forecast, trends, predicted_schedule, canonical_location)

        logger.info(f"Lambda function completed successfully for {canonical_location}. Processed {len(sensor_readings)} readings. Predicted {len(predicted_schedule)} watering events.")

        # Return success, include prediction summary
        return {
            'statusCode': 200,
            'body': json.dumps({
                'message': f'Successfully processed sensor data and generated watering prediction for {canonical_location}.',
                'location_processed': canonical_location,
                'readings_processed': len(sensor_readings),
                'watering_events_predicted': len(predicted_schedule),
                'schedule_preview': predicted_schedule[:3] # Show first few events
            }, cls=DecimalEncoder)
        }
    except ValueError as e:
        logger.error(f"Value error: {str(e)}", exc_info=True)
        return {'statusCode': 400, 'body': json.dumps({'error': str(e)})}
    except Exception as e:
        logger.error(f"Error in Lambda handler: {str(e)}", exc_info=True)
        return {'statusCode': 500, 'body': json.dumps({'error': str(e)})}
