"""Grant the runtime user access to new and existing Compose database volumes."""
import os
from pathlib import Path
import sys

if os.getuid() == 0:
    data = Path("/data")
    data.mkdir(exist_ok=True)
    for path in (data, *data.glob("*.db"), *data.glob("*.db-wal"), *data.glob("*.db-shm")):
        os.chown(path, 10001, 10001, follow_symlinks=False)
    os.setgroups([])
    os.setgid(10001)
    os.setuid(10001)
os.execvp(sys.argv[1], sys.argv[1:])
