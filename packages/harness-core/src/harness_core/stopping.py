import signal
import subprocess
import threading
import time
from collections.abc import Callable, Generator, Mapping, Sequence
from concurrent.futures import Future, wait
from contextlib import contextmanager
from typing import Final

SIGNALS: Final = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)
_BEAT: Final = 0.1


class Stopping:
    asked = False

    def look(self) -> None:
        if self.asked:
            raise KeyboardInterrupt

    def wait_for[T](self, work: Callable[[], T]) -> T:
        self.look()
        future = Future[T]()

        def run() -> None:
            try:
                future.set_result(work())
            except BaseException as error:
                future.set_exception(error)

        threading.Thread(target=run, daemon=True).start()
        while not wait([future], _BEAT).done:
            self.look()
        self.look()
        return future.result()

    def run(
        self, args: Sequence[str], *, timeout: float, env: Mapping[str, str] | None
    ) -> subprocess.CompletedProcess[str]:
        self.look()
        until = time.monotonic() + timeout
        pipe = subprocess.PIPE
        with subprocess.Popen(
            args, stdout=pipe, stderr=pipe, text=True, env=env
        ) as program:
            try:
                while True:
                    left = max(until - time.monotonic(), 0)
                    try:
                        out, err = program.communicate(timeout=min(left, _BEAT))
                        break
                    except subprocess.TimeoutExpired:
                        self.look()
                        if not left:
                            raise
            except BaseException:
                program.kill()
                raise
        self.look()
        return subprocess.CompletedProcess(args, program.returncode, out, err)


@contextmanager
def listening() -> Generator[Stopping]:
    stopping = Stopping()

    def note(number: int, frame: object) -> None:
        stopping.asked = True

    before = {
        one: handler
        for one in SIGNALS
        if (handler := signal.getsignal(one)) != signal.SIG_IGN
    }
    for one in before:
        signal.signal(one, note)
    try:
        yield stopping
    finally:
        for one, handler in before.items():
            signal.signal(one, handler)
