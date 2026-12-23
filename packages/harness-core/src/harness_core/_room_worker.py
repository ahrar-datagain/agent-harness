"""Supervise one run as the main process of its systemd service. Standard library only.

It takes the space for its record first, says that it is ready, and waits for its job. The job counts only with its last
byte, a line end. The caller writes that one when the manager lists this service. So a caller that is gone by then leaves
nothing that could run, however late the service began.

A job has steps before the command, the command, and steps that look at what it left. One failed step before the command
means that the command never began. The record says so, and nothing else can. The end of the command is recorded before
anybody looks at what it left, so whatever happens to those last steps, how it ended is known.

Every later byte is a sign of life from the caller, and only that feeds the service's watchdog. A closed input means that
the caller is gone. This process then ends, and the service manager ends the rest.
"""

import json
import os
import select
import signal
import socket
import subprocess
import sys
import time
from contextlib import suppress
from typing import TypedDict

RECORD_SIZE = 4096
ALONE_S = 10.0


class Step(TypedDict):
    name: str
    argv: list[str]
    cwd: str
    env: dict[str, str]


class Job(TypedDict):
    umask: int
    before: list[Step]
    before_s: float
    command: Step
    limit: float
    after: list[Step]
    after_s: float


def notify(message: bytes) -> None:
    address = os.environ["NOTIFY_SOCKET"]
    if address.startswith("@"):
        address = "\0" + address[1:]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.sendto(message, address)


def read_job() -> Job | None:
    """The whole job, or nothing. Its last byte is the only line end in it, so half a job is never taken for one.

    A caller that is seen to be gone gets nothing started either: a run does not go on without its caller.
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


def watch(step: Step, until: float) -> tuple[str, int | None]:
    """Run one step to its end, its time limit, or the end of the caller."""
    try:
        child = subprocess.Popen(
            step["argv"], cwd=step["cwd"], env=step["env"], stdin=subprocess.DEVNULL
        )
    except OSError as error:
        return type(error).__name__, None
    handle = os.pidfd_open(child.pid)
    try:
        while (left := until - time.monotonic()) > 0:
            ready, _, _ = select.select([0, handle], [], [], left)
            if handle in ready:
                return "finished", child.wait()
            if 0 in ready:
                if not os.read(0, 4096):
                    return "cancelled", None
                notify(b"WATCHDOG=1")
        return "timed_out", None
    finally:
        os.close(handle)


def born(number: int) -> int:
    """When a process began, in ticks since this machine started."""
    with open(f"/proc/{number}/stat", "rb") as stream:
        return int(stream.read().rpartition(b")")[2].split()[19])


def alone(name: str) -> bool:
    """End what a step has left running, so that nothing of it works beside the next one.

    Only in the group of this very run, and two things have to say that it is one: its name, and that nobody in it is
    older than this process, with which the service began. In any other group whoever started this file is older. Then
    nobody is ended.
    """
    with open("/proc/self/cgroup", encoding="utf-8") as stream:
        group = "/sys/fs/cgroup" + stream.read().strip().rpartition("::")[2]
    if not group.endswith(f"-{name}.service"):
        return False
    mine, until = born(os.getpid()), time.monotonic() + ALONE_S
    while True:
        others: dict[int, int] = {}
        for folder, _, _ in os.walk(group):
            with open(f"{folder}/cgroup.procs", encoding="utf-8") as stream:
                for number in {int(line) for line in stream} - {os.getpid()}:
                    with suppress(FileNotFoundError, ProcessLookupError):
                        others[number] = born(number)
        if any(began < mine for began in others.values()):
            return False
        if not others or time.monotonic() > until:
            return not others
        for number in others:
            with suppress(ProcessLookupError):
                os.kill(number, signal.SIGKILL)
        time.sleep(0.02)


def main() -> int:
    folder = sys.argv[1]
    name = os.path.basename(folder)
    kept = os.open(
        f"{folder}/result.json", os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600
    )  # fmt: skip
    # A full disk is noticed now, when nothing has begun, and not when there is an end to record.
    os.write(kept, b" " * RECORD_SIZE)
    os.fsync(kept)
    notify(b"READY=1\nWATCHDOG=1")
    job = read_job()
    if job is None:
        return 0
    # The job is a sign of life too, and the first of the others may have come along with it.
    notify(b"WATCHDOG=1")
    began = time.monotonic()

    def record(
        outcome: str,
        code: int | None = None,
        reason: str = "",
        looked: bool = False,
        over: bool = True,
    ) -> None:
        row = {
            "outcome": outcome,
            "exit_code": code,
            "reason": reason,
            "ran_s": round(ran, 3),
            "looked": looked,
            "over": over,
        }
        os.pwrite(kept, json.dumps(row).encode().ljust(RECORD_SIZE), 0)

    ran = 0.0
    os.umask(job["umask"])
    for step in job["before"]:
        how, code = watch(step, began + job["before_s"])
        if how == "cancelled":
            record("cancelled", reason="before_the_command")
            return 1
        if how != "finished" or code != 0 or not alone(name):
            why = "failed" if how == "finished" else how
            record("not_started", reason=f"{step['name']}_{why}")
            return 1
    began = time.monotonic()
    how, code = watch(job["command"], began + job["limit"])
    ran = time.monotonic() - began
    if how not in ("finished", "timed_out", "cancelled"):
        record("not_started", reason=how)
        return 1
    more = how == "finished" and bool(job["after"])
    record(how, code, over=not more)
    if not more:
        return 0 if how == "finished" else 1
    until = time.monotonic() + job["after_s"]
    good = alone(name) and all(
        watch(step, until) == ("finished", 0) for step in job["after"]
    )
    record(how, code, looked=good)
    return 0


if __name__ == "__main__":
    sys.exit(main())
