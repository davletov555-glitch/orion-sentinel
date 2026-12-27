import os
import signal
import subprocess
import sys
from pathlib import Path


def main() -> int:
    remote = os.getenv("GDRIVE_REMOTE", "gdrive:")
    mount = Path(os.getenv("GDRIVE_MOUNT", "/mnt/gdrive")).resolve()
    if mount != Path("/mnt/gdrive"):
        print("gdrive-mount.service supports only GDRIVE_MOUNT=/mnt/gdrive", file=sys.stderr)
        return 2
    mount.mkdir(parents=True, exist_ok=True)
    command = [
        "/usr/bin/rclone", "mount", remote, str(mount),
        "--config", "/root/.config/rclone/rclone.conf",
        "--vfs-cache-mode", "writes",
        "--allow-other",
        "--umask", "007",
    ]
    process = subprocess.Popen(command)
    def stop(signum, frame):
        process.terminate()
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    return process.wait()


if __name__ == "__main__":
    raise SystemExit(main())
