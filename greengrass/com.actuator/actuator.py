"""Runs the watering plan on the Raspberry Pi.

The cloud makes the plan. This component keeps the latest one, up to 96 hours of it, in one
small file and follows it by the Pi's own clock. Watering starts and stops on time without
internet, and between events the component only sleeps.

While AWS is out of reach the plan can't be corrected, so the Pi then checks its own soil
reading before each watering, and skips it if the soil is wet.
"""
import csv
import json
import logging
import os
import signal
import sys
import threading
import time

logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')
logger = logging.getLogger()

ACTUATOR_ID = os.environ.get('ACTUATOR_ID', 'sprinkler')
SCHEDULE_TOPIC = 'sprinkler/schedule'  # The plan, from the dispatcher
CONTROL_TOPIC = 'sprinkler/control'    # Manual on or off, from the API
STATE_TOPIC = 'sprinkler/state'        # What the sprinkler really did, for the cloud
PLAN_FILE = os.environ.get('PLAN_FILE', 'plan.json')
SOIL_FILE = '/tmp/gg/sensor_data/sensor_data.csv'  # The latest reading, from com.unified_sensor
SPRINKLER_PIN = 14

PLAN_SECONDS = 96 * 3600   # Keep no more than this much of a plan
MAX_WATERING = 900         # Never water for longer than this at a time
LATE_LIMIT = 1500          # Skip an event that is later than this, such as after a power cut
SOIL_MAX_AGE = 600         # Don't trust a soil reading that is older than this
# The dispatcher sends the plan on a timer. If nothing has arrived for this long, the Pi counts
# itself as disconnected. Keep it a little longer than the timer.
OFFLINE_AFTER = int(os.environ.get('OFFLINE_AFTER', '1800'))
LONGEST_SLEEP = 60         # Look at the clock again at least this often
EMPTY_PLAN = {'generation_timestamp': '', 'schedule_events': [], 'last_start': 0}


def read_soil():
    """The Pi's own latest reading, or None if there isn't a fresh one."""
    try:
        if time.time() - os.path.getmtime(SOIL_FILE) > SOIL_MAX_AGE:
            return None
        with open(SOIL_FILE, newline='') as f:
            latest = list(csv.DictReader(f))[-1]
        return {'voltage': float(latest['moisture_v']), 'temp_f': float(latest['temp_f']), 'status': latest['status']}
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        return None


class Sprinkler:
    """Decides when the valve opens and closes. `valve` needs on() and off()."""

    def __init__(self, valve, report):
        self.valve = valve
        self.report = report
        self.lock = threading.Lock()
        self.changed = threading.Event()
        self.off_at = None  # On the monotonic clock, so that a clock correction can't extend it
        self.heard_at = None  # When the last message arrived from AWS
        self.plan = self._load()

    # --- Messages from the cloud ---

    def receive(self, topic, payload):
        self.heard_at = time.monotonic()
        try:
            message = json.loads(payload)
            if message['actuator_id'] != ACTUATOR_ID:
                return
            with self.lock:
                if topic == SCHEDULE_TOPIC:
                    self._keep_plan(message)
                else:
                    self._obey(message['state'], message.get('reason', 'Manual command'))
        except (ValueError, KeyError, TypeError, AttributeError):
            logger.exception(f'Ignored a message on {topic} that I could not read')
        self.changed.set()

    def _connected(self):
        return self.heard_at is not None and time.monotonic() - self.heard_at <= OFFLINE_AFTER

    def _keep_plan(self, message):
        made = message['generation_timestamp']
        if made <= self.plan['generation_timestamp']:
            return  # Already stored, or older than the stored one
        limit = time.time() + PLAN_SECONDS
        events = [{
            'start_time_unix': int(event['start_time_unix']),
            'duration_seconds': int(event['duration_seconds']),
            'reason': str(event.get('reason', 'Scheduled event')),
        } for event in message['schedule_events']]
        events = sorted((e for e in events if e['start_time_unix'] <= limit), key=lambda e: e['start_time_unix'])
        self._save({**self.plan, 'generation_timestamp': made, 'schedule_events': events})
        logger.info(f'Stored the plan made at {made}, with {len(events)} watering events')

    def _obey(self, state, reason):
        status = state['status'].upper()
        if status == 'OFF':
            self._off()
        elif status == 'ON':
            self._on(int(state['duration']), reason)

    # --- The plan file ---

    def _load(self):
        try:
            with open(PLAN_FILE) as f:
                return {**EMPTY_PLAN, **json.load(f)}
        except FileNotFoundError:
            logger.info('No stored plan yet')
        except (OSError, ValueError, TypeError):
            logger.exception('Could not read the stored plan')
        return dict(EMPTY_PLAN)

    def _save(self, plan):
        self.plan = plan  # First, so that a full or broken card doesn't stop the watering
        try:
            with open(f'{PLAN_FILE}.tmp', 'w') as f:
                json.dump(plan, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(f'{PLAN_FILE}.tmp', PLAN_FILE)
        except OSError:
            logger.exception('Could not store the plan')

    # --- The valve ---

    def tick(self):
        """Do whatever is due, and return how many seconds to sleep."""
        with self.lock:
            if self.off_at is not None:
                left = self.off_at - time.monotonic()
                if left > 0:
                    return min(left, LONGEST_SLEEP)
                self._off()
            now = time.time()
            for event in self.plan['schedule_events']:
                start = event['start_time_unix']
                if start > now:
                    return min(start - now, LONGEST_SLEEP)
                if start > self.plan['last_start'] and now - start <= LATE_LIMIT:
                    # Remember it first, so that a restart can't water twice.
                    self._save({**self.plan, 'last_start': start})
                    soil = read_soil()
                    if soil and soil['status'] == 'wet' and not self._connected():
                        logger.info('Skipped a watering: no connection, and the soil is wet')
                        self._tell_cloud('OFF', 0, skipped_event_time_unix=start, soil=soil)
                    else:
                        self._on(event['duration_seconds'], event['reason'])
                    return 0
            return LONGEST_SLEEP

    def _on(self, duration, reason):
        duration = min(duration, MAX_WATERING)
        if duration <= 0:
            return
        self.off_at = time.monotonic() + duration
        self.valve.on()
        logger.info(f'Sprinkler on for {duration} seconds: {reason}')
        self._tell_cloud('ON', duration, last_on_reason=reason,
                         last_triggered_event_time_unix=self.plan['last_start'],
                         expected_end_time_unix=int(time.time()) + duration, soil=read_soil())

    def _off(self):
        self.off_at = None
        self.valve.off()
        logger.info('Sprinkler off')
        self._tell_cloud('OFF', 0)

    def _tell_cloud(self, status, duration, **details):
        try:
            self.report({'actuator_id': ACTUATOR_ID, 'state': {'status': status, 'duration': duration}, **details})
        except Exception:
            logger.exception('Could not report to the cloud')  # Watering matters more than the report

    def run(self):
        with self.lock:
            self._off()  # A restart may have cut a watering short, so say so
        while True:
            self.changed.wait(self.tick())
            self.changed.clear()


def listen(ipc, sprinkler):
    """Subscribe to the cloud's messages. Keep trying, because the Pi may start without internet."""
    def on_event(event):
        sprinkler.receive(event.message.topic_name, event.message.payload)

    def on_error(error):
        logger.error(f'Message stream error: {error}')
        return False  # Keep listening

    for topic in (SCHEDULE_TOPIC, CONTROL_TOPIC):
        while True:
            try:
                ipc.subscribe_to_iot_core(topic_name=topic, qos='1', on_stream_event=on_event,
                                          on_stream_error=on_error, on_stream_closed=lambda: None)
                logger.info(f'Listening on {topic}')
                break
            except Exception as error:
                logger.warning(f'Could not subscribe to {topic}, trying again in a minute: {error}')
                time.sleep(60)


def main():
    # Only the Pi has these libraries, so they're loaded here and the tests can run anywhere.
    import awsiot.greengrasscoreipc.clientv2 as clientV2
    from gpiozero import Device, LED
    from gpiozero.pins.lgpio import LGPIOFactory

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    Device.pin_factory = LGPIOFactory()
    valve = LED(SPRINKLER_PIN)  # Starts off
    ipc = clientV2.GreengrassCoreIPCClientV2()

    def report(state):
        # In the background: Greengrass queues it while offline, and the valve never waits for it.
        ipc.publish_to_iot_core_async(topic_name=STATE_TOPIC, qos='1', payload=json.dumps(state))

    sprinkler = Sprinkler(valve, report)
    threading.Thread(target=listen, args=(ipc, sprinkler), daemon=True).start()
    try:
        sprinkler.run()
    finally:
        valve.off()


if __name__ == '__main__':
    main()
