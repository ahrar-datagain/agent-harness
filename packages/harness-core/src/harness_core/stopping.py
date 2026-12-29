"""End a run at a signal where nothing is half done, and never in the middle of a step.

A handler that raises an exception does so wherever Python happens to be. Inside a lock of a thread pool, the pool
fails with an error of its own. In a clean-up, what had to go stays. In a finalizer, the signal is lost. So the
handler here only takes a note. The run looks at that note between two steps, and while it waits for something.

It never waits without a limit. Python runs a handler only when the main thread goes on, and a signal that comes just
before a wait does not end that wait.

What was cut short has no result, so nobody can take a part for the whole: whoever sees the note raises.
"""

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
"""So many seconds a run may go on waiting after a signal."""


class Stopping:
    """Whether a run was asked to stop. More signals ask for the same, and change nothing."""

    asked = False

    def look(self) -> None:
        """End the run here if it was asked to stop, as Ctrl-C ends any other: call this where nothing is half done."""
        if self.asked:
            raise KeyboardInterrupt

    def wait_for[T](self, work: Callable[[], T]) -> T:
        """Do what can hang, such as a request, and leave it alone once asked to stop.

        It goes on in a thread that ends with the process, at any point. So ``work`` changes nothing that stays.
        The last look is for work that ended early because of the note.
        """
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
        """Run a program for its text, as `subprocess.run` does. Once asked to stop, the program ends first.

        Not what it has started itself: the program colophon does its uploads alone.
        Ctrl-C reaches the program too, and what it said then is no answer.
        """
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
    """Take a note of each signal that asks to stop, from here to the end of the block. One that is ignored, as `nohup` sets it,
    stays so."""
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
