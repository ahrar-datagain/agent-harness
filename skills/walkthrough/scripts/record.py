# /// script
# requires-python = ">=3.12,<3.14"
# dependencies = ["playwright==1.66.0"]
# ///
"""Drive a trusted Playwright scenario in a fresh Linux virtual display."""

from __future__ import annotations

import argparse
import json
import os
import runpy
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
delivery = runpy.run_path(str(HERE / "delivery.py"))
choice = runpy.run_path(str(HERE / "browser_choice.py"))["choose"]


def stop_group(process: subprocess.Popen[Any]) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            break
        try:
            process.wait(timeout=4)
        except subprocess.TimeoutExpired:
            pass
    process.wait(timeout=5)


def options() -> argparse.Namespace:
    cli = argparse.ArgumentParser(description=__doc__)
    source = cli.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--calibrate", action="store_true", help="exercise synthetic content only"
    )
    source.add_argument(
        "--scenario",
        type=Path,
        help="trusted local file defining walk(browser, recorder)",
    )
    cli.add_argument(
        "--out",
        required=True,
        type=Path,
        help="new private directory outside the checkout",
    )
    cli.add_argument("--workflow", default="Calibration")
    cli.add_argument("--environment", default="Synthetic")
    cli.add_argument("--zone", default="UTC")
    cli.add_argument(
        "--seconds", type=int, required=True, help="wall time limit including setup"
    )
    cli.add_argument("--fps", type=int, default=60)
    cli.add_argument("--width", type=int, default=1440)
    cli.add_argument("--height", type=int, default=900)
    cli.add_argument(
        "--brave", type=Path, help="absolute path to an approved Brave executable"
    )
    args = cli.parse_args()
    if (
        args.seconds <= 0
        or args.fps <= 0
        or any(n <= 0 or n % 2 for n in (args.width, args.height))
    ):
        cli.error("choose positive timing and even display dimensions")
    if args.scenario and (
        not args.scenario.is_file()
        or args.workflow == "Calibration"
        or args.environment == "Synthetic"
        or args.scenario.is_symlink()
    ):
        cli.error("provide a trusted scenario, environment and workflow")
    if args.calibrate and (
        args.workflow != "Calibration" or args.environment != "Synthetic"
    ):
        cli.error("calibration output must stay labeled synthetic")
    if args.brave and (not args.brave.is_absolute() or not args.brave.is_file()):
        cli.error("use an installed Brave executable")
    delivery["label"](args.workflow)
    delivery["label"](args.environment)
    ZoneInfo(args.zone)
    return args


class Recorder:
    def __init__(self, args: argparse.Namespace, browser: Any):
        self.args = args
        self.browser = browser
        self.events: list[dict[str, Any]] = []
        self.roles: list[str] = []
        self.started: datetime | None = None
        self.zero = 0.0
        self.active = False
        self.page: Any = None
        self.movie = args.out / "incomplete.mp4"

    def note(self, kind: str, **values: Any) -> None:
        if self.active:
            self.events.append(
                {
                    "kind": kind,
                    "elapsed_s": round(time.monotonic() - self.zero, 6),
                    **values,
                }
            )

    def watch(self, page: Any) -> None:
        page.on("pageerror", lambda _: self.note("page_error"))
        page.on(
            "console",
            lambda msg: self.note("console_error") if msg.type == "error" else None,
        )
        page.on("requestfailed", lambda _: self.note("request_failed"))
        page.on(
            "response",
            lambda r: self.note("http", status=r.status) if r.status >= 400 else None,
        )

    def role(self, page: Any, name: str, visible: Any) -> None:
        if not self.active:
            raise ValueError("outside recording")
        page.bring_to_front()
        visible.wait_for(state="visible")
        name = delivery["label"](name)
        if (
            visible.page is not page
            or name.casefold() != " ".join(visible.inner_text().split()).casefold()
        ):
            raise ValueError("role mismatch")
        self.roles.append(name)
        self.page = page
        self.note("role", role=name)

    def step(self, action: str, *, screenshot: bool = False) -> None:
        if not self.active or self.page is None:
            raise ValueError("confirm a visible role before recording a step")
        name = delivery["label"](action)
        shot = None
        if screenshot:
            title = delivery["title"](
                self.args.workflow,
                self.args.environment,
                [self.roles[-1]],
                self.started,
                self.args.zone,
            )
            shot = delivery["file_name"](title, end=f"-step-{len(self.events):06d}.png")
            self.page.screenshot(path=self.args.out / shot)
        self.note("step", action=name, role=self.roles[-1], screenshot=shot)

    @contextmanager
    def recording(self) -> Iterator[None]:
        if self.started is not None:
            raise ValueError("one continuous recording per workflow")
        a = self.args
        for context in self.browser.contexts:
            for page in context.pages:
                self.watch(page)
            context.on("page", self.watch)
        # Keep the display's timestamps. Never pad a slow source with copied frames.
        cmd = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostats",
            "-n",
            "-stats_period",
            "0.1",
            "-progress",
            "pipe:1",
            "-f",
            "x11grab",
            "-framerate",
            str(a.fps),
            "-draw_mouse",
            "1",
            "-video_size",
            f"{a.width}x{a.height}",
            "-i",
            os.environ["DISPLAY"],
            "-t",
            str(a.seconds),
            "-an",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "16",
            "-pix_fmt",
            "yuv420p",
            "-fps_mode",
            "passthrough",
            "-enc_time_base",
            "1:1000000",
            "-movflags",
            "+faststart",
            str(self.movie),
        ]
        self.zero = time.monotonic()
        self.started = datetime.now(UTC)
        with subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        ) as proc:
            ready = threading.Event()

            def drain() -> None:
                assert proc.stdout is not None
                for line in proc.stdout:
                    if line.startswith(b"frame=") and int(line.split(b"=")[1]) > 0:
                        ready.set()

            reader = threading.Thread(target=drain, daemon=True)
            reader.start()
            try:
                if not ready.wait(min(a.seconds, 15)) or proc.poll() is not None:
                    raise RuntimeError("no recorder progress")
                self.active = True
                self.note("ready")
                yield
            finally:
                self.note("stop")
                self.active = False
                try:
                    if proc.poll() is not None:
                        raise RuntimeError("recorder stopped early")
                    assert proc.stdin is not None
                    proc.stdin.write(b"q\n")
                    proc.stdin.close()
                    proc.wait(timeout=8)
                    reader.join(timeout=2)
                except BaseException:
                    stop_group(proc)
                    raise
            if proc.returncode != 0:
                raise RuntimeError("recording failed")

    def finish(self, complete: bool) -> None:
        if not self.started:
            return
        metadata = {
            "started_utc": self.started.isoformat(),
            "requested_fps": self.args.fps,
            "environment": self.args.environment,
            "workflow": self.args.workflow,
            "browser": self.browser.version,
            "events": self.events,
            "scenario_finished": complete,
            "browser_closed": not self.browser.is_connected(),
            "roles": list(dict.fromkeys(self.roles)),
        }
        if complete:
            if not any(row["kind"] == "step" for row in self.events):
                raise ValueError("no verified checkpoint")
            metadata["title"] = delivery["title"](
                self.args.workflow,
                self.args.environment,
                self.roles,
                self.started,
                self.args.zone,
            )
            destination = self.args.out / delivery["file_name"](metadata["title"])
            if destination.exists():
                raise FileExistsError
            self.movie.rename(destination)
            metadata["recording"] = delivery["file_record"](destination)
        with (self.args.out / "capture.json").open("x", encoding="utf-8") as f:
            json.dump(metadata, f, ensure_ascii=False, indent=2)


def calibrate(browser: Any, recorder: Recorder) -> None:
    context = browser.new_context(no_viewport=True)
    context.set_offline(True)
    page = context.new_page()
    page.set_content("""<title>Private calibration</title>
        <p>Operator</p><button>Start</button>
        <div id="probe" style="width:180px;height:80px"></div>
        <p id="status">Ready</p>
        <script>
        document.querySelector("button").onclick = () => {
          let count=0, times=[];
          function step(t) {
            times.push(t);
            const visible = count===30 || (count>=60 && count<63) || (count>=90 && count<102);
            document.querySelector("#probe").style.background = visible?"red":"white";
            if(++count<126) requestAnimationFrame(step);
            else {window.ticks=times; document.querySelector("#status").textContent="Complete";}
          }
          requestAnimationFrame(step);
        }
        </script>""")
    with recorder.recording():
        recorder.role(page, "Operator", page.get_by_text("Operator", exact=True))
        recorder.step("Start calibration", screenshot=True)
        page.get_by_role("button", name="Start").click()
        page.get_by_text("Complete", exact=True).wait_for(state="visible")
        recorder.note("synthetic_render_times_ms", times=page.evaluate("window.ticks"))
        recorder.step("End calibration", screenshot=True)
    context.close()


def run_walk(args: argparse.Namespace, browser: Any) -> None:
    recorder = Recorder(args, browser)
    complete = False
    try:
        with ExitStack() as cleanup:
            cleanup.callback(browser.close)
            try:
                scenario = (
                    calibrate
                    if args.calibrate
                    else runpy.run_path(str(args.scenario))["walk"]
                )
                scenario(browser, recorder)
                if (
                    recorder.started is None
                    or recorder.active
                    or not browser.is_connected()
                ):
                    raise RuntimeError("incomplete scenario")
            finally:
                for context in browser.contexts:
                    cleanup.callback(context.close)
        if browser.is_connected():
            raise RuntimeError("browser still connected")
        complete = True
    finally:
        recorder.finish(complete)


def interrupted(*_: Any) -> None:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    raise InterruptedError()


def worker() -> None:
    from playwright.sync_api import sync_playwright  # pyright: ignore[reportMissingImports]

    args = options()
    if not os.environ.get("XAUTHORITY") or not os.environ.get("DISPLAY", "").startswith(
        ":"
    ):
        raise RuntimeError("no isolated display")

    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGHUP, interrupted)

    # Only the launcher holds the write end. EOF also covers abrupt parent death.
    def watch_parent() -> None:
        os.read(0, 1)
        os.kill(os.getpid(), signal.SIGTERM)

    threading.Thread(target=watch_parent, daemon=True).start()
    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            headless=False,
            channel=None if args.brave else "chrome",
            executable_path=str(args.brave) if args.brave else None,
            args=[
                "--disable-extensions",
                "--window-position=0,0",
                f"--window-size={args.width},{args.height}",
            ],
        )
        run_walk(args, browser)


def main() -> int:
    args = options()
    if not args.calibrate and choice("status")["action"] != "use_host":
        print(
            "Host recording requires a resolved host selection for this session.",
            file=sys.stderr,
        )
        return 3
    os.umask(0o077)
    if any((folder / ".git").exists() for folder in args.out.resolve().parents):
        print("Use a private output directory outside Git.", file=sys.stderr)
        return 3
    args.out.mkdir(mode=0o700, parents=False, exist_ok=False)
    env = {
        k: v
        for k, v in os.environ.items()
        if k
        not in (
            "DISPLAY",
            "XAUTHORITY",
            "WAYLAND_DISPLAY",
            "PWDEBUG",
            "DEBUG",
            "PW_TEST_CONNECT_WS_ENDPOINT",
        )
    }
    code = "import sys,runpy;name=sys.argv.pop(1);runpy.run_path(name)['worker']()"
    cmd = [
        "xvfb-run",
        "-a",
        "--server-args",
        f"-screen 0 {args.width}x{args.height}x24 -nolisten tcp",
        sys.executable,
        "-I",
        "-B",
        "-c",
        code,
        str(Path(__file__).resolve()),
        *sys.argv[1:],
    ]
    with subprocess.Popen(
        cmd,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    ) as proc:
        try:
            result = proc.wait(timeout=args.seconds)
        except BaseException as exc:
            assert proc.stdin is not None
            proc.stdin.close()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                stop_group(proc)
            if not isinstance(
                exc, (InterruptedError, KeyboardInterrupt, subprocess.TimeoutExpired)
            ):
                raise
            print(
                "Walk interrupted or timed out. Treat output as incomplete.",
                file=sys.stderr,
            )
            return 3
    if result:
        print(
            "Incomplete walk. Check the browser, display, recorder and last verified step. Keep partial output private.",
            file=sys.stderr,
        )
        return 3
    print("Capture finalized. Check timing, content, roles and delivery separately.")
    return 0


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGHUP, interrupted)
    raise SystemExit(main())
