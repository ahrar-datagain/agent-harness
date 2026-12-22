"""Supervise one command as the main process of its systemd service. Standard library only.

It starts without a job and says that it is ready. The caller hands the job over only when the manager lists this
service, so a caller that is gone by then leaves nothing that could run, however late the service began.

The first input line is the job: command, folder, environment, limit and result file. It comes in this
way so that no value from the environment is shown in a command line or kept in the service's settings.
Every later byte is a sign of life from the caller, and only that feeds the service's watchdog. A closed
input means that the caller is gone. This process then ends, and the service manager ends the rest.
"""

import json
import os
import select
import socket
import subprocess
import sys
import time
from typing import TypedDict


class Job(TypedDict):
    argv: list[str]
    cwd: str
    env: dict[str, str]
    umask: int
    limit: float
    result: str


def notify(message: bytes) -> None:
    address = os.environ["NOTIFY_SOCKET"]
    if address.startswith("@"):
        address = "\0" + address[1:]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.sendto(message, address)


def read_job() -> Job | None:
    """The whole job, or nothing. Its last byte is the only line end in it, so half a job is never taken for one.

    A caller that has gone while it handed over gets nothing started either: a run does not go on without its caller.
    """
    data = b""
    while b"\n" not in data:
        block = os.read(0, 65536)
        if not block:
            return None
        data += block
    if select.select([0], [], [], 0)[0] and not os.read(0, 4096):
        return None
    return json.loads(data.split(b"\n", 1)[0])


def main() -> int:
    notify(b"READY=1\nWATCHDOG=1")
    job = read_job()
    if job is None:
        return 0
    # The job is a sign of life too, and the first of the others may have come along with it.
    notify(b"WATCHDOG=1")
    result = job["result"]
    started = time.monotonic()

    def record(outcome: str, code: int | None = None, reason: str = "") -> None:
        row = {
            "outcome": outcome,
            "exit_code": code,
            "reason": reason,
            "ran_s": round(time.monotonic() - started, 3),
        }
        with open(result + ".new", "x", encoding="utf-8") as stream:
            json.dump(row, stream)
        os.rename(result + ".new", result)

    os.umask(job["umask"])
    try:
        child = subprocess.Popen(
            job["argv"], cwd=job["cwd"], env=job["env"], stdin=subprocess.DEVNULL
        )
    except OSError as error:
        record("not_started", reason=type(error).__name__)
        return 1
    handle = os.pidfd_open(child.pid)
    while True:
        left = started + job["limit"] - time.monotonic()
        if left <= 0:
            record("timed_out")
            return 1
        ready, _, _ = select.select([0, handle], [], [], left)
        if handle in ready:
            record("finished", child.wait())
            return 0
        if 0 in ready:
            if not os.read(0, 4096):
                record("cancelled")
                return 1
            notify(b"WATCHDOG=1")


if __name__ == "__main__":
    sys.exit(main())
