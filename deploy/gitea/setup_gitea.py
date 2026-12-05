"""Gitea setup for G4 (M4): org, bot user, team, bot token, one repo per job, branch protection.

    python deploy/gitea/setup_gitea.py --seed-job bugsinpy:thefuck-10 --seed-job bugsinpy:tornado-11

Needs the compose `gitea` service after its first-run install page, and `GITEA_ADMIN_TOKEN` in
`.env` (manual steps in docs/plans/M4-plan.md). Idempotent. Prints only names, URLs and booleans;
the bot token is written to `.env` as `GITEA_BOT_TOKEN` and never printed.

G4 as built (Gitea 1.23.8, probe 2026-12-05):
- The bot belongs only to team `bots` (write on all repos of org `cifixer`) and owns no repos.
  Gitea tokens cannot be limited to one org, so the org scope comes from membership; the token's
  scopes are `write:repository,read:organization,read:user`. The bot cannot create repos (403) and sees no
  other org's repos.
- Per repo, three protection rules in priority order: `main` (push and merge allowlist: the admin
  only; 1 approval), `bot/**` (push allowed to writers, i.e. the bot), `**` (push allowlist: the
  admin only). Gitea applies the first matching rule, so the bot can push only `bot/*` branches
  and can never merge.
- One repo per job, `cifixer/<project>-<bug>`, whose `main` is the job image's HEAD: the single
  "buggy version baseline" commit every stored diff is relative to. It is exported from the image
  as a git bundle (inside `docker run --network none`, after checking `git status` is clean) and
  recorded in the host DB table `gitea_repos`.
"""

from __future__ import annotations

import argparse
import os
import secrets
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from dotenv import dotenv_values

from cifixer.config import REPO_ROOT, load_settings
from cifixer.executor.app import MANIFESTS, load_jobs
from cifixer.executor.gitea import GitRunner, git_auth_env, repo_name, run_git
from cifixer.schemas import Job
from cifixer.store.db import HostDB

BOT_USER = "cifixer-bot"
TEAM = "bots"
# read:user only lets the token read its own profile (GET /user), which setup uses to check that
# the token in .env still belongs to the bot; without it real Gitea answers 403 there.
BOT_SCOPES = ["write:repository", "read:organization", "read:user"]
DOCKER_TIMEOUT_S = 300


def protection_rules(admin_user: str) -> list[dict[str, Any]]:
    """In creation (= priority) order; the first rule matching a branch applies."""
    common = {"enable_force_push": False, "enable_status_check": False}
    return [
        {"rule_name": "main", "enable_push": True, "enable_push_whitelist": True,
         "push_whitelist_usernames": [admin_user], "enable_merge_whitelist": True,
         "merge_whitelist_usernames": [admin_user], "required_approvals": 1, **common},
        {"rule_name": "bot/**", "enable_push": True, "enable_push_whitelist": False, **common},
        {"rule_name": "**", "enable_push": True, "enable_push_whitelist": True,
         "push_whitelist_usernames": [admin_user], **common},
    ]  # fmt: skip


class GiteaAdmin:
    def __init__(self, base_url: str, token: str, client: httpx.Client | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self._token = token
        self.client = client or httpx.Client(timeout=30)

    @property
    def token(self) -> str:
        return self._token

    def api(
        self, method: str, path: str, auth: tuple[str, str] | None = None, **kw: Any
    ) -> httpx.Response:
        headers = {} if auth else {"Authorization": f"token {self._token}"}
        r = self.client.request(
            method, f"{self.base_url}/api/v1{path}", headers=headers, auth=auth, **kw
        )
        return r

    def _ok(self, r: httpx.Response, what: str) -> httpx.Response:
        if r.status_code >= 400:
            raise RuntimeError(f"Gitea {what} failed: HTTP {r.status_code}")
        return r

    def repo_git_url(self, org: str, name: str) -> str:
        return f"{self.base_url}/{org}/{name}.git"

    def username(self) -> str:
        return str(self._ok(self.api("GET", "/user"), "whoami").json()["login"])

    def ensure_org(self, org: str) -> bool:
        if self.api("GET", f"/orgs/{org}").status_code == 200:
            return False
        self._ok(
            self.api("POST", "/orgs", json={"username": org, "visibility": "private"}), "create org"
        )
        return True

    def ensure_user(self, user: str) -> bool:
        if self.api("GET", f"/users/{user}").status_code == 200:
            return False
        self._ok(
            self.api("POST", "/admin/users", json={
                "username": user, "email": f"{user}@localhost.invalid",
                "password": secrets.token_urlsafe(24), "must_change_password": False,
            }),
            "create bot user",
        )  # fmt: skip
        return True

    def ensure_team(self, org: str, user: str) -> bool:
        changed = False
        teams = self._ok(self.api("GET", f"/orgs/{org}/teams"), "list teams").json()
        team = next((t for t in teams if t["name"] == TEAM), None)
        if team is None:
            team = self._ok(
                self.api("POST", f"/orgs/{org}/teams", json={
                    "name": TEAM, "permission": "write", "includes_all_repositories": True,
                    "units": ["repo.code", "repo.pulls"],
                    "units_map": {"repo.code": "write", "repo.pulls": "write"},
                }),
                "create team",
            ).json()  # fmt: skip
            changed = True
        if self.api("GET", f"/teams/{team['id']}/members/{user}").status_code != 200:
            self._ok(self.api("PUT", f"/teams/{team['id']}/members/{user}"), "add team member")
            changed = True
        return changed

    def token_belongs_to(self, token: str, user: str) -> bool:
        r = self.client.get(
            f"{self.base_url}/api/v1/user", headers={"Authorization": f"token {token}"}
        )
        return r.status_code == 200 and r.json().get("login") == user

    def new_token(self, user: str) -> str:
        """Reset the bot's (random, never stored) password, then create a token with it."""
        pw = secrets.token_urlsafe(24)
        self._ok(
            self.api("PATCH", f"/admin/users/{user}",
                     json={"password": pw, "must_change_password": False, "login_name": user,
                           "source_id": 0}),
            "reset bot password",
        )  # fmt: skip
        name = f"cifixer-executor-{secrets.token_hex(4)}"
        r = self._ok(
            self.api(
                "POST",
                f"/users/{user}/tokens",
                auth=(user, pw),
                json={"name": name, "scopes": BOT_SCOPES},
            ),
            "create bot token",
        )
        return str(r.json()["sha1"])

    def ensure_repo(self, org: str, name: str) -> bool:
        if self.api("GET", f"/repos/{org}/{name}").status_code == 200:
            return False
        self._ok(
            self.api("POST", f"/orgs/{org}/repos",
                     json={"name": name, "private": True, "auto_init": False, "default_branch": "main"}),
            "create repo",
        )  # fmt: skip
        return True

    def create_scratch_repo(self, org: str, name: str) -> None:
        """A throwaway repo with one initial commit on main (M3c: the live G4 tests run in one and
        delete it afterwards, since Gitea refuses to delete any branch a protection rule matches)."""
        self._ok(
            self.api("POST", f"/orgs/{org}/repos",
                     json={"name": name, "private": True, "auto_init": True,
                           "default_branch": "main"}),
            "create scratch repo",
        )  # fmt: skip

    def delete_repo(self, org: str, name: str) -> None:
        r = self.api("DELETE", f"/repos/{org}/{name}")
        if r.status_code != 404:
            self._ok(r, "delete repo")

    def close_pull(self, org: str, repo: str, number: int) -> None:
        self._ok(
            self.api("PATCH", f"/repos/{org}/{repo}/pulls/{number}", json={"state": "closed"}),
            "close pull request",
        )

    def delete_branch(self, org: str, repo: str, branch: str) -> bool:
        """True when the branch is gone (deleted or never there); False when Gitea refuses
        because a protection rule matches it."""
        r = self.api("DELETE", f"/repos/{org}/{repo}/branches/{branch}")
        if r.status_code in (204, 404):
            return True
        if r.status_code == 403:
            return False
        self._ok(r, "delete branch")
        return True

    def ensure_protection(self, org: str, name: str, admin_user: str) -> list[str]:
        have = {
            r["rule_name"]
            for r in self._ok(
                self.api("GET", f"/repos/{org}/{name}/branch_protections"), "list rules"
            ).json()
        }
        created = []
        for rule in protection_rules(admin_user):
            if rule["rule_name"] not in have:
                self._ok(
                    self.api("POST", f"/repos/{org}/{name}/branch_protections", json=rule),
                    "protect branch",
                )
                created.append(rule["rule_name"])
        return created


LIVE_TEST_PREFIX = "bot/live-"


def cleanup_live_tests(admin: GiteaAdmin, org: str, repo: str) -> dict[str, list[Any]]:
    """Close the open PRs from `bot/live-*` branches and try to delete those branches (M3c: the
    M4 live G4 tests left them in the job repo). Nothing else is touched."""
    pulls = admin._ok(
        admin.api("GET", f"/repos/{org}/{repo}/pulls", params={"state": "open", "limit": 50}),
        "list pull requests",
    ).json()
    closed = []
    for pr in pulls:
        if pr["head"]["ref"].startswith(LIVE_TEST_PREFIX):
            admin.close_pull(org, repo, pr["number"])
            closed.append(pr["number"])
    branches = admin._ok(
        admin.api("GET", f"/repos/{org}/{repo}/branches", params={"limit": 50}), "list branches"
    ).json()
    deleted, protected = [], []
    for b in (x["name"] for x in branches):
        if b.startswith(LIVE_TEST_PREFIX):
            (deleted if admin.delete_branch(org, repo, b) else protected).append(b)
    return {"closed": sorted(closed), "deleted": deleted, "protected": protected}


@dataclass
class SetupReport:
    org: str
    bot_user: str
    created: list[str] = field(default_factory=list)
    token_written: bool = False
    seeded: list[str] = field(default_factory=list)


def set_env_var(path: Path, key: str, value: str) -> None:
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    out, done = [], False
    for line in lines:
        if line.split("=", 1)[0].strip() == key:
            out.append(f"{key}={value}")
            done = True
        else:
            out.append(line)
    if not done:
        out.append(f"{key}={value}")
    path.write_text("\n".join(out) + "\n", encoding="utf-8", newline="\n")


def setup_gitea(
    admin: GiteaAdmin, org: str, env_path: Path, bot_user: str = BOT_USER,
    bot_token_env: str | None = "GITEA_BOT_TOKEN",
) -> SetupReport:  # fmt: skip
    report = SetupReport(org=org, bot_user=bot_user)
    if admin.ensure_org(org):
        report.created.append(f"org {org}")
    if admin.ensure_user(bot_user):
        report.created.append(f"user {bot_user}")
    if admin.ensure_team(org, bot_user):
        report.created.append(f"team {TEAM} membership")
    current = (dotenv_values(env_path).get("GITEA_BOT_TOKEN") or "") if env_path.exists() else ""
    if not (current and admin.token_belongs_to(current, bot_user)):
        set_env_var(env_path, "GITEA_BOT_TOKEN", admin.new_token(bot_user))
        report.token_written = True
    del bot_token_env  # kept for call compatibility; the key is always GITEA_BOT_TOKEN
    return report


def _docker(argv: list[str], run: Callable[..., Any]) -> Any:
    return run(argv, capture_output=True, timeout=DOCKER_TIMEOUT_S)


def export_baseline(job: Job, run: Callable[..., Any] = subprocess.run) -> tuple[bytes, str]:
    """The job image's HEAD as a git bundle, and its sha. Refuses an image whose digest differs
    from the manifest or whose /work/repo is not clean."""
    r = _docker(["docker", "image", "inspect", "--format", "{{.Id}}", job.image_tag], run)
    if r.returncode != 0 or r.stdout.decode().strip() != job.image_digest:
        raise RuntimeError(f"image digest mismatch for {job.job_id} ({job.image_tag})")

    def git_in_image(*args: str) -> Any:
        return _docker(
            ["docker", "run", "--rm", "--network", "none", "--entrypoint", "git", job.image_tag,
             "-C", "/work/repo", *args], run,
        )  # fmt: skip

    status = git_in_image("status", "--porcelain")
    if status.returncode != 0 or status.stdout.strip():
        raise RuntimeError(f"/work/repo in {job.image_tag} is not clean (git status --porcelain)")
    if git_in_image("diff", "HEAD", "--quiet").returncode != 0:
        raise RuntimeError(f"/work/repo in {job.image_tag} is not clean (git diff HEAD)")
    sha = git_in_image("rev-parse", "HEAD").stdout.decode().strip()
    bundle = git_in_image("bundle", "create", "-", "HEAD")
    if bundle.returncode != 0 or not bundle.stdout:
        raise RuntimeError(f"git bundle failed in {job.image_tag}")
    return bundle.stdout, sha


def seed_repo(
    admin: GiteaAdmin, org: str, job: Job, db: HostDB,
    export: Callable[[Job], tuple[bytes, str]] = export_baseline, git: GitRunner = run_git,
) -> str:  # fmt: skip
    """Create `<org>/<project>-<bug>`, push the image baseline as main, protect it, record it."""
    name = repo_name(job)
    bundle, sha = export(job)
    known = db.gitea_repo(job.job_id)
    if known is not None and known.baseline_sha == sha and known.repo == f"{org}/{name}":
        return admin.repo_git_url(org, name)
    if known is not None:
        raise ValueError(
            f"{job.job_id} was seeded at {known.baseline_sha}, the image now has {sha}"
        )
    admin.ensure_repo(org, name)
    url = admin.repo_git_url(org, name)
    with tempfile.TemporaryDirectory() as tmp:
        bfile = Path(tmp) / "baseline.bundle"
        bfile.write_bytes(bundle)
        bare = Path(tmp) / "baseline.git"
        env = git_auth_env(admin.token)
        for args in (
            ["clone", "--bare", "--quiet", str(bfile), str(bare)],
            ["-C", str(bare), "push", "--quiet", url, f"{sha}:refs/heads/main"],
        ):
            r = git(args, env, None)
            if r.returncode != 0:
                raise RuntimeError(
                    f"git {args[0] if args[0] != '-C' else args[2]} failed: {r.stderr[-300:]}"
                )
    admin.ensure_protection(org, name, admin.username())
    db.record_gitea_repo(job.job_id, f"{org}/{name}", sha)
    return url


def print_report(report: SetupReport) -> None:
    print(f"org: {report.org}; bot user: {report.bot_user}")
    print(f"created: {', '.join(report.created) or 'nothing (already set up)'}")
    print(f"GITEA_BOT_TOKEN written to .env: {report.token_written}")
    for line in report.seeded:
        print(f"seeded: {line}")


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="Gitea setup for G4 (org, bot, protection, repos)")
    ap.add_argument("--seed-job", action="append", default=[], help="dev.v1 job id to seed")
    ap.add_argument("--env-file", type=Path, default=REPO_ROOT / ".env")
    ap.add_argument(
        "--cleanup-live-tests", metavar="REPO",
        help="close PRs from bot/live-* branches in REPO and try to delete those branches",
    )  # fmt: skip
    args = ap.parse_args(argv)
    token = (
        dotenv_values(args.env_file).get("GITEA_ADMIN_TOKEN")
        or os.environ.get("GITEA_ADMIN_TOKEN")
        or ""
    ).strip()
    if not token or token == "replace-me":
        raise SystemExit("GITEA_ADMIN_TOKEN is not set in .env (see the manual steps)")
    settings = load_settings(args.env_file)
    admin = GiteaAdmin(settings.gitea_url, token)
    if args.cleanup_live_tests:
        out = cleanup_live_tests(admin, settings.gitea_org, args.cleanup_live_tests)
        print(f"closed PRs: {out['closed']}; deleted branches: {out['deleted']}")
        if out["protected"]:
            print(f"refused (protected; a rule matches every branch): {out['protected']}")
        return
    report = setup_gitea(admin, settings.gitea_org, args.env_file)
    dev = load_jobs([MANIFESTS[1]])
    db = HostDB(settings.host_db_path)
    for job_id in args.seed_job:
        if job_id not in dev:
            raise SystemExit(f"{job_id} is not a dev.v1 job (M4 seeds dev.v1 jobs only)")
        url = seed_repo(admin, settings.gitea_org, dev[job_id], db)
        rec = db.gitea_repo(job_id)
        assert rec is not None
        report.seeded.append(
            f"{job_id} -> {url.replace('.git', '')} (baseline {rec.baseline_sha[:12]})"
        )
    print_report(report)


if __name__ == "__main__":
    sys.exit(main())
