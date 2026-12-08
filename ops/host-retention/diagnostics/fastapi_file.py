"""Runs in the backend container so naive logging timestamps use its local timezone."""
import datetime as dt
import json
import os
import re
import stat
import sys

# shared/logging_config.py: %(asctime)s %(levelname)s %(name)s %(message)s
HEADER = re.compile(rb"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d{3} (?:ERROR|CRITICAL) [^\s]+ ")
BASE = "/var/log/gifgloo/app.log"
MAX_BYTES = 128 * 1024
MAX_EVENTS = 1500


def tally(start, end):
    first, last, count = None, None, 0
    seen, limited, unreadable = False, False, False
    # The application configures five uncompressed RotatingFileHandler backups.
    for suffix in ("", ".1", ".2", ".3", ".4", ".5"):
        try:
            fd = os.open(BASE + suffix, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as f:
                info = os.fstat(f.fileno())
                if not stat.S_ISREG(info.st_mode):
                    unreadable = True
                    continue
                seen = True
                if info.st_mtime < start:
                    continue
                offset = max(0, info.st_size - MAX_BYTES)
                f.seek(offset)
                lines = f.read(MAX_BYTES).splitlines()
                if offset:
                    limited = True
                    lines = lines[1:]
        except FileNotFoundError:
            continue
        except OSError:
            unreadable = True
            continue
        for line in lines:
            match = HEADER.match(line)
            if not match:
                continue
            try:
                epoch = int(dt.datetime.fromisoformat(match[1].decode()).timestamp())
            except (ValueError, OverflowError, OSError):
                continue
            if start <= epoch < end:
                count += 1
                first = min(first, epoch) if first is not None else epoch
                last = max(last, epoch) if last is not None else epoch
                if count == MAX_EVENTS:
                    return dict(count=count, first_utc_epoch=first, last_utc_epoch=last, sample="limited")
    sample = "unavailable" if not seen else "limited" if unreadable or limited else "ok"
    return dict(count=count, first_utc_epoch=first, last_utc_epoch=last, sample=sample)


if __name__ == "__main__":
    print(json.dumps(tally(int(sys.argv[1]), int(sys.argv[2]))))
