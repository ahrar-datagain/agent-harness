"""Supervise one run as the main process of its systemd service. Standard library only.

It takes the space for its record first and makes a group for its steps. Then it says that it is ready and waits for its
job. The job counts only with its last byte, a line end. The caller writes that one when the manager lists this service.
So a caller that is gone by then leaves nothing that could run, however late the service began.

A job has steps before the command, the command, and steps that look at what it left. One failed step before the command
means that the command never began. The record says so, and nothing else can. The end of the command is recorded before
anybody looks at what it left, so whatever happens to those last steps, how it ended is known.

Every later byte is a sign of life from the caller, and only that feeds the service's watchdog. A closed input means that
the caller is gone. This process then ends, and the service manager ends the rest.
"""

import json
import os
import select
import socket
import subprocess
import sys
import time
from contextlib import suppress
from typing import TypedDict

RECORD_SIZE = 4096
SETTLE_S = 10.0
# The input from the caller. A step gets another one in its place, and looks at this one before it begins.
LINE = os.dup(0)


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
    """The whole job, or nothing. Its last byte is the only line end in it, so half a job is never taken for one."""
    data = b""
    while b"\n" not in data:
        block = os.read(LINE, 65536)
        if not block:
            return None
        data += block
    return json.loads(data.split(b"\n", 1)[0])


def hung_up() -> bool:
    """Whether the caller is gone. That counts at once, also when an old sign of life is still to be read."""
    line = select.poll()
    line.register(LINE, select.POLLIN)
    return any(said & ~select.POLLIN for _, said in line.poll(0))


class Steps:
    """A group for each step, below that of this run. Only the kernel is asked who is left.

    A new one each time: what a step has done to its own group, such as freezing it, is no matter for the next one.
    """

    def __init__(self) -> None:
        with open("/proc/self/cgroup", encoding="utf-8") as stream:
            self.group = "/sys/fs/cgroup" + stream.read().strip().rpartition("::")[2]
        self.made: list[str] = []
        # Tried once before anything begins. Where it cannot be done, no run can be held.
        self.fresh()
        if not self.settled():
            raise OSError

    def fresh(self) -> str:
        """An error if there is one of that name. It would be somebody else's."""
        name = f"step-{len(self.made)}"
        os.mkdir(f"{self.group}/{name}")
        self.made.append(name)
        return f"{self.group}/{name}"

    def settled(self) -> bool:
        """End what the last step has left running, and see that nobody is left.

        The kernel ends a whole group, also what multiplies meanwhile. A step may have moved something out of it, but
        not unseen: in the group of the run there is only this process, and below it only what was made here.
        """
        until = time.monotonic() + SETTLE_S
        try:
            with open(f"{self.group}/{self.made[-1]}/cgroup.kill", "w") as stream:
                stream.write("1")
            while True:
                with open(f"{self.group}/cgroup.procs") as stream:
                    alone = stream.read().split() == [str(os.getpid())]
                below = {row.name for row in os.scandir(self.group) if row.is_dir()}
                if not alone or below - {*self.made} or time.monotonic() > until:
                    return False
                if not any(populated(f"{self.group}/{name}") for name in below):
                    break
                time.sleep(0.01)
        except OSError:
            return False
        # One with groups of its own below stays. It is empty all the same.
        for name in below:
            with suppress(OSError):
                os.rmdir(f"{self.group}/{name}")
        return True


def populated(group: str) -> bool:
    with open(f"{group}/cgroup.events") as stream:
        return "populated 0" not in stream.read().splitlines()


def watch(step: Step, steps: Steps, until: float) -> tuple[str, int | None, bool]:
    """Run one step to its end, its time limit, or the end of the caller. Last, whether it has begun at all."""

    def too_late() -> str:
        if hung_up():
            return "cancelled"
        return "timed_out" if time.monotonic() >= until else ""

    def enter() -> None:
        with open(f"{group}/cgroup.procs", "w") as stream:
            stream.write("0")
        # The only look at the caller, in the process that is about to become the step. An earlier one proves less.
        if too_late():
            raise InterruptedError

    try:
        group = steps.fresh()
        child = subprocess.Popen(
            step["argv"],
            cwd=step["cwd"],
            env=step["env"],
            stdin=subprocess.DEVNULL,
            preexec_fn=enter,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return too_late() or type(error).__name__, None, False
    handle = os.pidfd_open(child.pid)
    try:
        while (left := until - time.monotonic()) > 0:
            ready, _, _ = select.select([LINE, handle], [], [], left)
            if handle in ready:
                return "finished", child.wait(), True
            if LINE in ready:
                if not os.read(LINE, 4096):
                    return "cancelled", None, True
                notify(b"WATCHDOG=1")
        return "timed_out", None, True
    finally:
        os.close(handle)


def main() -> int:
    folder = sys.argv[1]
    kept = os.open(
        f"{folder}/result.json", os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600
    )  # fmt: skip
    # A full disk is noticed now, when nothing has begun, and not when there is an end to record.
    os.write(kept, b" " * RECORD_SIZE)
    os.fsync(kept)
    ran = 0.0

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

    try:
        steps = Steps()
    except OSError:
        record("not_started", reason="no_group_control")
        return 1
    notify(b"READY=1\nWATCHDOG=1")
    job = read_job()
    if job is None:
        return 0
    # The job is a sign of life too, and the first of the others may have come along with it.
    notify(b"WATCHDOG=1")
    began = time.monotonic()
    os.umask(job["umask"])
    for step in job["before"]:
        how, code, _ = watch(step, steps, began + job["before_s"])
        if how == "cancelled":
            record("cancelled", reason="before_the_command")
            return 1
        if how != "finished" or code != 0 or not steps.settled():
            why = "failed" if how == "finished" else how
            record("not_started", reason=f"{step['name']}_{why}")
            return 1
    began = time.monotonic()
    how, code, has_begun = watch(job["command"], steps, began + job["limit"])
    if not has_begun:
        if how == "cancelled":
            record("cancelled", reason="before_the_command")
        else:
            record("not_started", reason=how)
        return 1
    ran = time.monotonic() - began
    more = how == "finished" and bool(job["after"])
    record(how, code, over=not more)
    if not more:
        return 0 if how == "finished" else 1
    until = time.monotonic() + job["after_s"]
    good = all(
        steps.settled() and watch(step, steps, until) == ("finished", 0, True)
        for step in job["after"]
    )
    record(how, code, looked=good)
    return 0


if __name__ == "__main__":
    sys.exit(main())
