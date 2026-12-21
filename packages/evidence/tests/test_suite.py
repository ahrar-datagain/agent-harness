"""Exercise the actual interpreter boundary, including the first pytest imports."""

import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from harness_core.processes import finish_group
from harness_evidence.run import run_suite

LAUNCH = [sys.executable, "-I", "-m", "harness_evidence.suite"]
PYTEST = [sys.executable, "-m", "pytest"]
ROOT = Path(__file__).resolve().parents[3]
PROBE = """
import json, os, tempfile
from pathlib import Path

def mark(stage):
    home = Path.home()
    temp = Path(tempfile.gettempdir())
    bad = [k for k in os.environ if k.startswith(
        ('XDG_', 'T3CODE_', 'CODEX_', 'CLAUDE_', 'ANTIGRAVITY_', 'HARNESS_', 'GIT_', 'UV_', 'PIP_'))]
    with open('seen', 'a') as log:
        print(json.dumps([stage, str(home), str(temp), bad]), file=log)
    assert temp == Path(os.environ['TMPDIR']) == Path(os.environ['TMP']) == Path(os.environ['TEMP'])
    assert home.stat().st_mode & 0o777 == temp.stat().st_mode & 0o777 == 0o700
    (home / 'touch').touch()
"""


def polluted(root: Path) -> dict[str, str]:
    outside = root / "outside"
    outside.mkdir(mode=0o700)
    env = os.environ.copy()
    for name in (
        "HOME TMPDIR TMP TEMP XDG_CONFIG_HOME XDG_CACHE_HOME XDG_DATA_HOME "
        "XDG_STATE_HOME XDG_RUNTIME_DIR XDG_UNEXPECTED T3CODE_HOME T3CODE_THREAD_ID "
        "CLAUDE_CONFIG_DIR CODEX_HOME ANTIGRAVITY_HOME HARNESS_CHECKOUT "
        "GIT_CONFIG_GLOBAL PIP_CACHE_DIR UV_CACHE_DIR npm_config_cache"
    ).split():
        env[name] = str(outside)
    return env


def invoke(root: Path, argv: list[str]) -> subprocess.CompletedProcess[bytes]:
    with subprocess.Popen(
        argv,
        cwd=root,
        env=polluted(root),
        start_new_session=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    ) as process:
        try:
            output, _ = process.communicate(timeout=45)
            return subprocess.CompletedProcess(argv, process.returncode, output)
        finally:
            if process.poll() is None:
                finish_group(process)


def test_explicit_disk_parent_owns_only_one_root(tmp_path: Path) -> None:
    parent = tmp_path / "space in base"
    parent.mkdir()
    keep = parent / "keep"
    keep.touch()
    code = """from pathlib import Path
import tempfile, os
root = Path.home().parent
assert root.parent == Path('space in base').resolve()
assert root.stat().st_mode & 0o777 == 0o700
assert Path(tempfile.gettempdir()).parent == root
assert 'XDG_CACHE_HOME' not in os.environ
"""
    result = invoke(
        tmp_path,
        [*LAUNCH, "--temp-root", str(parent), "--", sys.executable, "-c", code],
    )
    assert result.returncode == 0, result.stdout
    assert list(parent.iterdir()) == [keep]


def test_refuse_memory_backed_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from harness_evidence import suite

    def memory(_: Path) -> str:
        return "tmpfs"

    monkeypatch.setattr("harness_core.suite_home.filesystem_type", memory)
    monkeypatch.setattr(
        sys,
        "argv",
        ["suite", "--temp-root", str(tmp_path), "--", sys.executable, "-c", "pass"],
    )
    with pytest.raises(SystemExit) as exc:
        suite.main()
    assert exc.value.code == 2
    assert "disk-backed" in capsys.readouterr().err
    assert not list(tmp_path.iterdir())


def test_tmpdir_diagnostic_precedes_fixtures(tmp_path: Path) -> None:
    shutil.copyfile(ROOT / "conftest.py", tmp_path / "conftest.py")
    (tmp_path / "test_local.py").write_text("def test_local(): pass\n")
    code = """import os, pytest
os.environ.pop("TMPDIR")
raise SystemExit(pytest.main(["-q"]))
"""
    result = invoke(tmp_path, [*LAUNCH, "--", sys.executable, "-c", code])
    assert result.returncode == pytest.ExitCode.USAGE_ERROR, result.stdout
    assert b"private TMPDIR" in result.stdout and b"KeyError" not in result.stdout


def test_named_inputs_are_private_and_case_scoped(tmp_path: Path) -> None:
    shutil.copyfile(ROOT / "conftest.py", tmp_path / "conftest.py")
    (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = --strict-markers\n")
    cache = tmp_path / "seed"
    cache.mkdir()
    (cache / "CACHEDIR.TAG").touch()
    (cache / "wheel").write_text("seed")
    (cache / "relative").symlink_to("wheel")
    (cache / "absolute").symlink_to(cache / "wheel")
    module = tmp_path / "playwright"
    module.mkdir()
    (module / "package.json").write_text('{"name":"playwright-core"}')
    binary = tmp_path / "chrome"
    binary.touch(mode=0o700)
    cli = tmp_path / "packages/harness-cli/tests"
    cli.mkdir(parents=True)
    (cli / "test_release_check.py").write_text("""
import os
from pathlib import Path

def test_isolated_wheels_and_resource_shadow(request):
    assert request.node.get_closest_marker("suite_resource").args == ("wheels",)
    assert 'HARNESS_PLAYWRIGHT_MODULE' not in os.environ
    source = Path(os.environ["UV_CACHE_DIR"]) / 'wheel'
    assert source.read_text() == 'seed'
    assert source.is_relative_to(Path.home())
    assert source.with_name('relative').resolve() == source
    assert source.with_name('absolute').resolve() == source
    source.write_text('mutated')

def test_innocent():
    for key in ('UV_CACHE_DIR','HARNESS_PLAYWRIGHT_MODULE','HARNESS_CHROME_BIN'):
        assert key not in os.environ
""")
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_walkthrough_origins.py").write_text("""
import os
import pytest
from pathlib import Path

@pytest.mark.parametrize('param', [False, True])
def test_configured_absolute_version_url(request, param):
    assert request.node.get_closest_marker("suite_resource").args == ("browser",)
    assert 'UV_CACHE_DIR' not in os.environ
    assert Path(os.environ['HARNESS_PLAYWRIGHT_MODULE']) == Path.cwd()/'playwright'
    assert Path(os.environ['HARNESS_CHROME_BIN']) == Path.cwd()/'chrome'
""")
    result = invoke(
        tmp_path,
        [
            *LAUNCH,
            "--wheel-cache",
            str(cache),
            "--browser-module",
            str(module),
            "--chrome-bin",
            str(binary),
            "--",
            *PYTEST,
            "-q",
        ],
    )
    assert result.returncode == 0 and b"4 passed" in result.stdout, result.stdout
    assert (cache / "wheel").read_text() == "seed"


def test_cache_link_cannot_write_back_to_the_seed(tmp_path: Path) -> None:
    shutil.copyfile(ROOT / "conftest.py", tmp_path / "conftest.py")
    cache = tmp_path / "seed"
    cache.mkdir()
    (cache / "CACHEDIR.TAG").touch()
    canary = tmp_path / "canary"
    canary.write_text("unchanged")
    (cache / "wheel").symlink_to(canary)
    cli = tmp_path / "packages/harness-cli/tests"
    cli.mkdir(parents=True)
    (cli / "test_release_check.py").write_text("""
import os
from pathlib import Path

def test_isolated_wheels_and_resource_shadow():
    (Path(os.environ["UV_CACHE_DIR"]) / 'wheel').write_text('modified')
""")
    result = invoke(
        tmp_path, [*LAUNCH, "--wheel-cache", str(cache), "--", *PYTEST, "-q"]
    )
    assert canary.read_text() == "unchanged"
    assert result.returncode and b"cache link" in result.stdout, result.stdout


def test_unreviewed_input_fails_at_collection(tmp_path: Path) -> None:
    shutil.copyfile(ROOT / "conftest.py", tmp_path / "conftest.py")
    (tmp_path / "test_local.py").write_text("""
import pytest
@pytest.mark.suite_resource('wheels')
def test_unreviewed(): pass
""")
    result = invoke(tmp_path, [*LAUNCH, "--", *PYTEST, "--collect-only"])
    assert result.returncode == pytest.ExitCode.USAGE_ERROR, result.stdout
    assert b"Unreviewed" in result.stdout


@pytest.mark.parametrize("entry", ["launcher", "module", "console"])
def test_private_before_collection(tmp_path: Path, entry: str) -> None:
    shutil.copyfile(ROOT / "conftest.py", tmp_path / "conftest.py")
    (tmp_path / "probe.py").write_text(PROBE)
    (tmp_path / "plugin.py").write_text("from probe import mark\nmark('plugin')\n")
    (tmp_path / "sitecustomize.py").write_text("from probe import mark\nmark('site')\n")
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    folder = tmp_path / "tests"
    folder.mkdir()
    (folder / "conftest.py").write_text("""
import pytest
from probe import mark
mark('conftest')

@pytest.fixture
def ready():
    mark('fixture')
""")
    (folder / "test_inner.py").write_text(
        "import subprocess, sys\nfrom probe import mark\nmark('import')\n"
        "def test_inner(ready):\n"
        "    mark('case')\n"
        "    subprocess.run([sys.executable, '-c', \"from probe import mark; mark('child')\"], timeout=10, check=True)\n"
        "def test_next(): mark('next')\n"
        "def test_filtered(): assert False\n"
    )
    args = ["-q", "-k", "not filtered", "tests"]
    if entry == "launcher":
        # Load the real site machinery from this synthetic script directory.
        (tmp_path / "start.py").write_text(
            "import site, sys\nsite.main()\nimport pytest\n"
            "raise SystemExit(pytest.main(['-p', 'plugin', *sys.argv[1:]]))\n"
        )
        cmd = [*LAUNCH, "--", sys.executable, "-S", "start.py"]
    else:
        cmd = (
            PYTEST
            if entry == "module"
            else [str(Path(sys.executable).with_name("pytest"))]
        )
    result = invoke(tmp_path, [*cmd, *args])
    assert result.returncode == 0 and b"2 passed" in result.stdout, result.stdout
    records = [json.loads(row) for row in (tmp_path / "seen").read_text().splitlines()]
    stages = ["conftest", "import", "fixture", "case", "child", "next"]
    if entry == "launcher":
        stages[:0] = ["site", "plugin"]
    assert [r[0] for r in records] == stages
    assert all(not bad for _, _, _, bad in records), records
    assert records[-4][1:] == records[-3][1:] == records[-2][1:]
    assert records[-1][1] != records[-2][1]
    assert all(
        not Path(p).exists() for _, home, temp, _ in records for p in (home, temp)
    )
    assert not list((tmp_path / "outside").iterdir())
    assert not (tmp_path / ".pytest_cache").exists()


def test_observed_run_keeps_its_event_pipe(tmp_path: Path) -> None:
    shutil.copyfile(ROOT / "conftest.py", tmp_path / "conftest.py")
    (tmp_path / "test_local.py").write_text("def test_local(): pass\n")
    result = run_suite((*PYTEST, "-q"), tmp_path, timeout=30, diagnostics=True)
    assert result.code == 0 and result.report is not None, result


def test_pytest_startup_does_not_load_workspace_analysis(tmp_path: Path) -> None:
    script = """import sys
from harness_core import suite_home
assert not suite_home.entered()
assert 'harness_evidence.workspace' not in sys.modules
assert 'harness_core.skills' not in sys.modules
"""
    result = invoke(tmp_path, [sys.executable, "-I", "-c", script])
    assert result.returncode == 0, result.stdout


def test_embedded_pytest_explains_how_to_run(tmp_path: Path) -> None:
    shutil.copyfile(ROOT / "conftest.py", tmp_path / "conftest.py")
    (tmp_path / "test_local.py").write_text("def test_local(): pass\n")
    script = "import pytest; raise SystemExit(pytest.main(['-q', 'test_local.py']))"
    result = invoke(tmp_path, [sys.executable, "-c", script])
    assert result.returncode == pytest.ExitCode.USAGE_ERROR, result.stdout
    assert b"harness_evidence.suite --" in result.stdout
    assert b"-m pytest -q test_local.py" in result.stdout


def test_basetemp_cannot_delete_a_callers_directory(tmp_path: Path) -> None:
    shutil.copyfile(ROOT / "conftest.py", tmp_path / "conftest.py")
    (tmp_path / "test_local.py").write_text("def test_local(tmp_path): pass\n")
    base = tmp_path / "existing"
    base.mkdir()
    keep = base / "keep"
    keep.touch()
    result = invoke(tmp_path, [*PYTEST, "--basetemp", str(base)])
    assert keep.exists()
    assert result.returncode == pytest.ExitCode.USAGE_ERROR, result.stdout
    assert b"--basetemp" in result.stdout


def test_parallel_and_failure(tmp_path: Path) -> None:
    script = """import os, sys, time
from pathlib import Path
i = int(sys.argv[1])
Path(str(i)).write_text(os.environ['HOME'] + '\\n' + os.environ['TMPDIR'])
while not Path(str(1-i)).exists():
    time.sleep(.01)
raise SystemExit(i)
"""
    workers: list[subprocess.Popen[bytes]] = []
    try:
        for i in range(2):
            workers.append(
                subprocess.Popen(
                    [*LAUNCH, "--", sys.executable, "-c", script, str(i)],
                    cwd=tmp_path,
                    start_new_session=True,
                )
            )
        assert [p.wait(timeout=30) for p in workers] == [0, 1]
    finally:
        for p in workers:
            if p.poll() is None:
                finish_group(p)
    paths = [
        Path(p) for i in range(2) for p in (tmp_path / str(i)).read_text().splitlines()
    ]
    assert len(set(paths)) == 4 and all(not p.exists() for p in paths)


@pytest.mark.skipif(
    sys.platform != "linux", reason="Linux adopts orphaned grandchildren"
)
def test_long_run_reaps_orphans_before_exit(tmp_path: Path) -> None:
    fork = "import os; pid=os.fork(); os._exit(0) if pid == 0 else print(pid)"
    script = f"""import pathlib, subprocess, sys, time
pid = subprocess.check_output([sys.executable, '-c', {fork!r}], timeout=10).decode().strip()
end = time.monotonic() + 5
while pathlib.Path('/proc', pid).exists():
    assert time.monotonic() < end, 'adopted zombie still present'
    time.sleep(.05)
"""
    result = invoke(tmp_path, [*LAUNCH, "--", sys.executable, "-c", script])
    assert result.returncode == 0, result.stdout


@pytest.mark.parametrize("stop", ["exit", "timeout", "interrupt"])
def test_reap_before_cleanup(tmp_path: Path, stop: str) -> None:
    worker = """import fcntl, os, time
from pathlib import Path
with open('lock','w') as stream:
    fcntl.flock(stream, fcntl.LOCK_EX)
    Path('ready').write_text(os.environ['HOME'])
    time.sleep(60)
"""
    command = (
        "import pathlib, subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', {worker!r}])\n"
        "while not pathlib.Path('ready').exists(): time.sleep(.01)\n"
        + ("" if stop == "exit" else "time.sleep(60)\n")
    )
    limit = ["--timeout", "4"] if stop == "timeout" else []
    with subprocess.Popen(
        [*LAUNCH, *limit, "--", sys.executable, "-c", command],
        cwd=tmp_path,
        start_new_session=True,
    ) as proc:
        try:
            end = time.monotonic() + 20
            ready = tmp_path / "ready"
            while not ready.exists() or not ready.stat().st_size:
                assert proc.poll() is None and time.monotonic() < end
                time.sleep(0.01)
            if stop == "interrupt":
                proc.send_signal(signal.SIGTERM)
            assert (
                proc.wait(timeout=15)
                == {"exit": 0, "timeout": 124, "interrupt": 143}[stop]
            )
            with (tmp_path / "lock").open() as stream:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            assert not Path(ready.read_text()).exists()
        finally:
            if proc.poll() is None:
                finish_group(proc)
