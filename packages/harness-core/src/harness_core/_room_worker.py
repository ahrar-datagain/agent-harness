import json
import os
import select
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from typing import TypedDict

RECORD_SIZE = 4096
SETTLE_S = 10.0
LINE = os.dup(0) if __name__ == "__main__" else -1


class Step(TypedDict):
    name: str
    argv: list[str]
    cwd: str
    env: dict[str, str]
    counts: bool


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
    data = b""
    while b"\n" not in data:
        block = os.read(LINE, 65536)
        if not block:
            return None
        data += block
    return json.loads(data.split(b"\n", 1)[0])


def hung_up() -> bool:
    line = select.poll()
    line.register(LINE, select.POLLIN)
    return any(said & ~select.POLLIN for _, said in line.poll(0))


class Steps:
    def __init__(self) -> None:
        with open("/proc/self/cgroup", encoding="utf-8") as stream:
            self.group = "/sys/fs/cgroup" + stream.read().strip().rpartition("::")[2]
        self.count = 0
        os.mkdir(f"{self.group}/work")
        self.kill = os.open(f"{self.group}/work/cgroup.kill", os.O_WRONLY)
        self.events = os.open(f"{self.group}/work/cgroup.events", os.O_RDONLY)
        self.beside = os.open(f"{self.group}/cgroup.procs", os.O_RDONLY)
        if not self.settled():
            raise OSError

    def fresh(self) -> Callable[[], None]:
        self.count += 1
        os.mkdir(group := f"{self.group}/work/step-{self.count}")

        def enter() -> None:
            with open(f"{group}/cgroup.procs", "w") as stream:
                stream.write("0")

        return enter

    def usage(self) -> dict[str, int]:
        used: dict[str, int] = {}
        try:
            with open(f"{self.group}/work/step-{self.count}/cpu.stat") as stream:
                used["cpu_us"] = int(
                    dict(line.split() for line in stream)["usage_usec"]
                )
        except OSError, ValueError, KeyError:
            pass
        try:
            with open(f"{self.group}/memory.peak") as stream:
                used["peak_bytes"] = int(stream.read())
        except OSError, ValueError:
            pass
        return used

    def empty(self) -> bool:
        return b"populated 0" in os.pread(self.events, 4096, 0).splitlines()

    def alone(self) -> bool:
        return os.pread(self.beside, 4096, 0).split() == [b"%d" % os.getpid()]

    def settled(self) -> bool:
        until = time.monotonic() + SETTLE_S
        try:
            os.write(self.kill, b"1")
            while not self.empty():
                if time.monotonic() > until:
                    return False
                time.sleep(0.01)
            alone = self.alone()
            below = [row.name for row in os.scandir(self.group) if row.is_dir()]
            alone = alone and below == ["work"] and self.empty() and self.alone()
        except OSError:
            return False
        return alone and time.monotonic() <= until


def watch(step: Step, steps: Steps, until: float) -> tuple[str, int | None, bool]:

    def too_late() -> str:
        if hung_up():
            return "cancelled"
        return "timed_out" if time.monotonic() >= until else ""

    def enter() -> None:
        move()
        if too_late():
            raise InterruptedError

    try:
        move = steps.fresh()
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
    os.write(kept, b" " * RECORD_SIZE)
    os.fsync(kept)
    ran = 0.0
    usage: dict[str, int] = {}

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
            **usage,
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
    notify(b"WATCHDOG=1")
    began, spent = time.monotonic(), 0.0
    os.umask(job["umask"])
    for step in job["before"]:
        since = time.monotonic()
        most = since + job["limit"] + SETTLE_S if step["counts"] else began + spent + job["before_s"]  # fmt: skip
        how, code, _ = watch(step, steps, most)
        if how == "cancelled":
            record("cancelled", reason="before_the_command")
            return 1
        if how != "finished" or code != 0 or not steps.settled():
            why = "failed" if how == "finished" else how
            record("not_started", reason=f"{step['name']}_{why}")
            return 1
        if step["counts"]:
            spent += time.monotonic() - since
    began = time.monotonic()
    how, code, has_begun = watch(job["command"], steps, began + job["limit"] - spent)
    if not has_begun:
        if how == "cancelled":
            record("cancelled", reason="before_the_command")
        else:
            record("not_started", reason=how)
        return 1
    ran = time.monotonic() - began
    usage = steps.usage()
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
