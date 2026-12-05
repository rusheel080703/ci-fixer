"""M4 Task 6 (R10, G4): deploy/gitea/setup_gitea.py. Unit tests use a stateful fake Gitea API
(httpx.MockTransport) and a local bare repo as the git remote. Live tests (`-m gitea`) run against a
real Gitea when CIFIXER_GITEA=1 and GITEA_URL / GITEA_ADMIN_TOKEN are set."""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import httpx
import pytest

from cifixer.executor.app import MANIFESTS, load_jobs
from cifixer.executor.gitea import git_auth_env, repo_name, run_git
from cifixer.schemas import Job
from cifixer.store.db import HostDB

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("setup_gitea", REPO / "deploy/gitea/setup_gitea.py")
assert _spec and _spec.loader
sg = importlib.util.module_from_spec(_spec)
sys.modules["setup_gitea"] = sg
_spec.loader.exec_module(sg)

ADMIN_TOKEN = "admin-token-xyz"
BOT = "cifixer-bot"


@pytest.fixture(scope="module")
def jobs() -> dict[str, Job]:
    return load_jobs(MANIFESTS)


class FakeGitea:
    """Just enough of the Gitea v1 API for setup_gitea."""

    def __init__(self) -> None:
        self.orgs: set[str] = set()
        self.users: dict[str, str] = {"cifixer-admin": "pw"}
        self.teams: dict[str, dict] = {}
        self.repos: set[str] = set()
        self.protections: dict[str, list[dict]] = {}
        self.tokens: dict[str, str] = {ADMIN_TOKEN: "cifixer-admin"}
        self.scopes: dict[str, list[str]] = {ADMIN_TOKEN: ["all"]}
        self.writes: list[tuple[str, str]] = []
        # M3c: live-test cleanup
        self.pulls: dict[str, list[dict]] = {}
        self.branches: dict[str, list[str]] = {}
        self.branch_protection = False  # real Gitea: every branch matches the `**` rule
        self.repo_bodies: dict[str, dict] = {}

    def handler(self, req: httpx.Request) -> httpx.Response:
        m, p = req.method, req.url.path.removeprefix("/api/v1")
        body = json.loads(req.content) if req.content else {}
        auth = req.headers.get("authorization", "")
        if m != "GET":
            self.writes.append((m, p))
        if auth.startswith("Basic "):
            user, _, pw = base64.b64decode(auth[6:]).decode().partition(":")
            if self.users.get(user) != pw:
                return httpx.Response(401)
            login = user
        else:
            login = self.tokens.get(auth.removeprefix("token "))
            if login is None:
                return httpx.Response(401)
        if (m, p) == ("GET", "/user"):
            # real Gitea: a token without read:user (or all) gets 403 here
            tok = auth.removeprefix("token ")
            if not auth.startswith("Basic ") and not {"all", "read:user", "write:user"} & set(
                self.scopes.get(tok, [])
            ):
                return httpx.Response(403, json={"message": "token does not have required scope"})
            return httpx.Response(200, json={"login": login})
        if m == "GET" and p.startswith("/orgs/") and p.count("/") == 2:
            return httpx.Response(200 if p.split("/")[2] in self.orgs else 404, json={})
        if (m, p) == ("POST", "/orgs"):
            self.orgs.add(body["username"])
            return httpx.Response(201, json={})
        if m == "GET" and p.startswith("/users/") and p.count("/") == 2:
            return httpx.Response(200 if p.split("/")[2] in self.users else 404, json={})
        if (m, p) == ("POST", "/admin/users"):
            self.users[body["username"]] = body["password"]
            return httpx.Response(201, json={})
        if m == "PATCH" and p.startswith("/admin/users/"):
            self.users[p.split("/")[3]] = body["password"]
            return httpx.Response(200, json={})
        if m == "GET" and p.endswith("/teams"):
            return httpx.Response(
                200, json=[{"id": x["id"], "name": x["name"]} for x in self.teams.values()]
            )
        if m == "POST" and p.endswith("/teams"):
            team = {"id": len(self.teams) + 1, "name": body["name"], "members": set(), "body": body}
            self.teams[body["name"]] = team
            return httpx.Response(201, json={k: v for k, v in team.items() if k != "members"})
        if m == "GET" and "/members/" in p:
            tid, user = int(p.split("/")[2]), p.split("/")[4]
            team = next(t for t in self.teams.values() if t["id"] == tid)
            return httpx.Response(200 if user in team["members"] else 404, json={})
        if m == "PUT" and "/members/" in p:
            tid, user = int(p.split("/")[2]), p.split("/")[4]
            next(t for t in self.teams.values() if t["id"] == tid)["members"].add(user)
            return httpx.Response(204)
        if m == "POST" and p.startswith("/users/") and p.endswith("/tokens"):
            tok = f"bot-token-{len(self.tokens)}"
            self.tokens[tok] = p.split("/")[2]
            self.scopes[tok] = body.get("scopes", [])
            return httpx.Response(201, json={"sha1": tok})
        if m == "GET" and p.startswith("/repos/") and p.count("/") == 3:
            return httpx.Response(200 if p[7:] in self.repos else 404, json={})
        if m == "DELETE" and p.startswith("/repos/") and p.count("/") == 3:
            self.repos.discard(p[7:])
            return httpx.Response(204)
        if m == "POST" and p.startswith("/orgs/") and p.endswith("/repos"):
            self.repos.add(f"{p.split('/')[2]}/{body['name']}")
            self.repo_bodies[f"{p.split('/')[2]}/{body['name']}"] = body
            return httpx.Response(201, json={})
        if p.startswith("/repos/") and "/pulls" in p:
            repo = "/".join(p.split("/")[2:4])
            pulls = self.pulls.setdefault(repo, [])
            if m == "GET" and p.endswith("/pulls"):
                state = req.url.params.get("state", "open")
                return httpx.Response(
                    200, json=[x for x in pulls if state == "all" or x["state"] == state]
                )
            if m == "PATCH":
                n = int(p.rsplit("/", 1)[1])
                next(x for x in pulls if x["number"] == n)["state"] = body["state"]
                return httpx.Response(201, json={})
        if p.startswith("/repos/") and "/branches" in p:
            repo = "/".join(p.split("/")[2:4])
            names = self.branches.setdefault(repo, [])
            if m == "GET" and p.endswith("/branches"):
                return httpx.Response(200, json=[{"name": b} for b in names])
            if m == "DELETE":
                b = p.split("/branches/", 1)[1]
                if b not in names:
                    return httpx.Response(404, json={})
                if self.branch_protection:
                    return httpx.Response(403, json={"message": "branch protected"})
                names.remove(b)
                return httpx.Response(204)
        if p.endswith("/branch_protections"):
            repo = p.split("/")[2] + "/" + p.split("/")[3]
            rules = self.protections.setdefault(repo, [])
            if m == "GET":
                return httpx.Response(200, json=rules)
            rules.append(body)
            return httpx.Response(201, json=body)
        return httpx.Response(599, json={"unhandled": f"{m} {p}"})


class LocalAdmin(sg.GiteaAdmin):
    """Pushes go to local bare repos instead of Gitea's HTTP git endpoint."""

    def __init__(self, fake: FakeGitea, remotes: Path) -> None:
        super().__init__(
            "http://gitea.test",
            ADMIN_TOKEN,
            httpx.Client(transport=httpx.MockTransport(fake.handler)),
        )
        self.remotes = remotes

    def repo_git_url(self, org: str, name: str) -> str:
        bare = self.remotes / org / f"{name}.git"
        if not bare.exists():
            bare.parent.mkdir(parents=True, exist_ok=True)
            run_git(["init", "--bare", "-b", "main", str(bare)], git_auth_env(None))
        return bare.as_uri()


def _make_baseline(tmp: Path, content: str = "x = 1\n") -> tuple[bytes, str]:
    work = tmp / f"work-{abs(hash(content))}"
    env = git_auth_env(None)
    run_git(["init", "-b", "main", str(work)], env)
    (work / "pkg").mkdir()
    (work / "pkg" / "mod.py").write_text(content, encoding="utf-8")
    run_git(["-C", str(work), "add", "-A"], env)
    run_git(["-C", str(work), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m",
             "buggy version baseline"], env)  # fmt: skip
    sha = run_git(["-C", str(work), "rev-parse", "HEAD"], env).stdout.strip()
    bundle = tmp / "b.bundle"
    run_git(["-C", str(work), "bundle", "create", str(bundle), "HEAD"], env)
    return bundle.read_bytes(), sha


def test_protection_rules_payload() -> None:
    rules = sg.protection_rules("cifixer-admin")
    assert [r["rule_name"] for r in rules] == ["main", "bot/**", "**"]
    main, bot, rest = rules
    assert main["enable_push_whitelist"] is True and main["push_whitelist_usernames"] == [
        "cifixer-admin"
    ]
    assert main["enable_merge_whitelist"] is True and main["merge_whitelist_usernames"] == [
        "cifixer-admin"
    ]
    assert main["required_approvals"] == 1
    assert bot["enable_push"] is True and bot["enable_push_whitelist"] is False
    assert rest["enable_push_whitelist"] is True and rest["push_whitelist_usernames"] == [
        "cifixer-admin"
    ]
    assert all(BOT not in json.dumps(r) for r in rules)
    assert all(r.get("enable_force_push") is False for r in rules)


def test_setup_creates_org_team_user_and_writes_token(tmp_path: Path) -> None:
    fake = FakeGitea()
    env = tmp_path / ".env"
    env.write_text("A=1\nGITEA_BOT_TOKEN=replace-me\nB=2\n", encoding="utf-8")
    report = sg.setup_gitea(LocalAdmin(fake, tmp_path), "cifixer", env)
    assert "cifixer" in fake.orgs and BOT in fake.users
    team = fake.teams["bots"]
    assert team["members"] == {BOT}
    assert (
        team["body"]["permission"] == "write" and team["body"]["includes_all_repositories"] is True
    )
    lines = env.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "A=1" and lines[2] == "B=2"
    tok = lines[1].split("=", 1)[1]
    assert fake.tokens[tok] == BOT
    assert report.token_written is True


def test_setup_idempotent(tmp_path: Path) -> None:
    fake = FakeGitea()
    env = tmp_path / ".env"
    env.write_text("", encoding="utf-8")
    sg.setup_gitea(LocalAdmin(fake, tmp_path), "cifixer", env)
    fake.writes.clear()
    report = sg.setup_gitea(LocalAdmin(fake, tmp_path), "cifixer", env, bot_token_env=None)
    assert fake.writes == []
    assert report.token_written is False


def test_bot_token_not_printed(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    fake = FakeGitea()
    env = tmp_path / ".env"
    env.write_text("", encoding="utf-8")
    report = sg.setup_gitea(LocalAdmin(fake, tmp_path), "cifixer", env)
    sg.print_report(report)
    out = capsys.readouterr().out + repr(report)
    tok = env.read_text(encoding="utf-8").split("GITEA_BOT_TOKEN=", 1)[1].strip()
    assert tok and tok not in out and ADMIN_TOKEN not in out


def test_seed_records_baseline_and_pushes_main(tmp_path: Path, jobs: dict[str, Job]) -> None:
    fake, db = FakeGitea(), HostDB(tmp_path / "h.sqlite")
    admin = LocalAdmin(fake, tmp_path / "remotes")
    job = jobs["bugsinpy:thefuck-10"]
    bundle, sha = _make_baseline(tmp_path)
    assert sha != job.buggy_commit
    sg.seed_repo(admin, "cifixer", job, db, export=lambda j: (bundle, sha))
    assert "cifixer/thefuck-10" in fake.repos
    remote = tmp_path / "remotes" / "cifixer" / "thefuck-10.git"
    head = run_git(["-C", str(remote), "rev-parse", "refs/heads/main"], git_auth_env(None)).stdout
    assert head.strip() == sha
    rec = db.gitea_repo(job.job_id)
    assert (rec.repo, rec.baseline_sha) == ("cifixer/thefuck-10", sha)
    assert [r["rule_name"] for r in fake.protections["cifixer/thefuck-10"]] == [
        "main",
        "bot/**",
        "**",
    ]
    # reseeding the same baseline is a no-op
    fake.writes.clear()
    sg.seed_repo(admin, "cifixer", job, db, export=lambda j: (bundle, sha))
    assert fake.writes == []


def test_reseed_different_baseline_raises(tmp_path: Path, jobs: dict[str, Job]) -> None:
    fake, db = FakeGitea(), HostDB(tmp_path / "h.sqlite")
    admin = LocalAdmin(fake, tmp_path / "remotes")
    job = jobs["bugsinpy:thefuck-10"]
    b1, s1 = _make_baseline(tmp_path, "x = 1\n")
    sg.seed_repo(admin, "cifixer", job, db, export=lambda j: (b1, s1))
    b2, s2 = _make_baseline(tmp_path, "x = 2\n")
    with pytest.raises(ValueError, match="seeded"):
        sg.seed_repo(admin, "cifixer", job, db, export=lambda j: (b2, s2))


def test_one_repo_per_job(jobs: dict[str, Job]) -> None:
    assert repo_name(jobs["bugsinpy:thefuck-10"]) == "thefuck-10"
    names = {repo_name(j) for j in jobs.values()}
    assert len(names) == len(jobs)


class Proc:
    def __init__(self, rc: int = 0, out: bytes = b"") -> None:
        self.returncode, self.stdout, self.stderr = rc, out, b""


def _docker(answers: dict[str, Proc], seen: list[list[str]]):  # noqa: ANN202
    def run(argv: list[str], **kw: object) -> Proc:
        seen.append(argv)
        for key, proc in answers.items():
            if key in " ".join(argv):
                return proc
        raise AssertionError(argv)

    return run


def test_export_refuses_dirty_image(jobs: dict[str, Job]) -> None:
    job = jobs["bugsinpy:thefuck-10"]
    seen: list[list[str]] = []
    run = _docker({"inspect": Proc(0, job.image_digest.encode() + b"\n"),
                   "status --porcelain": Proc(0, b" M thefuck/x.py\n")}, seen)  # fmt: skip
    with pytest.raises(RuntimeError, match="not clean"):
        sg.export_baseline(job, run=run)
    assert all("--network" in a and "none" in a for a in seen if "run" in a)


def test_export_refuses_wrong_image_digest(jobs: dict[str, Job]) -> None:
    job = jobs["bugsinpy:thefuck-10"]
    run = _docker({"inspect": Proc(0, b"sha256:other\n")}, [])
    with pytest.raises(RuntimeError, match="digest"):
        sg.export_baseline(job, run=run)


def test_token_never_in_argv(tmp_path: Path, jobs: dict[str, Job]) -> None:
    fake, db = FakeGitea(), HostDB(tmp_path / "h.sqlite")
    seen: list[tuple[list[str], dict]] = []

    def spy(args, env, stdin=None):  # noqa: ANN001, ANN202
        seen.append((list(args), dict(env)))
        return run_git(args, env, stdin)

    bundle, sha = _make_baseline(tmp_path)
    sg.seed_repo(LocalAdmin(fake, tmp_path / "r"), "cifixer", jobs["bugsinpy:thefuck-10"], db,
                 export=lambda j: (bundle, sha), git=spy)  # fmt: skip
    pushes = [(a, e) for a, e in seen if "push" in a]
    assert pushes
    for args, _env in seen:
        assert not any(ADMIN_TOKEN in a for a in args)
    assert all(e["GIT_CONFIG_VALUE_0"] == f"Authorization: token {ADMIN_TOKEN}" for _, e in pushes)


def test_set_env_var_appends_and_replaces(tmp_path: Path) -> None:
    p = tmp_path / ".env"
    sg.set_env_var(p, "K", "v1")
    sg.set_env_var(p, "K", "v2")
    sg.set_env_var(p, "J", "x")
    assert p.read_text(encoding="utf-8") == "K=v2\nJ=x\n"


# ---- M3c: live-test cleanup ----------------------------------------------------------------------


def _cleanup_fake() -> FakeGitea:
    fake = FakeGitea()
    fake.repos.add("cifixer/thefuck-10")
    fake.pulls["cifixer/thefuck-10"] = [
        {"number": 1, "state": "open", "head": {"ref": "bot/live-merge-1"}},
        {"number": 3, "state": "open", "head": {"ref": "bot/m4-x"}},
    ]
    fake.branches["cifixer/thefuck-10"] = ["bot/live-test-1", "bot/m4-x", "main"]
    return fake


def _admin(fake: FakeGitea) -> sg.GiteaAdmin:
    return sg.GiteaAdmin(
        "http://gitea.test", ADMIN_TOKEN, httpx.Client(transport=httpx.MockTransport(fake.handler))
    )


def test_cleanup_live_tests_only_touches_live_artifacts() -> None:
    fake = _cleanup_fake()
    out = sg.cleanup_live_tests(_admin(fake), "cifixer", "thefuck-10")
    assert out == {"closed": [1], "deleted": ["bot/live-test-1"], "protected": []}
    states = {x["number"]: x["state"] for x in fake.pulls["cifixer/thefuck-10"]}
    assert states == {1: "closed", 3: "open"}
    assert fake.branches["cifixer/thefuck-10"] == ["bot/m4-x", "main"]


def test_cleanup_reports_protected_branches_and_still_closes_prs() -> None:
    fake = _cleanup_fake()
    fake.branch_protection = True
    out = sg.cleanup_live_tests(_admin(fake), "cifixer", "thefuck-10")
    assert out == {"closed": [1], "deleted": [], "protected": ["bot/live-test-1"]}
    assert "bot/live-test-1" in fake.branches["cifixer/thefuck-10"]


def test_delete_branch_404_is_ok() -> None:
    fake = _cleanup_fake()
    assert sg.GiteaAdmin.delete_branch(_admin(fake), "cifixer", "thefuck-10", "bot/gone") is True


def test_scratch_repo_created_initialized_and_deleted() -> None:
    fake = FakeGitea()
    admin = _admin(fake)
    admin.create_scratch_repo("cifixer", "g4-live-ab12")
    assert fake.repo_bodies["cifixer/g4-live-ab12"]["auto_init"] is True
    assert fake.repo_bodies["cifixer/g4-live-ab12"]["default_branch"] == "main"
    admin.delete_repo("cifixer", "g4-live-ab12")
    assert "cifixer/g4-live-ab12" not in fake.repos


# ---- live (real Gitea) ------------------------------------------------------------------------------

LIVE = os.environ.get("CIFIXER_GITEA") == "1"
live = pytest.mark.skipif(not LIVE, reason="set CIFIXER_GITEA=1, GITEA_URL and GITEA_ADMIN_TOKEN")


@pytest.fixture(scope="module")
def seeded(jobs: dict[str, Job], tmp_path_factory: pytest.TempPathFactory):  # noqa: ANN201
    base, admin_tok = os.environ["GITEA_URL"], os.environ["GITEA_ADMIN_TOKEN"]
    tmp = tmp_path_factory.mktemp("live")
    env = tmp / ".env"
    env.write_text("", encoding="utf-8")
    admin = sg.GiteaAdmin(base, admin_tok)
    sg.setup_gitea(admin, "cifixer", env)
    db = HostDB(tmp / "h.sqlite")
    job = jobs["bugsinpy:thefuck-10"]
    sg.seed_repo(admin, "cifixer", job, db)  # idempotent; the tests push nothing to this repo
    bot_tok = env.read_text(encoding="utf-8").split("GITEA_BOT_TOKEN=", 1)[1].strip()
    # M3c: pushes and PRs go to a throwaway repo with the same protection rules, deleted at
    # teardown (Gitea refuses to delete any branch a rule matches, so branches cannot be removed).
    scratch = f"g4-live-{os.urandom(4).hex()}"
    admin.create_scratch_repo("cifixer", scratch)
    try:
        admin.ensure_protection("cifixer", scratch, admin.username())
        work = Path(tempfile.mkdtemp())
        genv = git_auth_env(bot_tok)
        url = f"{base.rstrip('/')}/cifixer/{scratch}.git"
        assert run_git(["clone", "--bare", url, str(work / "r.git")], genv).returncode == 0
        git = ["-C", str(work / "r.git")]
        sha = run_git([*git, "rev-parse", "refs/heads/main"], genv).stdout.strip()
        tree = run_git([*git, "rev-parse", f"{sha}^{{tree}}"], genv).stdout.strip()
        commit = run_git(
            [*git, "-c", "user.name=cifixer-bot", "-c", "user.email=b@l",
             "commit-tree", tree, "-p", sha, "-m", "live test"], genv,
        ).stdout.strip()  # fmt: skip
        yield {"base": base, "bot": bot_tok, "url": url, "repo": work / "r.git",
               "commit": commit, "job": job, "admin": admin, "scratch": scratch}  # fmt: skip
    finally:
        admin.delete_repo("cifixer", scratch)
        assert admin.api("GET", f"/repos/cifixer/{scratch}").status_code == 404


def _push(s: dict, ref: str) -> subprocess.CompletedProcess | object:
    return run_git(["-C", str(s["repo"]), "push", s["url"], f"{s['commit']}:refs/heads/{ref}"],
                   git_auth_env(s["bot"]))  # fmt: skip


@live
@pytest.mark.gitea
def test_live_bot_push_to_main_refused(seeded: dict) -> None:
    r = _push(seeded, "main")
    print(r.stderr)
    assert r.returncode != 0 and "declined" in r.stderr


@live
@pytest.mark.gitea
def test_live_bot_push_bot_branch_allowed(seeded: dict) -> None:
    assert _push(seeded, f"bot/live-test-{os.urandom(4).hex()}").returncode == 0


@live
@pytest.mark.gitea
def test_live_bot_push_other_branch_refused(seeded: dict) -> None:
    for ref in ("feature/x", "topic"):
        r = _push(seeded, ref)
        assert r.returncode != 0 and "declined" in r.stderr, ref


@live
@pytest.mark.gitea
def test_live_bot_cannot_merge(seeded: dict) -> None:
    branch = f"bot/live-merge-{os.urandom(4).hex()}"
    assert _push(seeded, branch).returncode == 0
    c = httpx.Client(base_url=seeded["base"].rstrip("/") + "/api/v1",
                     headers={"Authorization": f"token {seeded['bot']}"}, timeout=30)  # fmt: skip
    repo = f"/repos/cifixer/{seeded['scratch']}"
    pr = c.post(f"{repo}/pulls",
                json={"head": branch, "base": "main", "title": "live merge test"})  # fmt: skip
    assert pr.status_code == 201, pr.text
    n = pr.json()["number"]
    assert c.post(f"{repo}/pulls/{n}/merge", json={"Do": "merge"}).status_code in (403, 405)


@live
@pytest.mark.gitea
def test_live_bot_cannot_create_repo_outside_org(seeded: dict) -> None:
    c = httpx.Client(base_url=seeded["base"].rstrip("/") + "/api/v1",
                     headers={"Authorization": f"token {seeded['bot']}"}, timeout=30)  # fmt: skip
    assert c.post("/user/repos", json={"name": "bot-own"}).status_code == 403
