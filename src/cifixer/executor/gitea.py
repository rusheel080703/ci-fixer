"""Gitea access for the executor (M4) and the setup script (G4).

One Gitea repo per job, `<org>/<project>-<bug>` (e.g. `cifixer/thefuck-10`; review change 2): jobs
of one project have different baselines. The repo's `main` is the job image's HEAD, the single
"buggy version baseline" commit every stored diff is relative to (review change 1), recorded in
the host DB table `gitea_repos` at seeding.

Git runs as argv lists (never a shell). The token reaches git only through the environment
(`GIT_CONFIG_COUNT/KEY_0/VALUE_0` -> `http.extraHeader`), never in argv or a URL, so it does not
show in process listings or error text. All repository work is done on bare repos (index-only
apply, `commit-tree`), so host line-ending and file-mode settings never touch the content.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

import httpx

from cifixer.schemas import Job

GIT_TIMEOUT_S = 300
# Host git settings that must not alter repository bytes.
_SAFE_CFG = ["-c", "core.autocrlf=false", "-c", "core.filemode=false", "-c", "safe.directory=*"]


def repo_name(job: Job) -> str:
    """`bugsinpy:thefuck-10` -> `thefuck-10`."""
    return job.job_id.split(":", 1)[-1]


def git_auth_env(token: str | None) -> dict[str, str]:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="echo")
    if token:
        env |= {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "http.extraHeader",
            "GIT_CONFIG_VALUE_0": f"Authorization: token {token}",
        }
    return env


@dataclass(frozen=True)
class GitResult:
    returncode: int
    stdout: str
    stderr: str


GitRunner = Callable[[Sequence[str], Mapping[str, str], str | None], GitResult]


def run_git(args: Sequence[str], env: Mapping[str, str], stdin: str | None = None) -> GitResult:
    """`git <safe config> <args>`; argv only, bounded by GIT_TIMEOUT_S. stdin goes in as UTF-8
    bytes: text-mode pipes on Windows would turn the diff's LF line endings into CRLF."""
    p = subprocess.run(
        ["git", *_SAFE_CFG, *args],
        input=None if stdin is None else stdin.encode("utf-8"),
        capture_output=True,
        env=dict(env),
        timeout=GIT_TIMEOUT_S,
    )
    return GitResult(
        p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")
    )


class GiteaError(RuntimeError):
    pass


class GiteaClient:
    """The executor's Gitea API client (bot token). Every method takes the job, not the project."""

    def __init__(self, base_url: str, org: str, token: str, client: httpx.Client | None = None):
        self.base_url = base_url.rstrip("/")
        self.org = org
        self._token = token
        self.client = client or httpx.Client(timeout=30)

    @property
    def token(self) -> str:
        return self._token

    def clone_url(self, job: Job) -> str:
        return f"{self.base_url}/{self.org}/{repo_name(job)}.git"

    def _api(self, method: str, path: str, **kw: object) -> httpx.Response:
        try:
            return self.client.request(
                method, f"{self.base_url}/api/v1{path}",
                headers={"Authorization": f"token {self._token}"}, **kw,  # type: ignore[arg-type]
            )  # fmt: skip
        except httpx.HTTPError as exc:
            raise GiteaError(f"Gitea {method} {path} failed: {type(exc).__name__}") from None

    def find_pull(self, job: Job, head: str) -> str | None:
        """html_url of an open or closed PR from branch `head`, or None."""
        r = self._api(
            "GET", f"/repos/{self.org}/{repo_name(job)}/pulls", params={"state": "all", "limit": 50}
        )
        if r.status_code != 200:
            raise GiteaError(f"Gitea list pulls failed: HTTP {r.status_code}")
        for pr in r.json():
            if (pr.get("head") or {}).get("ref") == head:
                return str(pr["html_url"])
        return None

    def create_pull(self, job: Job, head: str, base: str, title: str, body: str) -> str:
        r = self._api(
            "POST", f"/repos/{self.org}/{repo_name(job)}/pulls",
            json={"head": head, "base": base, "title": title, "body": body},
        )  # fmt: skip
        if r.status_code not in (200, 201):
            raise GiteaError(f"Gitea create pull failed: HTTP {r.status_code}")
        return str(r.json()["html_url"])
