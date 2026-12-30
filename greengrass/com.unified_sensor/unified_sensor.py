"""
AWS Greengrass Unified Sensor Component - 1.1.0
======================================

Collects temperature (DS18B20) and moisture (MCP3008) data, stores locally,
and uploads to S3 at configured intervals.

Features:
- Atomic file operations (no data corruption)
- Configurable JSON/CSV output formats
- Resilient error handling
- Minimal but informative logging
"""

import json
import csv
import time
import os
import logging
from datetime import datetime, timedelta
import boto3
from w1thermsensor import W1ThermSensor, Unit
import spidev

# Configure concise logging
logging.basicConfig(
    level=logging.DEBUG,
    format='%(asctime)s [%(levelname)s] %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)
logger = logging.getLogger()

class UnifiedSensor:
    """Main sensor collection and upload class"""
    
    def __init__(self):
        """Initialize sensors and configuration"""
        self.s3 = boto3.client('s3')
        self.bucket = os.getenv('S3_BUCKET', 'mypi-code')
        self.data_format = os.getenv('DATA_FORMAT', 'csv').lower()
        self.upload_interval = timedelta(
            minutes=int(os.getenv('UPLOAD_INTERVAL_MINUTES', '30'))
        )
        
        # Data storage setup
        self.data_dir = "/tmp/gg/sensor_data"
        os.makedirs(self.data_dir, exist_ok=True)
        self.data_file = os.path.join(self.data_dir, 'sensor_data')
        
        # Sensor initialization
        self.temp_sensor = self._init_temp_sensor()
        self.spi = self._init_moisture_sensor()
        self.last_upload = datetime.utcnow()
        
        logger.info("Sensor component initialized")

    def _init_temp_sensor(self):
        """Initialize DS18B20 temperature sensor"""
        try:
            sensors = W1ThermSensor.get_available_sensors()
            if sensors:
                logger.info(f"Temp sensor found: {sensors[0].id}")
                return sensors[0]
        except Exception as e:
            logger.error(f"Temp sensor init failed: {str(e)}")
        return None

    def _init_moisture_sensor(self):
        """Initialize MCP3008 moisture sensor via SPI"""
        try:
            spi = spidev.SpiDev()
            spi.open(0, 0)  # Bus 0, CE0
            spi.max_speed_hz = 1350000
            logger.info("Moisture sensor initialized")
            return spi
        except Exception as e:
            logger.error(f"Moisture sensor init failed: {str(e)}")
            return None

    def _read_temperature(self):
        """Read temperature in Celsius and Fahrenheit"""
        if not self.temp_sensor:
            return None
        try:
            return {
                'c': self.temp_sensor.get_temperature(),
                'f': self.temp_sensor.get_temperature(Unit.DEGREES_F)
            }
        except Exception as e:
            logger.error(f"Temp read error: {str(e)}")
            return None

    def _read_moisture(self):
        """Read soil moisture via ADC"""
        if not self.spi:
            return None
        try:
            adc = self.spi.xfer2([1, (8 + 0) << 4, 0])
            value = ((adc[1] & 3) << 8) + adc[2]
            voltage = (value * 3.3) / 1023
            return {
                'voltage': voltage,
                'status': 'dry' if voltage > 1.55 else 'wet'
            }
        except Exception as e:
            logger.error(f"Moisture read error: {str(e)}")
            return None

    def _store_data(self, data):
        """Store data in configured format (JSON/CSV)"""
        temp_path = f"{self.data_file}.tmp"
        
        try:
            with open(temp_path, 'a') as f:
                if self.data_format == 'json':
                    f.write(json.dumps(data) + '\n')
                else:  # CSV
                    writer = csv.writer(f)
                    if os.stat(temp_path).st_size == 0:  # Write header
                        writer.writerow(['timestamp', 'temp_c', 'temp_f', 'moisture_v', 'status'])
                    writer.writerow([
                        data['timestamp'],
                        data['temperature']['c'],
                        data['temperature']['f'],
                        data['moisture']['voltage'],
                        data['moisture']['status']
                    ])
            
            # Atomic operation ensures data integrity
            os.replace(temp_path, f"{self.data_file}.{self.data_format}")
            return True
            
        except Exception as e:
            logger.error(f"Data storage failed: {str(e)}")
            if os.path.exists(temp_path):
                os.remove(temp_path)
            return False

    def _upload_data(self):
        """Upload collected data to S3"""
        source_path = f"{self.data_file}.{self.data_format}"
        if not os.path.exists(source_path):
            return False

        s3_key = f"readings/{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}.{self.data_format}"
        
        try:
            with open(source_path, 'rb') as f:
                self.s3.put_object(
                    Bucket=self.bucket,
                    Key=s3_key,
                    Body=f
                )
            os.remove(source_path)
            self.last_upload = datetime.utcnow()
            logger.info(f"Uploaded {s3_key}")
            return True

        except Exception as e:
            logger.error(f"Upload failed: {str(e)}")
            if os.path.exists(source_path):
                logger.error(f"Upload failed, file still exists {source_path}")
            return False

    def run(self):
        """Main execution loop"""
        logger.info("Starting sensor collection")
        
        while True:
            try:
                # Collect sensor data
                timestamp = datetime.utcnow().isoformat() + 'Z'
                data = {
                    'timestamp': timestamp,
                    'temperature': self._read_temperature(),
                    'moisture': self._read_moisture()
                }
                
                # Only store valid readings
                if data['temperature'] and data['moisture']:
                    if self._store_data(data):
                        logger.debug(f"Stored: {data['timestamp']}")
                    
                    # Upload at configured intervals
                    if datetime.utcnow() - self.last_upload >= self.upload_interval:
                        if self._upload_data():
                            logger.info(f"Upload cycle completed")
                        else:
                            logger.warning("Upload attempt failed")
                
            except Exception as e:
                logger.error(f"Collection cycle error: {str(e)}")
            
            time.sleep(180)  # Check every 3mins

if __name__ == "__main__":
    sensor = UnifiedSensor()
    sensor.run()