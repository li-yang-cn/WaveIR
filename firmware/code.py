"""XIAO nRF52840 touchless IR flush controller v3.
D0 -> 330 ohm -> IR transmitter DAT (3.3V); APDS9960 SDA D4 SCL D5 INT D2.
D1 stays LOW (PhotoMOS retired). D3 receiver optional, not used at runtime.
USB functional firmware; battery endurance has NOT been validated.
"""
import time
import os
import alarm
import board
import busio
import digitalio
import memorymap
import json
import array
import pulseio
import gc
import struct
import microcontroller
import supervisor
import flush_log
from calibration import Calibration, FAR_OFFSET, MAX_BASELINE, MAX_RISE, NEAR_OFFSET

COOLDOWN_SECONDS = 60
CLEAR_LOG_SECONDS = 10
APDS_ENABLE = 0x80
APDS_PROXIMITY = 0x0D  # PON | PEN | WEN
APDS_PROXIMITY_INTERRUPT = 0x20  # ENABLE.PIEN / STATUS.PINT
APDS_CLEAR_PROXIMITY = 0xE5
APDS_PROXIMITY_SATURATED = 0x40
WAKE_MODE = os.getenv('FLUSH_INT_WAKE')
INT_WAKE_ENABLED = WAKE_MODE in ('1', 'deep')
SLEEP_CONTEXT = '<3sBBI'
SLEEP_CONTEXT_SIZE = struct.calcsize(SLEEP_CONTEXT)
SLEEP_MAGIC = b'FL4'


def take_sleep_context():
    wake = alarm.wake_alarm
    pin_wake = isinstance(wake, alarm.pin.PinAlarm) and wake.pin == board.D2
    if not pin_wake and not isinstance(wake, alarm.time.TimeAlarm):
        return None
    marker, original, baseline, count = struct.unpack(SLEEP_CONTEXT, alarm.sleep_memory[:SLEEP_CONTEXT_SIZE])
    alarm.sleep_memory[:len(SLEEP_MAGIC)] = b'\0\0\0'
    if marker == SLEEP_MAGIC and original <= baseline <= min(original + MAX_RISE, MAX_BASELINE):
        return pin_wake, original, baseline, count
    return None


deep_enabled = WAKE_MODE == 'deep' and len(alarm.sleep_memory) >= SLEEP_CONTEXT_SIZE
resume = take_sleep_context() if deep_enabled else None
if resume is None:
    flush_log.record('BOOT', 'cpu=%s run=%s' % (microcontroller.cpu.reset_reason, supervisor.runtime.run_reason))

output = digitalio.DigitalInOut(board.D1)
output.switch_to_output(value=False)
# Preserve the validated waveform and transmission settings.
with open('learned-flush.json') as source:
    ir_data = json.load(source)
raw = ir_data['durations_us']
if len(raw) != 69 or any(value <= 0 or value >= 65535 for value in raw):
    raise ValueError('Invalid learned IR waveform; no transmission enabled')
wave = array.array('H', raw)
tx = pulseio.PulseOut(board.D0, frequency=38000, duty_cycle=21845)
# XIAO D0=P0.02, high drive. External 330 ohm: toilet-tested 2026-11-10.
cnf = memorymap.AddressRange(start=0x50000708, length=4)
cfg = int.from_bytes(bytes(cnf[:]), 'little')
cnf[:] = ((cfg & ~(7 << 8)) | (3 << 8)).to_bytes(4, 'little')
if (int.from_bytes(bytes(cnf[:]), 'little') >> 8) & 7 != 3:
    tx.deinit()
    raise ValueError('D0 drive configuration failed')

# Hardware watchdog stays off during CircuitPython USB editing.
def send_ir():
    # Stop proximity IR illumination before replay; resume after cooldown.
    transact(APDS_ENABLE, 0)
    try:
        tx.send(wave)
    except BaseException as exc:
        tx.deinit()
        output.value = False
        light(r=True)
        raise ValueError('IR transmit failed; reboot required: ' + repr(exc))

leds = []
for names in (('LED_RED', 'RED'), ('LED_GREEN', 'GREEN'), ('LED_BLUE', 'BLUE')):
    pin = None
    for name in names:
        if hasattr(board, name):
            pin = getattr(board, name)
            break
    if pin is None:
        raise RuntimeError('RGB pin not found: ' + str(names))
    led = digitalio.DigitalInOut(pin)
    led.switch_to_output(value=True)  # active-low
    leds.append(led)

def light(r=False, g=False, b=False):
    for pin, on in zip(leds, (r, g, b)):
        pin.value = not on

i2c = busio.I2C(board.SCL, board.SDA, frequency=100000)
def transact(reg, value=None, *, command=False):
    deadline = time.monotonic() + 0.2
    while not i2c.try_lock():
        if time.monotonic() > deadline:
            raise OSError('I2C lock timeout')
        time.sleep(0.001)
    try:
        if command:
            # Interrupt commands consist of a register address with no data byte.
            i2c.writeto(0x39, bytes((reg,)))
        elif value is None:
            data = bytearray(1)
            i2c.writeto_then_readfrom(0x39, bytes((reg,)), data)
            return data[0]
        else:
            i2c.writeto(0x39, bytes((reg, value)))
    finally:
        i2c.unlock()

def initialize():
    ident = transact(0x92)
    print('Sensor ID=0x%02X' % ident)
    if ident not in (0xAB, 0xA8, 0x9C):
        raise OSError('Unexpected sensor ID')
    for reg, value in ((APDS_ENABLE,0), (0x83,0xEE), (0x8D,0), (0x8E,0x87),
                       (0x8F,0x80), (0x90,1), (0xAB,0), (APDS_ENABLE,APDS_PROXIMITY)):
        transact(reg, value)
    light(b=True)
    print('CALIBRATE: keep hands away for 3 seconds')
    time.sleep(1)
    readings = []
    deadline = time.monotonic() + 5
    while len(readings) < 40:
        if time.monotonic() > deadline:
            raise OSError('No valid proximity samples')
        time.sleep(0.05)
        status = transact(0x93)
        if status & 0x40:
            raise OSError('Sensor saturated during calibration')
        if status & 2:
            readings.append(transact(0x9C))
    baseline = sum(readings) // len(readings)
    if baseline > MAX_BASELINE:
        raise OSError('Calibration obstructed')
    print('CALIBRATED baseline=%d near=%d far=%d' % (baseline,baseline + NEAR_OFFSET, baseline + FAR_OFFSET))
    return baseline + NEAR_OFFSET, baseline + FAR_OFFSET

def interrupt_fallback(detail):
    print('INT FALLBACK: using proximity polling |', detail)
    flush_log.record('INT_FALLBACK', detail)

def configure_wake_pin(near):
    # Use a real proximity conversion to verify both levels on the INT wire.
    transact(0x8C, 0)  # PPERS: interrupt on every proximity sample for the test.
    with digitalio.DigitalInOut(board.D2) as pin:
        pin.switch_to_input(pull=digitalio.Pull.UP)
        transact(APDS_CLEAR_PROXIMITY, command=True)
        idle_high = pin.value
        transact(APDS_ENABLE, APDS_PROXIMITY | APDS_PROXIMITY_INTERRUPT)
        deadline = time.monotonic() + 0.15
        while pin.value and time.monotonic() < deadline:
            time.sleep(0.01)
        asserted_low = not pin.value
        transact(APDS_ENABLE, APDS_PROXIMITY)
        transact(APDS_CLEAR_PROXIMITY, command=True)
        released_high = pin.value
    if not (idle_high and asserted_low and released_high):
        interrupt_fallback('D2 self-test failed')
        return None

    transact(0x89, 0)  # PILT: only the upper threshold can trigger INT.
    transact(0x8B, near - 1)  # PIHT is exclusive; Python uses proximity >= near.
    transact(0x8C, 0x30 if deep_enabled else 0x10)  # PPERS: 3 samples in deep mode, 1 in light mode.
    return alarm.pin.PinAlarm(board.D2, value=False, pull=True)

count = 0
unlock = time.monotonic() + COOLDOWN_SECONDS
next_heartbeat = time.monotonic() + flush_log.INTERVAL
next_sensor_error = 0
next_clear_log = 0
logged_calibration = logged_ready = False
state = 'INIT'
print('TOUCHLESS IR v3 | TX D0 38kHz | INT mode=%s | cooldown 60s | D1 disabled' % WAKE_MODE)
if resume is None:
    print('BOOT LOCK: clear sensor; wait 60 seconds before first gesture')
while True:
    try:
        state = 'INIT'
        pending_flush = False
        if resume is None:
            near, far = initialize()
            calibration = Calibration(near - NEAR_OFFSET)
            if not logged_calibration:
                flush_log.record('CALIBRATED', 'baseline=%d near=%d far=%d' % (calibration.baseline, near, far))
                logged_calibration = True
            wake_pin = configure_wake_pin(near) if INT_WAKE_ENABLED else None
            state = 'CLEAR'
        else:
            pin_wake, original, baseline, count = resume
            resume = None
            # Read the latched interrupt before clearing it. APDS stays powered during sleep.
            status = transact(0x93)
            transact(APDS_ENABLE, APDS_PROXIMITY)
            transact(APDS_CLEAR_PROXIMITY, command=True)
            calibration = Calibration(original)
            calibration.baseline = baseline
            near, far = baseline + NEAR_OFFSET, baseline + FAR_OFFSET
            wake_pin = alarm.pin.PinAlarm(board.D2, value=False, pull=True)
            unlock = time.monotonic()
            logged_ready = True
            state = 'CLEAR'
            pending_flush = bool(pin_wake and status & APDS_PROXIMITY_INTERRUPT
                                 and not status & APDS_PROXIMITY_SATURATED)
            if pin_wake and not status & APDS_PROXIMITY_INTERRUPT:
                interrupt_fallback('D2 deep wake without an APDS proximity interrupt')
                wake_pin = None
            if not pin_wake:
                next_heartbeat = unlock
            print('DEEP WAKE:', 'D2' if pin_wake else 'timer', 'near=%d far=%d' % (near, far))
        was_far = False
        since = clear_since = last_log = flash_until = 0
        invalid_since = None
        blocked_since = None
        if time.monotonic() < unlock:
            transact(APDS_ENABLE, 0)
        while True:
            now = time.monotonic()
            if pending_flush:
                pending_flush = False
                count += 1
                # Lock before transmitting. Timed sleep only resumes from READY.
                state, unlock = 'LOCKED', now + COOLDOWN_SECONDS
                flush_log.record('IR_START', 'count=%d' % count)
                send_ir()
                unlock = time.monotonic() + COOLDOWN_SECONDS
                flash_until = time.monotonic() + 0.6
                print('IR_SENT #%d | one learned burst, 38kHz | cooldown 60s | flush unconfirmed' % count)
                flush_log.record('IR_SENT', 'count=%d' % count)
                continue
            # No sampling or sensor IR emission during the lock period.
            if now < unlock:
                state, was_far = 'LOCKED', False
                if now < flash_until:
                    light(g=int(now*10)%2 == 0)
                else:
                    phase = now % 5
                    light(b=phase < 0.08 or 0.20 <= phase < 0.28)
                if now-last_log >= 5:
                    print('LOCKED remaining_s=%d sent=%d' % (int(unlock-now)+1,count))
                    last_log = now
                time.sleep(0.05)
                continue
            if state == 'LOCKED':
                transact(APDS_ENABLE, APDS_PROXIMITY)
                time.sleep(0.1)
                state, was_far = 'CLEAR', False
                print('UNLOCKED: clear sensor before next gesture')
            waiting_for_int = (state == 'READY' and wake_pin is not None
                               and calibration.since is None and now < next_heartbeat)
            if waiting_for_int:
                light()
                transact(APDS_CLEAR_PROXIMITY, command=True)
                transact(APDS_ENABLE, APDS_PROXIMITY | APDS_PROXIMITY_INTERRUPT)
                timer = alarm.time.TimeAlarm(monotonic_time=next_heartbeat)
                if deep_enabled:
                    alarm.sleep_memory[:SLEEP_CONTEXT_SIZE] = struct.pack(
                        SLEEP_CONTEXT, SLEEP_MAGIC, calibration.original, calibration.baseline, count)
                    try:
                        alarm.exit_and_deep_sleep_until_alarms(wake_pin, timer)
                    except (NotImplementedError, ValueError, RuntimeError) as exc:
                        alarm.sleep_memory[:len(SLEEP_MAGIC)] = b'\0\0\0'
                        deep_enabled = False
                        transact(0x8C, 0x10)
                        print('DEEP SLEEP FALLBACK: using light sleep |', repr(exc))
                        flush_log.record('DEEP_FALLBACK', repr(exc))
                wake_cause = alarm.light_sleep_until_alarms(wake_pin, timer)
            else:
                time.sleep(0.05)
            now = time.monotonic()
            status = transact(0x93)
            if waiting_for_int:
                transact(APDS_ENABLE, APDS_PROXIMITY)
                transact(APDS_CLEAR_PROXIMITY, command=True)
                if wake_cause is wake_pin and not status & APDS_PROXIMITY_INTERRUPT:
                    interrupt_fallback('D2 woke without an APDS proximity interrupt')
                    wake_pin = None
            if not status & 2:
                calibration.reset_window()
                if invalid_since is None:
                    invalid_since = now
                state, was_far = 'CLEAR', False
                blocked_since = None
                light()
                if now-invalid_since > 2:
                    raise OSError('Sensor data stalled')
                continue
            invalid_since = None
            proximity = transact(0x9C)
            if now >= next_heartbeat:
                flush_log.record('STATUS', 'state=%s prox=%d near=%d far=%d status=0x%02X count=%d free=%d' %
                                 (state, proximity, near, far, status, count, gc.mem_free()))
                next_heartbeat = now + flush_log.INTERVAL
            if status & APDS_PROXIMITY_SATURATED:
                calibration.reset_window()
                state, was_far = 'CLEAR', False
                blocked_since = None
                light(r=True)
                continue
            if now-last_log >= 0.5:
                print('prox=%d state=%s count=%d' % (proximity,state,count))
                last_log = now
            is_far = proximity <= far
            if is_far and not was_far:
                clear_since = now
            was_far = is_far
            # Absolute unlock time survives transient invalid samples.
            if now < unlock:
                state = 'LOCKED'
            elif state == 'LOCKED':
                state, was_far = 'CLEAR', False
                print('UNLOCKED')
            elif state == 'CLEAR':
                if is_far and now-clear_since >= 0.5:
                    state = 'READY'
                    print('ARMED: bring hand close for ~0.5s, then withdraw')
                    if not logged_ready:
                        flush_log.record('READY', 'prox=%d far=%d' % (proximity, far))
                        logged_ready = True
            elif state == 'READY':
                if proximity >= near:
                    state, since = 'HOLD', now
                    print('HAND: hold briefly')
            elif state == 'HOLD':
                if proximity < near:
                    state, was_far = 'CLEAR', False
                elif now-since >= 0.4:
                    state, since = 'RELEASE', now
                    print('HOLD_OK: withdraw within 3 seconds')
            elif state == 'RELEASE':
                if now-since > 3:
                    state, was_far = 'CLEAR', False
                    print('OBSTRUCTION TIMEOUT: no trigger')
                elif is_far and now-clear_since >= 0.15:
                    pending_flush = True
                    continue
            if calibration.observe(now, proximity, state):
                near = calibration.baseline + NEAR_OFFSET
                far = calibration.baseline + FAR_OFFSET
                if wake_pin is not None:
                    transact(0x8B, near - 1)
                state, was_far, blocked_since = 'CLEAR', False, None
                detail = 'baseline=%d near=%d far=%d' % (calibration.baseline, near, far)
                print('RECALIBRATED:', detail)
                flush_log.record('RECALIBRATED', detail)
            if state == 'CLEAR' and proximity > far:
                if blocked_since is None:
                    blocked_since = now
                if now >= next_clear_log and now-blocked_since >= CLEAR_LOG_SECONDS:
                    flush_log.record('CLEAR_STALLED', 'prox=%d far=%d near=%d count=%d' %
                                     (proximity, far, near, count))
                    next_clear_log = now + flush_log.INTERVAL
            else:
                blocked_since = None
            if now < flash_until:
                light(g=int(now*10)%2 == 0)
            elif state in ('HOLD', 'RELEASE'):
                light(b=True)
            elif state == 'READY' and wake_pin is None:
                light(g=now%3 < 0.12)
            elif state == 'LOCKED':
                phase = now % 5
                light(b=phase < 0.08 or 0.20 <= phase < 0.28)
            else:
                light()
    except (OSError, RuntimeError) as exc:
        output.value = False
        light(r=True)
        print('SENSOR ERROR:', repr(exc), '| cancelled; retry in 2s')
        now = time.monotonic()
        if now >= next_sensor_error:
            flush_log.record('SENSOR_ERROR', 'state=%s count=%d error=%r' % (state, count, exc))
            next_sensor_error = now + flush_log.INTERVAL
        time.sleep(2)
    except Exception as exc:
        flush_log.record('FATAL', 'state=%s count=%d error=%r' % (state, count, exc))
        raise
