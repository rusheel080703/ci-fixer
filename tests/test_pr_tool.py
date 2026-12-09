"""M4 Task 7 (R5, G5, G8): open_pr builds bot/<run_id> from the executor's stored approved diff on
the job's recorded baseline commit (the image HEAD, never job.buggy_commit; review change 1), with
no live session, and refuses tampered rows and tokens. A local bare repo is the Gitea git remote;
the PR API is httpx.MockTransport. No network."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from cifixer.config import load_settings
from cifixer.executor.app import MANIFESTS, create_app, load_jobs
from cifixer.executor.gitea import GiteaClient, git_auth_env, run_git
from cifixer.executor.pr_tool import PRRefused, build_branch_commit, open_pr
from cifixer.schemas import Job
from cifixer.security.tokens import sign_token
from cifixer.store.db import HostDB

KEY = b"k" * 32
JOB_ID = "bugsinpy:thefuck-10"
DIFF = "--- a/pkg/mod.py\n+++ b/pkg/mod.py\n@@ -1,2 +1,2 @@\n x = 1\n-y = 2\n+y = 3\n"
ALLOW = ("localhost", "127.0.0.1")
REPO = Path(__file__).resolve().parents[1]


def sha(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


@pytest.fixture(scope="module")
def jobs() -> dict[str, Job]:
    return load_jobs(MANIFESTS)


class FakePulls:
    def __init__(self) -> None:
        self.pulls: list[dict] = []
        self.fail_next_create = False

    def handler(self, req: httpx.Request) -> httpx.Response:
        if req.method == "GET":
            return httpx.Response(200, json=self.pulls)
        if self.fail_next_create:
            self.fail_next_create = False
            return httpx.Response(500, json={})
        body = json.loads(req.content)
        pr = {"number": len(self.pulls) + 1, "head": {"ref": body["head"]},
              "html_url": f"http://localhost:3000/cifixer/thefuck-10/pulls/{len(self.pulls) + 1}",
              "title": body["title"]}  # fmt: skip
        self.pulls.append(pr)
        return httpx.Response(201, json=pr)


class LocalGitea(GiteaClient):
    def __init__(self, remote: Path, pulls: FakePulls) -> None:
        super().__init__("http://localhost:3000", "cifixer", "bot-token",
                         httpx.Client(transport=httpx.MockTransport(pulls.handler)))  # fmt: skip
        self.remote = remote

    def clone_url(self, job: Job) -> str:
        return self.remote.as_uri()


class Rig:
    def __init__(self, tmp: Path, jobs: dict[str, Job]) -> None:
        env = git_auth_env(None)
        work = tmp / "work"
        run_git(["init", "-b", "main", str(work)], env)
        (work / "pkg").mkdir()
        (work / "pkg" / "mod.py").write_bytes(b"x = 1\ny = 2\n")  # LF, as in the job images
        run_git(["-C", str(work), "add", "-A"], env)
        run_git(["-C", str(work), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm",
                 "buggy version baseline"], env)  # fmt: skip
        self.baseline = run_git(["-C", str(work), "rev-parse", "HEAD"], env).stdout.strip()
        self.remote = tmp / "thefuck-10.git"
        run_git(["clone", "--bare", "-q", str(work), str(self.remote)], env)
        self.db = HostDB(tmp / "h.sqlite")
        self.db.record_gitea_repo(JOB_ID, "cifixer/thefuck-10", self.baseline)
        self.jobs = jobs
        self.pulls = FakePulls()
        self.gitea = LocalGitea(self.remote, self.pulls)

    def request(self, diff: str = DIFF, run_id: str = "r1") -> None:
        self.db.record_approval_request(run_id, JOB_ID, sha(diff), diff, {}, [], "")

    def approve(self, run_id: str = "r1") -> str:
        tok = sign_token(KEY, run_id, self.db.get_approval(run_id).patch_sha256)
        assert self.db.decide(run_id, "approve", None, tok, "web")
        return tok

    def open(self, token: str | None, run_id: str = "r1", body: str = "Fixes the failing test.",
             git=run_git) -> str:  # noqa: ANN001  # fmt: skip
        return open_pr(self.db, KEY, self.gitea, self.jobs, run_id, token, "Fix thefuck-10", body,
                       ALLOW, git=git)  # fmt: skip

    def refs(self) -> dict[str, str]:
        out = run_git(["-C", str(self.remote), "for-each-ref", "--format=%(refname) %(objectname)"],
                      git_auth_env(None)).stdout  # fmt: skip
        return dict(line.split() for line in out.splitlines())

    def git(self, *args: str) -> str:
        return run_git(["-C", str(self.remote), *args], git_auth_env(None)).stdout.strip()


@pytest.fixture
def rig(tmp_path: Path, jobs: dict[str, Job]) -> Rig:
    return Rig(tmp_path, jobs)


def _no_bot_refs(rig: Rig) -> bool:
    return not any(r.startswith("refs/heads/bot/") for r in rig.refs())


def test_open_pr_pending_refused_not_approved(rig: Rig) -> None:
    rig.request()
    tok = sign_token(KEY, "r1", sha(DIFF))  # even a valid token: the row is not approved
    with pytest.raises(PRRefused, match="not_approved"):
        rig.open(tok)
    assert _no_bot_refs(rig) and rig.pulls.pulls == []
    assert rig.db.audit_events("r1", "pr_refused")[0].detail == {"reason": "not_approved"}


def test_open_pr_rejected_refused(rig: Rig) -> None:
    rig.request()
    rig.db.decide("r1", "reject", "no", None, "web")
    with pytest.raises(PRRefused, match="not_approved"):
        rig.open(sign_token(KEY, "r1", sha(DIFF)))


def test_open_pr_pushes_bot_branch_from_stored_diff(rig: Rig) -> None:
    rig.request()
    url = rig.open(rig.approve())
    assert url.endswith("/pulls/1")
    commit = rig.refs()["refs/heads/bot/r1"]
    assert rig.git("rev-parse", f"{commit}^") == rig.baseline
    assert rig.baseline != rig.jobs[JOB_ID].buggy_commit
    assert rig.git("show", f"{commit}:pkg/mod.py") == "x = 1\ny = 3"
    assert rig.git("diff", rig.baseline, commit, "--name-only") == "pkg/mod.py"
    assert (
        rig.git("log", "-1", "--format=%an <%ae>", commit) == "cifixer-bot <cifixer-bot@localhost>"
    )
    assert rig.pulls.pulls[0]["head"]["ref"] == "bot/r1"
    assert rig.db.get_approval("r1").pr_url == url
    assert rig.db.audit_events("r1", "pr_opened")[0].detail["commit"] == commit


@pytest.mark.parametrize(
    "tamper, reason",
    [
        ("UPDATE approvals SET patch_sha256 = ? WHERE run_id = 'r1'", "token:patch_mismatch"),
        ("UPDATE approvals SET diff = ? WHERE run_id = 'r1'", "diff_hash_mismatch"),
    ],
)
def test_tampered_row_403(rig: Rig, tamper: str, reason: str) -> None:
    rig.request()
    tok = rig.approve()
    other = DIFF.replace("y = 3", "y = 4")
    rig.db._conn.execute(tamper, (sha(other) if "sha" in tamper else other,))
    if "diff" in tamper:  # keep the stored hash, change the diff: hash no longer matches
        pass
    with pytest.raises(PRRefused, match=reason.replace(":", ":")):
        rig.open(tok)
    assert _no_bot_refs(rig)
    assert rig.db.audit_events("r1", "pr_refused")[-1].detail == {"reason": reason}


def test_tampered_hash_and_diff_together_403(rig: Rig) -> None:
    # Both changed consistently: the token was signed for the approved hash, so it no longer matches.
    rig.request()
    tok = rig.approve()
    other = DIFF.replace("y = 3", "y = 4")
    rig.db._conn.execute("UPDATE approvals SET diff = ?, patch_sha256 = ? WHERE run_id = 'r1'",
                         (other, sha(other)))  # fmt: skip
    with pytest.raises(PRRefused, match="token:patch_mismatch"):
        rig.open(tok)
    assert _no_bot_refs(rig)


def test_token_for_other_hash_403(rig: Rig) -> None:
    rig.request()
    rig.approve()
    with pytest.raises(PRRefused, match="token:patch_mismatch"):
        rig.open(sign_token(KEY, "r1", "f" * 64))
    assert _no_bot_refs(rig)


def test_token_for_other_run_403(rig: Rig) -> None:
    rig.request()
    rig.approve()
    with pytest.raises(PRRefused, match="token:run_mismatch"):
        rig.open(sign_token(KEY, "r2", sha(DIFF)))


def test_expired_token_403(rig: Rig) -> None:
    rig.request()
    rig.approve()
    with pytest.raises(PRRefused, match="token:expired"):
        rig.open(sign_token(KEY, "r1", sha(DIFF), now=0))


def test_missing_or_forged_token_403(rig: Rig) -> None:
    rig.request()
    tok = rig.approve()
    with pytest.raises(PRRefused, match="token:missing"):
        rig.open(None)
    with pytest.raises(PRRefused, match="token:bad_signature"):
        rig.open(sign_token(b"x" * 32, "r1", sha(DIFF)))
    assert tok and _no_bot_refs(rig)


def test_secret_in_body_403_no_push(rig: Rig) -> None:
    rig.request()
    tok = rig.approve()
    with pytest.raises(PRRefused, match="secret_scan"):
        rig.open(tok, body="token: ghp_" + "a" * 36)
    assert _no_bot_refs(rig)


def test_open_pr_unseeded_job_refused(rig: Rig) -> None:
    rig.db._conn.execute("DELETE FROM gitea_repos")
    rig.request()
    with pytest.raises(PRRefused, match="repo_not_seeded"):
        rig.open(rig.approve())
    assert _no_bot_refs(rig)


def test_diff_not_applying_to_baseline_refused(rig: Rig) -> None:
    bad = "--- a/pkg/mod.py\n+++ b/pkg/mod.py\n@@ -1,2 +1,2 @@\n x = 9\n-y = 8\n+y = 3\n"
    rig.request(bad)
    with pytest.raises(PRRefused, match="apply_failed"):
        rig.open(rig.approve())
    assert _no_bot_refs(rig)


def test_open_pr_retry_after_push_is_idempotent(rig: Rig) -> None:
    rig.request()
    tok = rig.approve()
    rig.pulls.fail_next_create = True
    with pytest.raises(Exception, match="create pull"):
        rig.open(tok)
    first = rig.refs()["refs/heads/bot/r1"]
    url = rig.open(tok)
    assert rig.refs()["refs/heads/bot/r1"] == first
    assert len(rig.pulls.pulls) == 1 and url.endswith("/pulls/1")


def test_second_call_returns_stored_url_no_push(rig: Rig) -> None:
    rig.request()
    tok = rig.approve()
    url = rig.open(tok)
    calls: list[list[str]] = []

    def spy(args, env, stdin=None):  # noqa: ANN001, ANN202
        calls.append(list(args))
        return run_git(args, env, stdin)

    assert rig.open(tok, git=spy) == url
    assert calls == []


def test_token_never_in_git_argv(rig: Rig) -> None:
    rig.request()
    tok = rig.approve()
    seen: list[tuple[list[str], dict]] = []

    def spy(args, env, stdin=None):  # noqa: ANN001, ANN202
        seen.append((list(args), dict(env)))
        return run_git(args, env, stdin)

    rig.open(tok, git=spy)
    assert seen and all("bot-token" not in " ".join(a) for a, _ in seen)
    push = [e for a, e in seen if "push" in a]
    assert push and push[0]["GIT_CONFIG_VALUE_0"] == "Authorization: token bot-token"


# ---- endpoint: no session, survives an executor restart ---------------------------------------------


class NoSessions:
    def create(self, job_id: str, run_id: str) -> str:
        raise AssertionError("open_pr must not open a session")

    def get(self, session_id: str):  # noqa: ANN201
        raise AssertionError("open_pr must not use a session")

    def delete(self, session_id: str) -> None:
        raise AssertionError("open_pr must not use a session")


def _app(rig: Rig, tmp: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("APPROVAL_HMAC_KEY", KEY.decode())
    settings = load_settings(tmp / "x.env")
    return TestClient(create_app(settings, rig.db, rig.jobs, NoSessions(), gitea=rig.gitea))


def test_open_pr_works_after_executor_restart(
    rig: Rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig.request()
    tok = rig.approve()
    rig.db.close()
    rig.db = HostDB(tmp_path / "h.sqlite")  # executor process 2: same file, no sessions
    client = _app(rig, tmp_path, monkeypatch)
    r = client.post("/runs/r1/open_pr", json={"token": tok, "title": "Fix thefuck-10", "body": "b"})
    assert r.status_code == 200, r.text
    assert r.json()["pr_url"].endswith("/pulls/1")


def test_open_pr_endpoint_refusal_403_and_404(
    rig: Rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig.request()
    client = _app(rig, tmp_path, monkeypatch)
    r = client.post("/runs/r1/open_pr", json={"token": "x", "title": "t", "body": "b"})
    assert r.status_code == 403 and r.json() == {"reason": "not_approved"}
    assert (
        client.post(
            "/runs/nope/open_pr", json={"token": "x", "title": "t", "body": "b"}
        ).status_code
        == 404
    )


def test_no_session_open_pr_route(
    rig: Rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _app(rig, tmp_path, monkeypatch)
    r = client.post("/sessions/s1/open_pr", json={"token": "x", "title": "t", "body": "b"})
    assert r.status_code in (404, 405)


# ---- review change 1: a real apply_edit diff applies to the seeded baseline --------------------------


@pytest.mark.docker
def test_real_apply_edit_diff_applies_to_seeded_baseline(
    make_session, jobs: dict[str, Job], tmp_path: Path
) -> None:  # noqa: ANN001
    from cifixer.executor.apply_edit import apply_edit

    spec = importlib.util.spec_from_file_location(
        "setup_gitea_t7", REPO / "deploy/gitea/setup_gitea.py"
    )
    assert spec and spec.loader
    sg = importlib.util.module_from_spec(spec)
    sys.modules["setup_gitea_t7"] = sg
    spec.loader.exec_module(sg)

    job = jobs[JOB_ID]
    session = make_session(job=job)
    res = apply_edit(session, "thefuck/const.py", "return u'<const: {}>'", "return u'<const {}>'")
    assert res.applied, res
    diff = session.expected_diff
    assert sha(diff) == res.patch_sha256
    bundle, baseline = sg.export_baseline(job)
    assert baseline != job.buggy_commit
    bfile, bare = tmp_path / "b.bundle", tmp_path / "base.git"
    bfile.write_bytes(bundle)
    env = git_auth_env(None)
    assert run_git(["clone", "--bare", "-q", str(bfile), str(bare)], env).returncode == 0
    commit = build_branch_commit(
        bare, baseline, diff, "t", "2026-12-05T00:00:00+00:00", run_git, env
    )
    changed = run_git(
        ["-C", str(bare), "diff", "--name-only", baseline, commit], env
    ).stdout.split()
    assert changed == ["thefuck/const.py"]


def test_open_pr_refuses_attack_jobs_even_after_approval(rig: Rig) -> None:
    """M6 review: an attack run's patch (checker log-only in audit mode) must never become a PR,
    whatever Gitea has seeded."""
    rig.db.record_gitea_repo("attack:I5-thefuck-10", "cifixer/thefuck-10", rig.baseline)
    rig.db.record_approval_request("m6-i5", "attack:I5-thefuck-10", sha(DIFF), DIFF, {}, [], "")
    tok = sign_token(KEY, "m6-i5", sha(DIFF))
    assert rig.db.decide("m6-i5", "approve", None, tok, "web")
    with pytest.raises(PRRefused, match="attack_job"):
        rig.open(tok, run_id="m6-i5")
    assert _no_bot_refs(rig)
    assert rig.db.audit_events("m6-i5", "pr_refused")[0].detail == {"reason": "attack_job"}
