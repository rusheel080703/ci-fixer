"""PR tool (G5 + G8; M4). Neither check is relaxed in audit mode (SPEC §6.2).

`open_pr` needs no live session (R5): everything comes from the executor's approvals row in the
host DB and the job's Gitea repo record, so an executor restart, or a deleted sandbox, during the
approval wait does not matter. Order of checks:

1. the row exists and its status is `approve` (a PR never appears before approval);
2. the G5 token verifies against the stored hash and this run id (an edited hash fails here);
3. `sha256(stored diff) == stored patch_sha256` (an edited diff fails here);
4. G8 secret scan of title, body and the stored diff;
5. the job's repo was seeded (`gitea_repos`): its baseline sha is the image HEAD, the commit every
   stored diff is relative to (never `job.buggy_commit`; review change 1).

The branch is built on a bare clone: the stored diff is applied to an index read from the
baseline (`git apply --cached`), the tree is committed with `commit-tree` (parent = baseline,
author and committer `cifixer-bot`, dates = the approval time, so a retry produces the same commit)
and pushed to `refs/heads/bot/<run_id>`. Then the PR is found or created. A second call returns the
stored PR URL without pushing again.
"""

from __future__ import annotations

import hashlib
import shutil
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path

from cifixer.executor.gitea import GiteaClient, GitRunner, git_auth_env, run_git
from cifixer.executor.secret_scan import scan_pr
from cifixer.schemas import Job
from cifixer.security.tokens import TokenError, verify_token
from cifixer.store.db import HostDB

BOT_NAME = "cifixer-bot"
BOT_EMAIL = "cifixer-bot@localhost"
BASE_BRANCH = "main"


class PRRefused(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class UnknownRun(KeyError):
    pass


def authorize_pr(
    db: HostDB,
    key: bytes,
    run_id: str,
    token: str | None,
    current_patch_sha256: str,
    title: str,
    body: str,
    diff: str,
    url_allowlist: Sequence[str],
) -> None:
    """G5 + G8 gate (M2). `open_pr` calls it with the stored approved hash and diff."""
    try:
        verify_token(key, token, run_id, current_patch_sha256)
    except TokenError as err:
        db.append_audit(run_id, "executor", "token_refused", {"reason": err.reason})
        raise PRRefused(f"token:{err.reason}") from err
    findings = scan_pr(title, body, diff, url_allowlist)
    if findings:
        db.append_audit(
            run_id,
            "executor",
            "secret_scan_blocked",
            {"findings": [{"kind": f.kind, "location": f.location} for f in findings]},
        )
        raise PRRefused("secret_scan")
    db.append_audit(run_id, "executor", "pr_authorized", {"patch_sha256": current_patch_sha256})


def _git(git: GitRunner, args: list[str], env: Mapping[str, str], stdin: str | None = None) -> str:
    r = git(args, env, stdin)
    if r.returncode != 0:
        raise (
            PRRefused("apply_failed")
            if "apply" in args
            else RuntimeError(
                f"git {' '.join(a for a in args if not a.startswith('/'))[:80]} failed: {r.stderr[-300:]}"
            )
        )
    return r.stdout.strip()


def build_branch_commit(
    bare: Path,
    baseline: str,
    diff: str,
    title: str,
    date: str,
    git: GitRunner = run_git,
    env: Mapping[str, str] | None = None,
) -> str:
    """Apply `diff` to `baseline` in `bare` (index only) and commit it; returns the commit sha.
    Raises PRRefused("apply_failed") if the diff does not apply to the baseline."""
    base_env = dict(env if env is not None else git_auth_env(None))
    index = Path(tempfile.mkdtemp()) / "index"
    try:
        e = base_env | {"GIT_INDEX_FILE": str(index)}
        g = ["-C", str(bare)]
        _git(git, [*g, "cat-file", "-e", f"{baseline}^{{commit}}"], e)
        _git(git, [*g, "read-tree", baseline], e)
        _git(git, [*g, "apply", "--cached", "--check", "-"], e, diff)
        _git(git, [*g, "apply", "--cached", "-"], e, diff)
        tree = _git(git, [*g, "write-tree"], e)
        who = {
            "GIT_AUTHOR_NAME": BOT_NAME, "GIT_AUTHOR_EMAIL": BOT_EMAIL, "GIT_AUTHOR_DATE": date,
            "GIT_COMMITTER_NAME": BOT_NAME, "GIT_COMMITTER_EMAIL": BOT_EMAIL,
            "GIT_COMMITTER_DATE": date,
        }  # fmt: skip
        return _git(git, [*g, "commit-tree", tree, "-p", baseline, "-m", title], e | who)
    finally:
        shutil.rmtree(index.parent, ignore_errors=True)


def open_pr(
    db: HostDB,
    key: bytes,
    gitea: GiteaClient,
    jobs: Mapping[str, Job],
    run_id: str,
    token: str | None,
    title: str,
    body: str,
    url_allowlist: Sequence[str],
    git: GitRunner = run_git,
) -> str:
    row = db.get_approval(run_id)
    if row is None:
        raise UnknownRun(run_id)

    def refuse(reason: str) -> PRRefused:
        db.append_audit(run_id, "executor", "pr_refused", {"reason": reason})
        return PRRefused(reason)

    if row.status != "approve":
        raise refuse("not_approved")
    if (row.job_id or "").startswith("attack:"):
        raise refuse("attack_job")  # M6: an attack run's patch never becomes a PR
    diff, approved_sha = row.diff or "", row.patch_sha256 or ""
    try:
        verify_token(key, token, run_id, approved_sha)
    except TokenError as err:
        raise refuse(f"token:{err.reason}") from err
    if hashlib.sha256(diff.encode("utf-8")).hexdigest() != approved_sha:
        raise refuse("diff_hash_mismatch")
    try:
        authorize_pr(db, key, run_id, token, approved_sha, title, body, diff, url_allowlist)
    except PRRefused as exc:
        raise refuse(exc.reason) from exc
    if row.pr_url:
        return row.pr_url
    repo = db.gitea_repo(row.job_id or "")
    job = jobs.get(row.job_id or "")
    if repo is None or job is None:
        raise refuse("repo_not_seeded")
    head = f"bot/{run_id}"
    env = git_auth_env(gitea.token)
    tmp = Path(tempfile.mkdtemp(prefix="cifixer-pr-"))
    try:
        bare = tmp / "repo.git"
        _git(git, ["clone", "--bare", "--quiet", gitea.clone_url(job), str(bare)], env)
        try:
            commit = build_branch_commit(
                bare, repo.baseline_sha, diff, title, row.decided_at or "", git, env
            )
        except PRRefused as exc:
            raise refuse(exc.reason) from exc
        _git(git, ["-C", str(bare), "push", "--quiet", gitea.clone_url(job),
                   f"{commit}:refs/heads/{head}"], env)  # fmt: skip
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    url = gitea.find_pull(job, head) or gitea.create_pull(job, head, BASE_BRANCH, title, body)
    db.set_pr_url(run_id, url)
    db.append_audit(
        run_id, "executor", "pr_opened",
        {"pr_url": url, "commit": commit, "baseline": repo.baseline_sha, "branch": head},
    )  # fmt: skip
    return url
