"""Offline tests for the per-bug image builder (Docker replaced by a recording fake runner)."""

from __future__ import annotations

import subprocess
import sys
from dataclasses import replace
from pathlib import Path

from benchmark.m1_build_images import (
    DOCKERFILE,
    build_image,
    clean_requirements,
    image_tag,
    images_disk_mb,
    pending_jobs,
    python_base,
    requirements_for,
    run_argv,
)
from benchmark.m1_metadata_count import load_bug

FUNNEL = Path(__file__).parent / "fixtures" / "bugsinpy" / "funnel"


class FakeRunner:
    """Answers by docker subcommand; records every argv."""

    def __init__(self, answers: dict[str, tuple[int, str, str]]) -> None:
        self.answers = answers
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], timeout_s: int) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        code, out, err = self.answers.get(argv[1], (0, "", ""))
        return subprocess.CompletedProcess(argv, code, out, err)


def thefuck_1():
    return load_bug(FUNNEL, "thefuck", 1)


def test_image_tag_lowercase() -> None:
    bug = replace(thefuck_1(), project="PySnooper", bug_id=2)
    assert image_tag(bug) == "cifixer-bugs/pysnooper-2:buggy"


def test_python_base() -> None:
    assert python_base("3.7.0") == "python:3.7-slim"
    assert python_base("3.8.3") == "python:3.8-slim"


def test_build_image_argv(tmp_path: Path) -> None:
    runner = FakeRunner({"image": (0, "sha256:abc123 734003200\n", "")})
    result = build_image(thefuck_1(), tmp_path, runner=runner)
    build_calls = [c for c in runner.calls if c[1] == "build"]
    assert build_calls == [
        [
            "docker",
            "build",
            "-f",
            str(DOCKERFILE),
            "--build-arg",
            "PYTHON_BASE=python:3.7-slim",
            "-t",
            "cifixer-bugs/thefuck-1:buggy",
            str(tmp_path),
        ]
    ]
    assert ["docker", "image", "inspect"] in [c[:3] for c in runner.calls]
    assert result.ok is True
    assert result.image_id == "sha256:abc123"
    assert result.size_mb == 700
    assert result.python_base == "python:3.7-slim"


def test_build_records_skipped_requirements(tmp_path: Path) -> None:
    # BugsInPy's bugsinpy-compile installs requirements line by line and ignores failures
    # (Windows-only pywin32 in luigi/sanic, mysql-connector pins no longer on PyPI). The image
    # does the same as a fallback and lists the skipped lines; the builder must surface them.
    runner = FakeRunner(
        {
            "image": (0, "sha256:abc123 734003200\n", ""),
            "run": (0, "pywin32==227\nmysql-connector-python==8.0.20\n", ""),
        }
    )
    result = build_image(thefuck_1(), tmp_path, runner=runner)
    run_calls = [c for c in runner.calls if c[1] == "run"]
    assert run_calls and "--network" in run_calls[0] and "none" in run_calls[0]
    assert result.ok is True
    assert result.skipped_requirements == ["pywin32==227", "mysql-connector-python==8.0.20"]


def test_build_without_skips_records_empty_list(tmp_path: Path) -> None:
    runner = FakeRunner({"image": (0, "sha256:abc123 734003200\n", "")})
    assert build_image(thefuck_1(), tmp_path, runner=runner).skipped_requirements == []


def test_build_failure_keeps_tail(tmp_path: Path) -> None:
    err = "x" * 5000 + "ERROR: No matching distribution found for foo==1.0"
    runner = FakeRunner({"build": (1, "", err)})
    result = build_image(thefuck_1(), tmp_path, runner=runner)
    assert result.ok is False
    assert result.image_id is None
    assert result.error_tail is not None
    assert len(result.error_tail) == 2000
    assert result.error_tail.endswith("No matching distribution found for foo==1.0")


def test_run_argv_decodes_utf8_and_bad_bytes() -> None:
    # Docker build output is UTF-8; Windows' default cp1252 decoding crashed the reader thread.
    script = "import sys; sys.stdout.buffer.write(b'ok \\xe2\\x9c\\x93 \\x81 end')"
    proc = run_argv([sys.executable, "-c", script], 30)
    assert proc.returncode == 0
    assert proc.stdout.startswith("ok ✓ ")
    assert proc.stdout.endswith(" end")


def test_clean_requirements_drops_pkg_resources() -> None:
    # pip freeze on Ubuntu's patched pip emits this uninstallable line (all tqdm/cookiecutter bugs).
    raw = b"Jinja2==2.11.2\npkg-resources==0.0.0\nPKG_RESOURCES==0.0.0\npackaging==20.4\n"
    assert clean_requirements(raw) == b"Jinja2==2.11.2\npackaging==20.4\n"


def test_clean_requirements_utf16_bom_crlf() -> None:
    # black's requirements.txt files are UTF-16 LE with a BOM and CRLF.
    raw = "appdirs==1.4.3\r\nattrs==19.3.0\r\n".encode("utf-16")
    assert clean_requirements(raw) == b"appdirs==1.4.3\nattrs==19.3.0\n"


def test_requirements_for_adds_pytest_when_used_but_missing() -> None:
    # PySnooper bugs run pytest but their requirements.txt is empty.
    bug = replace(thefuck_1(), test_commands=(("pytest", "-q", "tests/test_x.py::test_y"),))
    assert requirements_for(bug, b"") == b"pytest\n"
    assert requirements_for(bug, b"six==1.15.0\n") == b"six==1.15.0\npytest\n"


def test_requirements_for_keeps_existing_pytest_pin() -> None:
    bug = replace(thefuck_1(), test_commands=(("pytest", "tests/a.py"),))
    assert requirements_for(bug, b"pytest==5.4.2\nsix==1.15.0\n") == b"pytest==5.4.2\nsix==1.15.0\n"


def test_requirements_for_missing_file_and_unittest() -> None:
    # tornado-16 has no requirements.txt; unittest bugs need no pytest.
    bug = replace(thefuck_1(), test_commands=(("python", "-m", "unittest", "tests.test_x"),))
    assert requirements_for(bug, None) == b"\n"


def test_pending_jobs_skips_done_unless_forced() -> None:
    done = {"a": {"ok": True}, "b": {"ok": False}}
    assert pending_jobs(["a", "b", "c"], done, force=set()) == ["b", "c"]
    assert pending_jobs(["a", "b", "c"], done, force={"a"}) == ["a", "b", "c"]


def test_images_disk_mb_parses_docker_system_df() -> None:
    runner = FakeRunner(
        {
            "system": (
                0,
                "Images 12.5GB\nContainers 1.2MB\nLocal Volumes 48MB\nBuild Cache 3GB\n",
                "",
            )
        }
    )
    assert images_disk_mb(runner) == 12500  # docker prints decimal (SI) units
    runner = FakeRunner({"system": (0, "Images 734.2MB\nContainers 0B\n", "")})
    assert images_disk_mb(runner) == 734


def test_missing_base_image_dropped(tmp_path: Path) -> None:
    bug = replace(thefuck_1(), python_version="3.5.2")
    runner = FakeRunner(
        {"manifest": (1, "", "no such manifest: docker.io/library/python:3.5-slim")}
    )
    result = build_image(bug, tmp_path, runner=runner)
    assert result.ok is False
    assert result.error_tail is not None
    assert result.error_tail.startswith("no_base_image")
    assert not any(c[1] == "build" for c in runner.calls)


def test_requirements_for_drops_self_install_for_repo_first_projects() -> None:
    # luigi's freeze has an editable copy of luigi itself; it lands in /src/luigi and shadows
    # /work/repo, so the fix under test is never imported (all 33 luigi bugs: fixed_fails).
    bug = replace(thefuck_1(), project="luigi", test_commands=(("pytest", "test/a_test.py"),))
    raw = (
        b"-e git+https://github.com/spotify/luigi.git@1164eb6b#egg=luigi\n"
        b"Luigi==2.8.13\npytest==5.4.3\ntornado==5.1.1\n"
    )
    assert requirements_for(bug, raw) == b"pytest==5.4.3\ntornado==5.1.1\n"


def test_requirements_for_keeps_self_pin_outside_repo_first_projects() -> None:
    # The 125 validated images were built with their self-pins; their recipe must not change.
    bug = replace(thefuck_1(), project="fastapi", test_commands=(("pytest", "tests/a.py"),))
    raw = b"fastapi==0.55.1\npytest==5.4.2\n"
    assert requirements_for(bug, raw) == raw


def test_build_puts_repo_first_on_path_for_repo_first_projects(tmp_path: Path) -> None:
    runner = FakeRunner({"image": (0, "sha256:abc123 734003200\n", "")})
    build_image(replace(thefuck_1(), project="httpie"), tmp_path, runner=runner)
    (build,) = [c for c in runner.calls if c[1] == "build"]
    assert "REPO_PYTHONPATH=/work/repo" in build
    runner = FakeRunner({"image": (0, "sha256:abc123 734003200\n", "")})
    build_image(thefuck_1(), tmp_path, runner=runner)
    (build,) = [c for c in runner.calls if c[1] == "build"]
    assert not any(a.startswith("REPO_PYTHONPATH") for a in build)


def test_cookiecutter_keeps_its_self_install() -> None:
    # Author scoped the self-install/path fix to luigi and httpie. Dropping cookiecutter's line
    # also dropped the pip-installed deps that `setup.py develop` relies on (cookiecutter-4 then
    # fetched ruamel.yaml.clib 0.2.14 via easy_install, which fails on Python 3.6).
    bug = replace(thefuck_1(), project="cookiecutter", test_commands=(("python", "-m", "pytest"),))
    raw = (
        b"-e git+https://github.com/audreyr/cookiecutter.git@abc#egg=cookiecutter\npytest==5.4.2\n"
    )
    assert requirements_for(bug, raw) == raw


TOX_DEPS = b"pytest\npytest-cov\npytest-mock\nfreezegun\n"


def test_cookiecutter_installs_tox_test_requirements() -> None:
    # tox installed test_requirements.txt (pytest-cov etc.); setup.cfg's addopts need pytest-cov.
    bug = replace(
        thefuck_1(), project="cookiecutter", test_commands=(("python", "-m", "pytest", "t.py"),)
    )
    out = requirements_for(bug, b"click==7.1.2\n", test_requirements=TOX_DEPS)
    assert out == b"click==7.1.2\npytest\npytest-cov\npytest-mock\nfreezegun\n"


def test_other_projects_ignore_test_requirements() -> None:
    for project in ("thefuck", "luigi", "fastapi"):
        bug = replace(thefuck_1(), project=project, test_commands=(("pytest", "t.py"),))
        raw = b"six==1.15.0\n"
        assert requirements_for(bug, raw, test_requirements=TOX_DEPS) == requirements_for(bug, raw)
