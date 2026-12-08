"""Run the actual firmware with simulated clock/sensor/IO; never opens hardware."""
import gc
import io
import runpy
import sys, types
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

class EndSimulation(BaseException): pass
class DeepRestart(BaseException): pass

def run(windows, *, drift_at=None, fail_tx=False, duration=160, int_connected=True,
        stuck_low_at=None, hand_proximity=60, baseline=0, drift=20,
        clear_at=None, int_mode=True, restart_delay=0.08, lose_context=False):
    clock=types.ModuleType('time'); clock.now=0
    clock.monotonic=lambda:clock.now
    def sleep(seconds):
        clock.now+=seconds
        if clock.now>duration:raise EndSimulation()
        if sensor is not None:
            sensor.sample_interrupt()
    clock.sleep=sleep
    board=types.ModuleType('board')
    for pin in ('D0','D1','D2','SCL','SDA','LED_RED','LED_GREEN','LED_BLUE'):setattr(board,pin,pin)
    class IO:
        def __init__(self,pin):self.pin=pin;self.output=False
        def __enter__(self):return self
        def __exit__(self,*exc):pass
        @property
        def value(self):return not int_low() if self.pin == board.D2 else self.output
        @value.setter
        def value(self,value):self.output=value
        def switch_to_output(self,value=False):self.value=value
        def switch_to_input(self,pull=None):pass
    digital=types.ModuleType('digitalio');digital.DigitalInOut=IO
    digital.Pull=types.SimpleNamespace(UP=1)

    def proximity():
        if any(start <= clock.now < end for start,end in windows):
            return hand_proximity
        if drift_at is not None and clock.now >= drift_at and (clear_at is None or clock.now < clear_at):
            return drift
        return baseline

    class I2C:
        def __init__(self,*a,**k):
            nonlocal sensor
            self.registers = sensor.registers if sensor else {0x80:0, 0x89:0, 0x8B:0, 0x8C:0}
            self.pending = sensor.pending if sensor else False
            self.outside_count = 0
            sensor = self
        @property
        def enabled(self):return bool(self.registers[0x80] & 4)
        @property
        def irq_enabled(self):return bool(self.registers[0x80] & 0x20)
        def try_lock(self):return True
        def unlock(self):pass
        def sample_interrupt(self):
            if self.enabled and self.irq_enabled:
                reading = proximity()
                persistence = self.registers[0x8C] >> 4
                outside = not self.registers[0x89] <= reading <= self.registers[0x8B]
                self.outside_count = self.outside_count + 1 if outside else 0
                if self.outside_count >= persistence:
                    self.pending = True
        def writeto(self,addr,data):
            if data[0] == 0xE5:
                assert len(data) == 1
                self.pending = False
                self.outside_count = 0
            else:
                self.registers[data[0]] = data[1]
        def writeto_then_readfrom(self,addr,reg,result):
            r=reg[0]
            if r==0x92:result[0]=0xAB
            elif r==0x93:result[0]=(2 if self.enabled else 0) | (0x20 if self.pending else 0)
            elif r==0x9C:result[0]=proximity()

    sensor = None
    wakes = []

    def int_low():
        if stuck_low_at is not None and clock.now >= stuck_low_at:
            return True
        return int_connected and sensor.irq_enabled and sensor.pending

    class PinAlarm:
        def __init__(self, pin, *, value, pull):
            assert pin == board.D2 and value is False and pull is True
            self.pin = pin

    class TimeAlarm(types.SimpleNamespace): pass

    def light_sleep(pin, timer):
        assert sensor.enabled and sensor.irq_enabled and sensor.registers[0x8C] == 0x10
        transitions = [start for start, _ in windows if clock.now < start < timer.monotonic_time]
        if stuck_low_at is not None and clock.now < stuck_low_at < timer.monotonic_time:
            transitions.append(stuck_low_at)
        for when in [clock.now, *sorted(transitions), timer.monotonic_time]:
            sleep(when - clock.now)
            if int_low():
                wakes.append(('INT', clock.now))
                return pin
        wakes.append(('TIMER', clock.now))
        return timer

    def deep_sleep(pin, timer):
        assert sensor.enabled and sensor.irq_enabled and sensor.registers[0x8C] == 0x30
        while clock.now < timer.monotonic_time and not int_low():
            sleep(min(0.05, timer.monotonic_time - clock.now))
        alarm.wake_alarm = pin if int_low() else timer
        wakes.append(('INT' if alarm.wake_alarm is pin else 'TIMER', clock.now))
        if lose_context:
            alarm.sleep_memory[:] = bytes(len(alarm.sleep_memory))
        sleep(restart_delay)
        raise DeepRestart()

    alarm = types.SimpleNamespace(pin=types.SimpleNamespace(PinAlarm=PinAlarm),
                                  time=types.SimpleNamespace(TimeAlarm=TimeAlarm),
                                  light_sleep_until_alarms=light_sleep,
                                  exit_and_deep_sleep_until_alarms=deep_sleep,
                                  wake_alarm=None, sleep_memory=bytearray(32))

    bus=types.ModuleType('busio');bus.I2C=I2C
    mem=types.ModuleType('memorymap');mem.AddressRange=lambda **k:bytearray(4)
    sent=[]
    class TX:
        def __init__(self,*a,**kw):assert kw['frequency']==38000
        def send(self,wave):
            assert len(wave)==69
            if fail_tx:
                raise RuntimeError('simulated transmitter failure')
            sent.append(clock.now);clock.now+=sum(wave)/1e6
        def deinit(self):pass
    pulse=types.ModuleType('pulseio');pulse.PulseOut=TX
    records = []
    replacements={'time':clock,'board':board,'busio':bus,'digitalio':digital,'memorymap':mem,'pulseio':pulse}
    replacements.update(
        alarm=alarm,
        microcontroller=types.SimpleNamespace(cpu=types.SimpleNamespace(reset_reason='POWER_ON')),
        supervisor=types.SimpleNamespace(runtime=types.SimpleNamespace(run_reason='STARTUP')),
        flush_log=types.SimpleNamespace(INTERVAL=300, record=lambda *args: records.append(args)),
    )
    previous={key:sys.modules.get(key) for key in replacements}
    old_path=Path.cwd()
    import os
    try:
        sys.modules.update(replacements)
        os.chdir(Path(__file__).parent)
        code=compile(Path('code.py').read_text(), 'code.py', 'exec')
        try:
            with (patch.object(gc, 'mem_free', lambda: 32000, create=True),
                  patch.object(os, 'getenv', return_value='1' if int_mode is True else int_mode)):
                while True:
                    try:
                        exec(code, {'print':lambda *a,**k:None})
                    except DeepRestart:
                        continue
        except EndSimulation:pass
        except ValueError as exc:
            assert fail_tx and 'IR transmit failed' in str(exc)
    finally:
        os.chdir(old_path)
        for key,value in previous.items():
            if value is None:sys.modules.pop(key,None)
            else:sys.modules[key]=value
    return sent, records, wakes

assert run([])[0]==[]
assert run([(0,10),(63,63.2),(130,140)])[0]==[] # startup, brief pass, obstruction
sent, records, wakes = run([(63,64),(70,71),(130,140),(150,151)])
assert len(sent)==2,sent # repeat during cooldown suppressed; obstruction rejected
assert sent[0]>=60 and sent[1]-sent[0]>=60
assert [event for event, _ in records] == ['BOOT', 'CALIBRATED', 'READY', 'IR_START', 'IR_SENT', 'IR_START', 'IR_SENT']
assert wakes == [('INT', 63), ('INT', 130), ('INT', 150)], wakes
print('PASS: idle/startup/brief pass/obstruction never send; two valid gestures send once each; cooldown enforced')

for int_mode in (False, True):
    sent, records, wakes = run([(65, 65.15), (140, 141), (435, 436)], baseline=6,
                               drift_at=64, drift=41, clear_at=150, hand_proximity=85,
                               duration=445, int_mode=int_mode)
    assert len(sent) == 2 and sent[0] >= 140 and sent[1] >= 435, sent
    assert ('RECALIBRATED', 'baseline=41 near=76 far=56') in records
    assert ('RECALIBRATED', 'baseline=6 near=41 far=21') in records
    if int_mode:
        assert wakes == [('INT', 65), ('INT', 140), ('TIMER', 300), ('INT', 435)], wakes
    else:
        assert not wakes
sent, records, _ = run([], drift_at=63, drift=60, duration=310, int_mode=False)
assert not sent and not any(event == 'RECALIBRATED' for event, _ in records)
assert any(event == 'STATUS' and 'state=CLEAR prox=60' in detail for event, detail in records)
sent, records, _ = run([(63, 64)], fail_tx=True)
assert not sent and [event for event, _ in records][-2:] == ['IR_START', 'FATAL']
print('PASS: blocked rearm, heartbeat and fatal transmission diagnostics')

sent, records, wakes = run([], duration=310)
assert not sent and wakes == [('TIMER', 300)]
assert any(event == 'STATUS' and 'state=READY' in detail for event, detail in records)
sent, _, wakes = run([(63, 64)], hand_proximity=35)
assert len(sent) == 1 and wakes == [('INT', 63)]
sent, records, wakes = run([(63, 64)], int_connected=False)
assert len(sent) == 1 and not wakes
assert ('INT_FALLBACK', 'D2 self-test failed') in records
sent, records, wakes = run([(63, 64)], stuck_low_at=62)
assert len(sent) == 1 and wakes == [('INT', 62)]
assert ('INT_FALLBACK', 'D2 woke without an APDS proximity interrupt') in records
print('PASS: timer heartbeat, threshold equality and INT fault fallback')

sent, records, wakes = run([(10, 11), (65, 65.06), (75, 75.22), (85, 86), (145, 146)],
                           int_mode='deep', restart_delay=0.5, duration=160)
assert len(sent) == 2 and 75.5 <= sent[0] < 76 and 145 <= sent[1] < 146, sent
assert [event for event, _ in records].count('CALIBRATED') == 1
assert [detail for event, detail in records if event == 'IR_SENT'] == ['count=1', 'count=2']
assert len(wakes) == 2 and all(reason == 'INT' for reason, _ in wakes), wakes
sent, records, wakes = run([(315, 316)], duration=325, int_mode='deep')
assert len(sent) == 1 and len(wakes) == 2 and wakes[0] == ('TIMER', 300) and wakes[1][0] == 'INT'
assert any(event == 'STATUS' for event, _ in records)
sent, records, wakes = run([(75, 76), (175, 176), (270, 271)], baseline=6,
                           drift_at=100, drift=39, clear_at=190, hand_proximity=85,
                           duration=275, int_mode='deep')
assert len(sent) == 3 and sent[1] >= 175 and sent[2] >= 270, sent
assert ('RECALIBRATED', 'baseline=39 near=74 far=54') in records
assert ('RECALIBRATED', 'baseline=6 near=41 far=21') in records
sent, records, wakes = run([(65, 66)], int_mode='deep', lose_context=True)
assert not sent and [event for event, _ in records].count('CALIBRATED') == 2
sent, _, wakes = run([(65, 150)], int_mode='deep', duration=160)
assert len(sent) == 1 and 65 <= sent[0] < 66 and len(wakes) == 1
sent, records, wakes = run([(75, 76)], int_mode='deep', stuck_low_at=65)
assert len(sent) == 1 and len(wakes) == 1 and wakes[0][0] == 'INT'
assert ('INT_FALLBACK', 'D2 deep wake without an APDS proximity interrupt') in records
print('PASS: deep interrupt sends after three samples, even after withdrawal, with cooldown and safe fallback')

with TemporaryDirectory() as directory:
    current = Path(directory) / 'flush.log'
    previous = Path(directory) / 'flush.old'
    logger = runpy.run_path(str(Path(__file__).with_name('flush_log.py')))
    record = logger['record']
    record.__globals__.update(CURRENT=str(current), PREVIOUS=str(previous), MAX_BYTES=90)
    with patch('os.sync') as sync:
        for number in range(32):
            record('TEST', str(number))
            assert current.stat().st_size <= 90
            if previous.exists():
                assert previous.stat().st_size <= 90
        assert sync.call_count == 32
    retained = [int(line.split()[-1]) for line in (previous.read_text() + current.read_text()).splitlines()]
    assert retained == list(range(retained[0], 32)) and retained[0] > 0
    before = current.read_bytes()
    record.__globals__['MAX_BYTES'] = 200
    with patch('builtins.open', side_effect=OSError('simulated flash failure')), redirect_stdout(io.StringIO()) as log:
        record('TEST', 'write error')
        record('TEST', 'retry throttled')
    assert log.getvalue().count('FLASH LOG ERROR:') == 1
    assert current.read_bytes() == before
print('PASS: bounded rotation keeps recent records and a write failure is throttled')
