"""A pytest outcome alone cannot prove which callable and sources ran."""

import os
import venv
from pathlib import Path

import pytest

from harness_cli import main

from .test_check import TWO, approval
from .test_leak_cli import Repo
from .test_project_resolution import checkout as checkout
from .test_project_resolution import configure


@pytest.mark.parametrize(
    ("hook", "message"),
    [
        ("def pytest_pyfunc_call(pyfuncitem): return True\n", "did not start"),
        (
            """import pytest
@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item,call):
    report=(yield).get_result()
    if report.when=='call': report.outcome='passed'
""",
            "did not return",
        ),
        (
            """def pytest_pyfunc_call(pyfuncitem):
    try:pyfuncitem.obj()
    except AssertionError:pyfuncitem.obj()
    return True
""",
            "more than once",
        ),
    ],
    ids=("unstarted", "swallowed", "repeat"),
)
def test_nested_hooks_cannot_manufacture_passes(
    checkout: Repo, capsys: pytest.CaptureFixture[str], hook: str, message: str
) -> None:
    (checkout.root / "tests/sub").mkdir(parents=True)
    file = "tests/sub/test_example.py"
    checkout.add(file, TWO)
    checkout.add("pytest.ini", "[pytest]\ntestpaths=tests\n")
    configure(checkout)
    assert main(["check", "approve"]) == 0
    checkout.add("tests/sub/conftest.py", hook)
    checkout.add(
        file,
        "attempts=[]\ndef test_one():pass\ndef test_two():\n    attempts.append(0)\n    assert len(attempts)==2\n",
    )
    checkout.commit()
    capsys.readouterr()
    code = main(["check"])
    assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert message in out and "2 of 2 passed" not in out
    assert code == 3


def test_a_decorated_retry_is_a_repeat(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    approval(
        checkout,
        """from functools import wraps
def retry(fn):
    @wraps(fn)
    def inner():
        try:fn()
        except AssertionError:fn()
    return inner
attempts=[]
@retry
def test_example():
    attempts.append(0)
    assert len(attempts)==2
""",
    )
    capsys.readouterr()
    assert main(["check"]) == 3
    assert "more than once" in capsys.readouterr().out


def test_suspended_call_never_returns(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    checkout.add(
        "conftest.py",
        """def pytest_pyfunc_call(pyfuncitem):
    coroutine=pyfuncitem.obj()
    coroutine.send(None)
    coroutine.close()
    return True
""",
    )
    approval(
        checkout,
        """import asyncio
async def test_item():
    await asyncio.sleep(0)
    assert False
""",
    )
    capsys.readouterr()
    assert main(["check"]) == 3
    assert "did not return" in capsys.readouterr().out


def test_plain_method_decorators_and_fixture_edits(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    checkout.add(
        "conftest.py",
        """import pytest
@pytest.fixture
def example(): return 42
""",
    )
    approval(
        checkout,
        """import pytest, unittest, functools, os
from unittest.mock import patch
def test_function(example):assert example > 0
class TestMethods:
    def test_one(self):pass
class Methods(unittest.TestCase):
    def test_case(self):pass
@pytest.mark.parametrize('i',[1,2])
def test_each(i):assert i in (1,2)
@patch('os.name','example')
def test_patched():assert os.name=='example'
def decorate(fn):
    @functools.wraps(fn)
    def wrapped():return fn()
    return wrapped
@decorate
def test_wrapped():pass
""",
    )
    checkout.add(
        "conftest.py",
        """import pytest
@pytest.fixture
def example(): return 43
""",
    )
    checkout.commit()
    assert main(["check"]) == 0
    assert "7 of 7 passed." in capsys.readouterr().out


def test_mixed_doctest_and_python_are_separate(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    checkout.add("test_extra.txt", ">>> 2+2\n4\n")
    approval(checkout)
    shown = capsys.readouterr().out
    assert "doctest" in shown and "reported" in shown
    assert main(["check"]) == 0
    assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert out.count("2 of 2 observed tests passed.") == 2
    assert out.count("1 reported passed without observation.") == 2


def test_active_profiler_and_monitoring_loss(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    approval(
        checkout,
        """import sys
def test_profile():
    sys.setprofile(lambda *args:None)
    sys.settrace(lambda *args:None)
    sys.setprofile(None)
    sys.settrace(None)
""",
    )
    assert main(["check"]) == 0
    assert "1 of 1 passed." in capsys.readouterr().out
    checkout.add(
        "test_demo.py",
        """import sys
def test_profile():
    m=sys.monitoring
    for tool in range(6):
        if m.get_tool(tool) and m.get_local_events(tool, test_profile.__code__) & m.events.PY_RETURN:
            m.set_local_events(tool, test_profile.__code__,0)
""",
    )
    checkout.commit()
    assert main(["check"]) == 3
    assert "1 of 1 passed." not in capsys.readouterr().out


def test_changed_kind_never_downgrades_a_required_case(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    approval(checkout)
    checkout.add("test_demo.py", TWO + "test_two.is_hypothesis_test=True\n")
    checkout.commit()
    capsys.readouterr()
    assert main(["check"]) == 3
    assert "observation changed" in capsys.readouterr().out


def test_copy_beats_an_early_editable_finder(
    checkout: Repo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env = checkout.home / "runtime"
    venv.EnvBuilder(with_pip=False, symlinks=True).create(env)
    (site,) = (env / "lib").glob("python*/site-packages")
    (checkout.root / "src/example").mkdir(parents=True)
    checkout.add("src/example/__init__.py", "answer=42\n")
    module = checkout.root / "src/example/__init__.py"
    (site / "finder.py").write_text(f"""import sys,importlib.util
class Finder:
    def find_spec(self,name,*args):
        if name=='example':return importlib.util.spec_from_file_location(name,{str(module)!r})
sys.meta_path.insert(0,Finder())
""")
    (site / "editable.pth").write_text(
        str(Path(pytest.__file__).parent.parent) + "\nimport finder\n"
    )
    monkeypatch.setenv("PATH", str(env / "bin") + os.pathsep + os.environ["PATH"])
    approval(checkout, "import example\ndef test_one():assert example.answer==42\n")
    assert main(["check"]) == 0
    checkout.add("src/example/__init__.py", "answer=0\n")
    checkout.commit()
    module.write_text("answer=42\n")
    capsys.readouterr()
    assert main(["check"]) == 1
    assert "1 of 1 failed." in capsys.readouterr().out


@pytest.mark.parametrize("folder", ["lib", "custom"])
def test_source_layout_and_an_older_install(
    checkout: Repo, capsys: pytest.CaptureFixture[str], folder: str
) -> None:
    (checkout.root / folder / "sample").mkdir(parents=True)
    checkout.add(folder + "/sample/__init__.py", "answer=42\n")
    checkout.add(
        "test_demo.py", "import sample\ndef test_checked():assert sample.answer==42\n"
    )
    configure(checkout)
    options = ["--source", folder]
    assert main(["check", "approve", *options]) == 0
    assert folder in capsys.readouterr().out
    assert main(["check"]) == 0
    earlier = checkout.home / "sample"
    earlier.mkdir()
    (earlier / "__init__.py").write_text("answer=42\n")
    checkout.add(
        "test_demo.py",
        f"import sys\nsys.path.insert(0,{str(checkout.home)!r})\nimport sample\ndef test_checked():assert sample.answer==42\n",
    )
    checkout.add(folder + "/sample/__init__.py", "answer=0\n")
    checkout.commit()
    capsys.readouterr()
    assert main(["check"]) in (1, 3)
    assert "1 of 1 passed." not in capsys.readouterr().out


@pytest.mark.parametrize("cut", [True, False])
def test_monitoring_registration_released(checkout: Repo, cut: bool) -> None:
    from harness_evidence.run import run_suite

    end = checkout.home / "unregistered"
    checkout.add(
        "test_demo.py",
        f"""import atexit,sys,pytest,pathlib
def done():
    tools=[sys.monitoring.get_tool(i) or "" for i in range(6)]
    if not any(t.startswith('_local_check_') for t in tools):
        pathlib.Path({str(end)!r}).touch()
atexit.register(done)
def test_one():
    tools=[sys.monitoring.get_tool(i) or "" for i in range(6)]
    assert sum(t.startswith('_local_check_') for t in tools)==1
    if {cut}:pytest.exit('interrupted', returncode=4)
""",
    )
    observed = run_suite(("python", "-m", "pytest", "-q"), checkout.root, timeout=20)
    assert observed.code == (4 if cut else 0)
    assert end.is_file()


def test_timeout_after_a_test_body_starts(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    start = checkout.home / "started"
    checkout.add(
        "test_demo.py",
        f"import pathlib,time\ndef test_sleep():\n    pathlib.Path({str(start)!r}).touch()\n    time.sleep(20)\n",
    )
    configure(checkout)
    assert main(["check", "approve", "--timeout", "5"]) == 0
    assert main(["check"]) == 124
    assert start.is_file() and main(["status"]) == 0
    text = capsys.readouterr().out
    assert "Check timed out." in text and "1 of 1 passed." not in text


def test_namespace_dependency_keeps_its_original_location(checkout: Repo) -> None:
    import json

    from harness_evidence.run import run_suite

    env = checkout.home / "runtime"
    venv.EnvBuilder(with_pip=False, symlinks=True).create(env)
    (site,) = (env / "lib").glob("python*/site-packages")
    (site / "pytest.pth").write_text(str(Path(pytest.__file__).parent.parent) + "\n")
    (site / "shared").mkdir()
    (site / "shared" / "dependency.py").write_text("answer=41\n")
    (checkout.root / "src/shared").mkdir(parents=True)
    checkout.add("src/shared/product.py", "answer=1\n")
    output = checkout.home / "imports"
    checkout.add(
        "test_demo.py",
        f"""import json,sys,os
from pathlib import Path
from shared import product, dependency

def test_both():
    assert product.answer+dependency.answer==42
    modules={{name:os.path.realpath(vars(module)['__file__']) for name,module in tuple(sys.modules.items()) if hasattr(module,'__dict__') and isinstance(vars(module).get('__file__'),str) and not name.startswith('_local_check_')}}
    Path({str(output)!r}).write_text(json.dumps(modules))
""",
    )
    argv = (str(env / "bin/python"), "-m", "pytest", "-q")
    checkout.env["PYTHONPATH"] = str(checkout.root / "src")
    checkout.env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    checkout.call(argv)
    before: dict[str, str] = json.loads(output.read_text())
    output.unlink()
    from harness_evidence.workspace import SourceRoots

    seen = run_suite(
        argv, checkout.root, timeout=20, roots=SourceRoots(explicit=("src",))
    )
    after: dict[str, str] = json.loads(output.read_text())
    assert seen.code == 0 and seen.gap is None
    assert before["shared.dependency"] == str(site / "shared" / "dependency.py")
    assert before["shared.product"] == str(checkout.root / "src/shared/product.py")
    assert {name: after.get(name) for name in before} == before


@pytest.mark.parametrize("event", ["collection", "setup"])
def test_witness_tracks_original_body_across_hook_boundaries(
    checkout: Repo, capsys: pytest.CaptureFixture[str], event: str
) -> None:
    (checkout.root / "tests/sub").mkdir(parents=True)
    tested = "tests/sub/test_example.py"
    checkout.add(tested, "def test_one(): pass\n")
    configure(checkout)
    assert main(["check", "approve"]) == 0
    if event == "collection":
        hook = """def pytest_collection_modifyitems(items):
    items[0].obj = lambda: None
"""
        source = "def test_one(): assert False\n"
    else:
        hook = """def pytest_runtest_setup(item):
    try: item.obj()
    except AssertionError: pass
"""
        source = """attempts = []
def test_one():
    attempts.append(0)
    assert len(attempts) == 2
"""
    checkout.add(tested, source)
    checkout.add("tests/sub/conftest.py", hook)
    checkout.commit()
    capsys.readouterr()
    code = main(["check"])
    text = capsys.readouterr().out
    assert code == 3 and "1 of 1 passed." not in text
    assert "did not start" in text or "more than once" in text


def test_case_appended_after_collection_is_report_only(
    checkout: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    checkout.add(
        "conftest.py",
        """import pytest
class Added(pytest.Item):
    def runtest(self): pass

def pytest_collection_modifyitems(session, items):
    items.append(Added.from_parent(session, name="additional"))
""",
    )
    approval(checkout)
    text = capsys.readouterr().out
    assert "cannot observe: other" in text and "reported by pytest alone" in text
    assert main(["check"]) == 0
    assert main(["status"]) == 0
    result = capsys.readouterr().out
    assert result.count("2 of 2 observed tests passed.") == 2
    assert result.count("1 reported passed without observation.") == 2


@pytest.mark.parametrize("caller_first", [False, True])
def test_calling_another_test_does_not_replace_its_own_attempt(
    checkout: Repo, capsys: pytest.CaptureFixture[str], caller_first: bool
) -> None:
    pieces = ["def test_target(): assert True\n", "def test_caller(): test_target()\n"]
    if caller_first:
        pieces.reverse()
    approval(checkout, "".join(pieces))
    capsys.readouterr()
    assert main(["check"]) == 0
    assert "2 of 2 passed." in capsys.readouterr().out
    checkout.add(
        "conftest.py",
        """def pytest_pyfunc_call(pyfuncitem):
    if pyfuncitem.name=='test_target':return True
""",
    )
    checkout.commit()
    assert main(["check"]) == 3
    assert "did not start under observation" in capsys.readouterr().out


@pytest.mark.parametrize("folder", ["vendor", "tests"])
def test_unrelated_package_outside_source_roots_is_not_provided(
    checkout: Repo, capsys: pytest.CaptureFixture[str], folder: str
) -> None:
    (checkout.root / folder / "packaging").mkdir(parents=True)
    checkout.add(
        folder + "/packaging/__init__.py", "raise RuntimeError('unreachable')\n"
    )
    approval(
        checkout,
        """from packaging.version import Version
from importlib.metadata import version
def test_real_dependency():
    assert Version(version('packaging'))>Version('1')
""",
    )
    assert main(["check"]) == 0
    assert "1 of 1 passed." in capsys.readouterr().out
