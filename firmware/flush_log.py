import errno
import os
import time

CURRENT = '/flush.log'
PREVIOUS = '/flush.old'
MAX_BYTES = 128 * 1024
INTERVAL = 300
started_at = time.monotonic()
retry_after = 0


def record(event, detail=''):
    global retry_after
    now = time.monotonic()
    if now < retry_after:
        return

    try:
        detail = detail.replace('\r', ' ').replace('\n', ' ')[:200]
        line = ('%d %s %s\n' % (now - started_at, event, detail)).encode('utf-8')
        try:
            size = os.stat(CURRENT)[6]
        except OSError as exc:
            if exc.args[0] != errno.ENOENT:
                raise
            size = 0

        if size + len(line) > MAX_BYTES:
            try:
                os.remove(PREVIOUS)
            except OSError as exc:
                if exc.args[0] != errno.ENOENT:
                    raise
            os.rename(CURRENT, PREVIOUS)

        with open(CURRENT, 'ab') as destination:
            destination.write(line)
        os.sync()
    except (OSError, RuntimeError, MemoryError) as exc:
        retry_after = now + INTERVAL
        print('FLASH LOG ERROR:', repr(exc))
