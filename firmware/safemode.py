import microcontroller
import storage
import supervisor

# A deliberate maintenance restart must leave USB write access available.
reason = supervisor.runtime.safe_mode_reason
if reason != supervisor.SafeModeReason.PROGRAMMATIC:
    try:
        storage.remount('/', readonly=False)
        import flush_log
        flush_log.record('SAFE_MODE', 'reason=%s cpu=%s' % (reason, microcontroller.cpu.reset_reason))
    except (OSError, RuntimeError, MemoryError, ImportError) as exc:
        print('SAFE MODE LOG ERROR:', repr(exc))
