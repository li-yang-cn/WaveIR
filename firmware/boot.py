import storage

# CircuitPython writes the log. The USB host can read it without sharing write access.
storage.remount('/', readonly=False)
