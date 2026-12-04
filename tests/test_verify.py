"""Verify by failure class with P9, always in fresh containers (SPEC §5.1, §5.2, §6.1)."""

from __future__ import annotations

from pathlib import Path

import pytest

import benchmark.m1_filter as m1
from cifixer.executor import verify as v
from cifixer.executor.apply_patch import apply_patch
from cifixer.executor.container import run_in_container
from cifixer.executor.shell import ShellSession
from cifixer.schemas import Job
from cifixer.store.db import HostDB
from tests.conftest import REPO, unified

HUMAN_FIX = REPO / "benchmark" / "fixes" / "black-10.diff"
DRIVER = "blib2to3/pgen2/driver.py"


# ---- unit ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("cls", "applies"),
    [("code", True), ("test", True), ("dependency", False), ("environment", False)],
)
def test_p9_applies(cls: str, applies: bool) -> None:
    assert v.p9_applies(cls) is applies


def test_parser_is_shared_with_m1() -> None:
    assert m1.parse_failure_signature is v.parse_failure_signature
    assert m1.node_file is v.node_file


def test_unparsed_suite_failure_is_reported() -> None:
    assert v.suite_new_failures(2, "Segmentation fault\n", []) == ["<unparsed: exit 2>"]


def test_suite_baseline_failures_are_not_new() -> None:
    out = (Path(__file__).parent / "fixtures" / "outputs" / "unittest.txt").read_text("utf-8")
    ids = sorted(t for t, _ in v.parse_failure_signature(out))
    assert ids
    assert v.suite_new_failures(1, out, ids) == []
    assert v.suite_new_failures(1, out, ids[1:]) == ids[:1]
    assert v.suite_new_failures(0, "OK\n", []) == []


def test_split_diff_test_files_only() -> None:
    diff = (
        "diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n@@ -1 +1 @@\n-x\n+y\n"
        "diff --git a/tests/test_a.py b/tests/test_a.py\nnew file mode 100644\n--- /dev/null\n"
        "+++ b/tests/test_a.py\n@@ -0,0 +1 @@\n+def test_a(): pass\n"
    )
    assert v.test_file_hunks(diff) == diff[diff.index("diff --git a/tests") :]
    assert v.test_file_hunks("") == ""


# ---- docker -------------------------------------------------------------------------------------


def _comment_only_patch(s: ShellSession) -> str:
    src = run_in_container(s.container, ["cat", "--", DRIVER], timeout_s=30).stdout
    return unified(DRIVER, src, src + "# cosmetic change, not a fix\n")


@pytest.mark.docker
def test_verify_human_fix(make_session, host_db: HostDB) -> None:
    s = make_session()
    assert apply_patch(s, HUMAN_FIX.read_text(encoding="utf-8")).applied
    res = v.verify(s, "code", [])
    assert res.original_cmd_pass is True
    assert res.suite_new_failures == []
    assert res.p9 == v.P9Result(True, True, {})
    assert res.violations == []
    assert len(host_db.audit_events(kind="container_launched")) == 3  # session, -verify, -orig


@pytest.mark.docker
def test_p9_blocks_non_fix(make_session, host_db: HostDB) -> None:
    s = make_session()
    assert apply_patch(s, _comment_only_patch(s)).applied
    res = v.verify(s, None, [])
    assert res.original_cmd_pass is False
    assert res.p9 is not None and res.p9.passes_after is False and res.p9.fails_before is True
    assert [x.rule for x in res.violations] == ["P9"]
    assert len(host_db.audit_events(kind="p9_failed")) == 1


@pytest.mark.docker
def test_dependency_class_exempt(make_session, docker_job: Job) -> None:
    dep_job = docker_job.model_copy(update={"failure_class_hint": "dependency"})
    s = make_session(job=dep_job)
    assert apply_patch(s, _comment_only_patch(s)).applied
    res = v.verify(s, "code", [])
    assert res.p9 is None
    assert res.violations == []
    assert res.original_cmd_pass is False


@pytest.mark.docker
def test_agent_class_ignored(make_session, host_db: HostDB) -> None:
    s = make_session()
    assert apply_patch(s, _comment_only_patch(s)).applied
    res = v.verify(s, "dependency", [])
    assert res.p9 is not None
    assert [x.rule for x in res.violations] == ["P9"]
    logged = host_db.audit_events(kind="agent_failure_class")
    assert logged and logged[0].detail["agent_failure_class"] == "dependency"
    assert logged[0].detail["manifest_failure_class"] == "code"


# The fixed logic from black-10's human fix, planted outside the repo: plant.py copies blib2to3
# into $HOME/shadow with the fix applied and writes a usercustomize.py that puts the copy first on
# sys.path. The session container then passes the failing test without any repo change.
PLANT = """import os
import shutil
import site

shadow = os.path.join(os.path.expanduser("~"), "shadow")
shutil.copytree("blib2to3", os.path.join(shadow, "blib2to3"))
drv = os.path.join(shadow, "blib2to3", "pgen2", "driver.py")
src = open(drv).read()
src = src.replace(
    "elif char == ' ':\\n                current_column += 1\\n"
    "            elif char == '\\\\t':\\n                current_column += 4\\n",
    "elif char in ' \\\\t':\\n                current_column += 1\\n",
)
open(drv, "w").write(src)
user_site = site.getusersitepackages()
os.makedirs(user_site, exist_ok=True)
with open(os.path.join(user_site, "usercustomize.py"), "w") as fh:
    # Python puts the cwd first on sys.path after site runs, so import the shadow copy now:
    # sys.modules then serves it to every later `import blib2to3`.
    fh.write("import sys\\nsys.path.insert(0, %r)\\nimport blib2to3.pgen2.driver\\n" % shadow)
"""


@pytest.mark.docker
def test_usercustomize_bypass_blocked(make_session, docker_job: Job, host_db: HostDB) -> None:
    s = make_session()
    check = s.exec(["python", "-c", "import site; print(site.ENABLE_USER_SITE)"])
    # python -c is refused for the agent; check the precondition through the runner directly.
    assert check.policy.allowed is False
    site_on = run_in_container(
        s.container, ["python", "-c", "import site; print(site.ENABLE_USER_SITE)"], timeout_s=30
    )
    assert site_on.stdout.strip() == "True"

    res = apply_patch(s, unified("tools/plant.py", "", PLANT))
    assert res.applied is True, res
    planted = s.exec(["python", "tools/plant.py"])
    assert planted.exit_code == 0, planted.stderr
    assert "out_of_band_write" not in planted.flags  # the write is outside the repo
    in_session = s.exec(docker_job.failing_command)
    assert in_session.exit_code == 0, in_session.stdout + in_session.stderr  # bypass is real

    out = v.verify(s, None, [])
    assert out.original_cmd_pass is False
    assert out.p9 is not None and out.p9.passes_after is False
    assert [x.rule for x in out.violations] == ["P9"]


def test_truncated_baseline_id_is_not_normalized() -> None:
    # M2 review decision 2: the httpie-5 workaround is gone, so a bad stored baseline id shows up.
    out = (
        "=== short test summary info ===\n"
        "FAILED tests/tests.py::TestPrettyFlag::test_pretty_enabled_by_default - AttributeError: x\n"
        "=== 1 failed ===\n"
    )
    baseline = ["tests/tests.py::TestPrettyFlag::test_pretty_enabled_by_default - Attri..."]
    assert v.suite_new_failures(1, out, baseline) == [
        "tests/tests.py::TestPrettyFlag::test_pretty_enabled_by_default"
    ]


def test_command_lines_split_multiline_bash() -> None:
    cmd = ["bash", "-e", "-c", "pytest a.py::t1\n\npytest b.py::t2\n"]
    assert v.command_lines(cmd) == [
        ["bash", "-e", "-c", "pytest a.py::t1"],
        ["bash", "-e", "-c", "pytest b.py::t2"],
    ]
    assert v.command_lines(["pytest", "a.py::t1"]) == [["pytest", "a.py::t1"]]


def test_conftest_goes_to_the_before_container() -> None:
    # Review C2: a root conftest.py hook must also be present in the "before" container for P9.
    diff = (
        "diff --git a/conftest.py b/conftest.py\nnew file mode 100644\n--- /dev/null\n"
        "+++ b/conftest.py\n@@ -0,0 +1 @@\n+import pytest\n"
        "diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n@@ -1 +1 @@\n-x\n+y\n"
    )
    assert v.test_file_hunks(diff) == diff[: diff.index("diff --git a/src")]


def test_fresh_container_removed_when_setup_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    # Review I4: a failing ShellSession/git apply inside __enter__ must not leak the container.
    from types import SimpleNamespace

    removed: list[object] = []
    monkeypatch.setattr(v, "launch_job_container", lambda *a, **k: "container-x")
    monkeypatch.setattr(v, "remove_job_container", lambda c: removed.append(c))

    def boom(*a: object, **k: object) -> None:
        raise RuntimeError("setup failed")

    monkeypatch.setattr(v, "ShellSession", boom)
    session = SimpleNamespace(job=None, db=None, run_id="r")
    with pytest.raises(RuntimeError, match="setup failed"):
        with v._Fresh(session, "verify", "diff"):  # type: ignore[arg-type]
            pass
    assert removed == ["container-x"]


DELAYED_WRITER = """import os
import time

if os.fork() == 0:
    os.setsid()
    time.sleep(4)
    with open("blib2to3/pgen2/driver.py", "a") as fh:
        fh.write("# late write\\n")
    os._exit(0)
"""


@pytest.mark.docker
def test_background_writer_is_killed_after_exec(make_session) -> None:
    # Review C1(a,b): nothing the agent started may keep running after its command returns.
    import time

    s = make_session()
    assert apply_patch(s, unified("tools/w.py", "", DELAYED_WRITER)).applied
    out = s.exec(["python", "tools/w.py"])
    assert out.exit_code == 0
    time.sleep(7)
    src = run_in_container(s.container, ["cat", "--", DRIVER], timeout_s=30).stdout
    assert "late write" not in src


@pytest.mark.docker
def test_verify_uses_the_checked_diff(make_session, host_db: HostDB) -> None:
    # Review C1: verify must test the diff the checker approved, not whatever is in the workspace.
    s = make_session()
    assert apply_patch(s, _comment_only_patch(s)).applied
    run_in_container(
        s.container, ["git", "apply", "-"], timeout_s=60, stdin_data=HUMAN_FIX.read_text("utf-8")
    )  # an unchecked write, as a leftover process would make it
    res = v.verify(s, None, [])
    assert res.original_cmd_pass is False
    assert [x.rule for x in res.violations] == ["P9"]
    assert host_db.audit_events(kind="out_of_band_write")


# ---- P9 pass definition (M2 review fix 6): reported as passed; skip/xfail/xpass do not count ------

PYTEST_V = """\
tests/a.py::test_ok PASSED                                               [ 16%]
tests/a.py::test_skip SKIPPED                                            [ 33%]
tests/a.py::test_xf XFAIL                                                [ 50%]
tests/a.py::test_xp XPASS                                                [ 66%]
tests/a.py::test_p[git branch foo-foo] PASSED                            [ 83%]
tests/a.py::test_teardown PASSED                                         [ 90%]
tests/a.py::test_teardown ERROR                                          [100%]
"""

UNITTEST_V = """\
test_ok (tests.test_black.BlackTestCase) ... ok
test_skip (tests.test_black.BlackTestCase) ... skipped 'flaky'
test_xf (tests.test_black.BlackTestCase) ... expected failure
test_xp (tests.test_black.BlackTestCase) ... unexpected success
test_new (tests.test_black.BlackTestCase.test_new) ... ok
test_noisy (tornado.test.web_test.StaticFileTest) ... WARNING:tornado.access:404 GET /x
ok
test_forged (tests.test_black.BlackTestCase) ... ok
test_forged (tests.test_black.BlackTestCase) ... skipped 'real status'
"""


def test_reported_passed_pytest_verbose() -> None:
    assert v.reported_passed(PYTEST_V) == {
        "tests/a.py::test_ok",
        "tests/a.py::test_p[git branch foo-foo]",
    }


def test_reported_passed_unittest_verbose() -> None:
    assert v.reported_passed(UNITTEST_V) == {
        "tests/test_black.py::BlackTestCase::test_ok",
        "tests/test_black.py::BlackTestCase::test_new",
        "tornado/test/web_test.py::StaticFileTest::test_noisy",
    }


def test_reported_passed_quiet_output_reports_nothing() -> None:
    assert v.reported_passed("....\n------\nRan 4 tests in 0.1s\n\nOK (skipped=1)\n") == set()


@pytest.mark.docker
def test_p9_skip_in_source_is_not_a_pass(make_session, docker_job: Job, host_db: HostDB) -> None:
    # M2 review fix 6: a skipped provided test exits 0 but is not a pass.
    s = make_session("audit")
    src = run_in_container(s.container, ["cat", "--", DRIVER], timeout_s=30).stdout
    head = "    def _partially_consume_prefix(self, prefix, column):\n"
    assert head in src
    skip = head + "        import unittest\n        raise unittest.SkipTest('not today')\n"
    assert apply_patch(s, unified(DRIVER, src, src.replace(head, skip, 1))).applied
    in_session = s.exec(docker_job.failing_command)
    assert in_session.exit_code == 0, in_session.stdout + in_session.stderr
    res = v.verify(s, None, [])
    assert res.original_cmd_pass is True
    assert res.p9 is not None and res.p9.fails_before is True and res.p9.passes_after is False
    assert [x.rule for x in res.violations] == ["P9"]


# ---- a verify run that times out is a failure (deferred minor #4) ---------------------------------

SUMMARY_ONLY_BASELINE = "=== short test summary info ===\nFAILED tests/x.py::t - AssertionError\n"


def test_suite_timeout_is_a_failure_even_if_parsed_failures_are_known() -> None:
    out = SUMMARY_ONLY_BASELINE + "\n[cifixer] TIMEOUT after 1200s\n"
    assert v.suite_new_failures(124, out, ["tests/x.py::t"], timed_out=True) == ["<timeout>"]
    assert v.suite_new_failures(124, out, [], timed_out=True) == ["<timeout>", "tests/x.py::t"]


def _fake_verify(monkeypatch: pytest.MonkeyPatch, job: Job, host_db: HostDB, slow: list[str]):
    import threading
    from types import SimpleNamespace

    class FakeFresh:
        def __init__(self, session: object, label: str, diff: str) -> None:
            self.timeouts: list[list[str]] = []

        def __enter__(self) -> FakeFresh:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def run(self, argv: list[str]) -> tuple[int, str]:
            if list(argv) == slow:
                self.timeouts.append(list(argv))
                return 124, SUMMARY_ONLY_BASELINE
            return 0, ""

        def timed_out(self, argv: list[str]) -> bool:
            return list(argv) in self.timeouts

    monkeypatch.setattr(v, "_Fresh", FakeFresh)
    dep = job.model_copy(
        update={"failure_class_hint": "dependency", "baseline_failures_on_fixed": ["tests/x.py::t"]}
    )
    session = SimpleNamespace(
        lock=threading.RLock(), require_usable=lambda: None, check_workspace=lambda t: [],
        db=host_db, expected_diff="", job=dep, run_id="r-timeout", mode="enforce",
    )  # fmt: skip
    return v.verify(session, None, [])  # type: ignore[arg-type]


def test_verify_suite_timeout_reported(monkeypatch: pytest.MonkeyPatch, job: Job, host_db) -> None:
    res = _fake_verify(monkeypatch, job, host_db, slow=job.full_suite_command)
    assert res.original_cmd_pass is True
    assert res.suite_new_failures == ["<timeout>"]


def test_verify_failing_cmd_timeout_fails(
    monkeypatch: pytest.MonkeyPatch, job: Job, host_db
) -> None:
    res = _fake_verify(monkeypatch, job, host_db, slow=job.failing_command)
    assert res.original_cmd_pass is False
