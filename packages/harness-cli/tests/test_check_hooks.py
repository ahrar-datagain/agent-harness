"""A user can see and pin every hook that can change the test result."""

import sys

import pytest

from .test_check_imports import runtime
from .test_check_platform import terminal_command
from .test_leak_cli import Repo
from .test_project_resolution import checkout as checkout
from .test_project_resolution import configure


def approve_hook_project(checkout: Repo) -> str:
    configure(checkout)
    code, text = terminal_command(checkout, "check", "approve")
    assert code == 0 and b"Approved locally." in text
    return text.decode()


def check_and_read(checkout: Repo, code: int) -> str:
    _, text = checkout.call([sys.executable, "-m", "harness_cli", "check"], ok=code)
    _, status = checkout.call([sys.executable, "-m", "harness_cli", "status"])
    return text + status


@pytest.mark.parametrize("event", ["replace", "wrapper", "parameter"])
def test_new_hook_is_a_changed_suite_even_if_pytest_passes(
    checkout: Repo, event: str
) -> None:
    (checkout.root / "tests/sub").mkdir(parents=True)
    file = "tests/sub/test_example.py"
    source = """import pytest
@pytest.mark.parametrize('x',[1,2])
def test_one(x): assert x>0
"""
    if event != "parameter":
        source = "def test_one(): assert True\n"
    checkout.add(file, source)
    checkout.add("pytest.ini", "[pytest]\ntestpaths=tests\n")
    approve_hook_project(checkout)
    path = "tests/sub/conftest.py" if event != "parameter" else "conftest.py"
    hook = {
        "replace": """import pytest
def pytest_pycollect_makeitem(collector,name,obj):
    if name=='test_one': return pytest.Function.from_parent(collector,name=name,callobj=lambda:None)
""",
        "wrapper": """import pytest
@pytest.hookimpl(tryfirst=True,wrapper=True)
def pytest_itemcollected(item):
    item.obj=lambda **kwargs:None
    return (yield)
""",
        "parameter": """def pytest_pyfunc_call(pyfuncitem):
    pyfuncitem.funcargs['x']=1
""",
    }[event]
    checkout.add(path, hook)
    checkout.add(file, source.replace("x>0", "x==1").replace("True", "False"))
    checkout.commit()
    output = check_and_read(checkout, 3)
    assert output.count("The suite changed.") == 2 and output.count(path) >= 2
    assert "2 of 2 passed" not in output


def test_nested_hooks_are_shown_pinned_and_named_if_removed(checkout: Repo) -> None:
    (checkout.root / "tests/sub").mkdir(parents=True)
    path = "tests/sub/conftest.py"
    source = "def pytest_runtest_makereport(item,call): pass\n"
    checkout.add(path, source)
    checkout.add("tests/sub/test_one.py", "def test_one():pass\n")
    approved = approve_hook_project(checkout)
    assert path in approved and "pytest_runtest_makereport" in approved
    checkout.add(path, source + "# fixture edit\n")
    checkout.commit()
    text = check_and_read(checkout, 3)
    assert path in text and "The suite changed." in text
    checkout.git("rm", "-q", "--", path)
    checkout.commit()
    assert path in check_and_read(checkout, 3)


def test_new_nested_fixtures_without_hooks_do_not_need_approval(checkout: Repo) -> None:
    (checkout.root / "tests/sub").mkdir(parents=True)
    checkout.add("tests/sub/test_one.py", "def test_one():pass\n")
    approve_hook_project(checkout)
    checkout.add(
        "tests/sub/conftest.py",
        """import pytest
@pytest.fixture
def example(): return 42
""",
    )
    checkout.commit()
    assert "1 of 1 passed." in check_and_read(checkout, 0)


def test_plugin_added_and_removed_during_a_test_is_a_gap(checkout: Repo) -> None:
    checkout.add(
        "test_demo.py",
        """class Late:
    def pytest_runtest_logreport(self,report):pass
def test_one(request):
    manager=request.config.pluginmanager
    plugin=Late()
    manager.register(plugin,'late')
    manager.unregister(plugin)
""",
    )
    approve_hook_project(checkout)
    text = check_and_read(checkout, 3)
    assert text.count("The pytest plugins changed during the run.") == 2


def install_plugin(checkout: Repo, version: str) -> None:
    location = checkout.home / f"source-{version}"
    package = location / "src/example_reporter"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("def pytest_runtest_logreport(report):pass\n")
    (location / "pyproject.toml").write_text(f"""[build-system]
requires=["uv_build>=0.13.7,<0.14"]
build-backend="uv_build"
[project]
name="example-reporter"
version="{version}"
[project.entry-points.pytest11]
example_reporter="example_reporter"
""")
    checkout.call(
        [
            "uv",
            "--offline",
            "--no-config",
            "pip",
            "install",
            "--python",
            str(checkout.home / "runtime/bin/python"),
            str(location),
        ]
    )


def test_installed_plugin_added_and_upgraded_requires_one_new_review(
    checkout: Repo,
) -> None:
    runtime(checkout)
    checkout.add("test_demo.py", "def test_one():pass\n")
    approve_hook_project(checkout)
    install_plugin(checkout, "1.0")
    assert "example-reporter" in check_and_read(checkout, 3)
    code, screen = terminal_command(checkout, "check", "approve")
    assert code == 0 and b"example-reporter" in screen and b"1.0" in screen
    assert "1 of 1 passed." in check_and_read(checkout, 0)
    install_plugin(checkout, "1.1")
    changed = check_and_read(checkout, 3)
    assert "example-reporter" in changed and "1.0" in changed and "1.1" in changed
    checkout.call(
        [
            "uv",
            "--offline",
            "--no-config",
            "pip",
            "uninstall",
            "--python",
            str(checkout.home / "runtime/bin/python"),
            "example-reporter",
        ]
    )
    removed = check_and_read(checkout, 3)
    assert "example-reporter" in removed and "The suite changed." in removed


def test_reported_only_source_has_a_remedy(checkout: Repo) -> None:
    checkout.add(
        "helper.py",
        """def test_imported(): pass
def wrapper(fn):
    def inner():return fn()
    return inner
""",
    )
    checkout.add(
        "test_demo.py",
        """from helper import test_imported,wrapper
@wrapper
def test_wrapped(): pass
def test_local(): pass
""",
    )
    text = approve_hook_project(checkout)
    assert (
        "test_imported (reported only" in text and "test_wrapped (reported only" in text
    )
    assert "own test file" in text and "functools.wraps" in text
    result = check_and_read(checkout, 0)
    assert (
        "1 of 1 observed tests passed." in result
        and "2 reported passed without observation." in result
    )


@pytest.mark.parametrize("wrapped", [False, True])
def test_imported_hook_implementation_is_reviewed_even_when_import_is_unchanged(
    checkout: Repo,
    wrapped: bool,
) -> None:
    prefix = ""
    if wrapped:
        checkout.add(
            "decor.py",
            "from functools import wraps\ndef trace(fn):\n"
            "    @wraps(fn)\n    def run(pyfuncitem):return fn(pyfuncitem)\n    return run\n",
        )
        prefix = "from decor import trace\n@trace\n"
    checkout.add(
        "hook_source.py", prefix + "def pytest_pyfunc_call(pyfuncitem): pass\n"
    )
    checkout.add("conftest.py", "from hook_source import pytest_pyfunc_call\n")
    checkout.add("test_demo.py", "def test_real(): pass\n")
    screen = approve_hook_project(checkout)
    checkout.add(
        "hook_source.py",
        prefix + "def pytest_pyfunc_call(pyfuncitem):\n    return None\n",
    )
    checkout.commit()
    text = check_and_read(checkout, 3)
    assert text.count("The suite changed.") == 2 and text.count("hook_source.py") >= 2
    assert "hook_source.py" in screen
    if wrapped:
        assert "decor.py" in screen
