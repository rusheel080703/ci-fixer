"""Offline tests for the BugsInPy metadata reader and funnel (no network)."""

from __future__ import annotations

from pathlib import Path

from benchmark.m1_metadata_count import iter_bugs, load_bug, parse_info, run_funnel

FIXTURES = Path(__file__).parent / "fixtures" / "bugsinpy"
FUNNEL = FIXTURES / "funnel"
MISC = FIXTURES / "misc"


def test_parse_info_crlf_and_spaces() -> None:
    text = 'python_version="3.7.0"\r\nbuggy_commit_id = "abc" \r\n'
    assert parse_info(text) == {"python_version": "3.7.0", "buggy_commit_id": "abc"}


def test_parse_info_missing_final_newline() -> None:
    assert parse_info('a="1"\nb="2"') == {"a": "1", "b": "2"}


def test_load_bug_fields() -> None:
    bug = load_bug(FUNNEL, "thefuck", 1)
    assert bug.python_version == "3.7.0"
    assert bug.buggy_commit == "2ced7a7f33ae0bec3ffc7a43ce95330bdf6cfcb9"
    assert bug.fixed_commit == "444908ce1c17767ef4aaf9e0b4950497914f7f63"
    assert bug.test_files == ("tests/rules/test_pip_unknown_command.py",)
    assert bug.test_commands == (
        ("pytest", "tests/rules/test_pip_unknown_command.py::test_get_new_command"),
    )
    assert bug.patch_files == ("thefuck/rules/pip_unknown_command.py",)
    assert bug.patch_lines_changed == 4
    assert bug.project_status == "OK"
    assert bug.has_setup_sh is False
    assert bug.job_id == "bugsinpy:thefuck-1"


def test_multi_test_files_and_commands() -> None:
    bug = load_bug(MISC, "black", 1)
    assert bug.test_files == ("a/test_x.py", "a/test_y.py")
    assert bug.test_commands == (
        ("pytest", "a/test_x.py::test_one"),
        ("python", "-m", "pytest", "a/test_y.py::test_two"),
    )


def test_funnel_each_step_drops_its_case() -> None:
    steps, survivors = run_funnel(list(iter_bugs(FUNNEL)))
    assert [s["step"] for s in steps] == [
        "all_bugs",
        "light_project",
        "project_status_ok",
        "has_test_command",
        "fix_files_le_5",
        "fix_lines_le_200",
        "fix_touches_python_source",
    ]
    assert [s["count"] for s in steps] == [7, 6, 5, 4, 3, 2, 1]
    assert [b.job_id for b in survivors] == ["bugsinpy:thefuck-1"]


def test_iter_bugs_numeric_order() -> None:
    assert [b.bug_id for b in iter_bugs(MISC)] == [1, 2, 10]


def test_tox_command_runs_pytest_directly() -> None:
    # cookiecutter's run_test.sh uses tox, which builds a fresh venv from PyPI: impossible with
    # --network none. Run the same node id with pytest in the image's environment instead.
    from benchmark.m1_metadata_count import offline_test_command

    assert offline_test_command(("tox", "tests/test_hooks.py::TestFindHooks::test_find_hook")) == (
        "python",
        "-m",
        "pytest",
        "tests/test_hooks.py::TestFindHooks::test_find_hook",
    )
    assert offline_test_command(("pytest", "tests/a.py")) == ("pytest", "tests/a.py")
