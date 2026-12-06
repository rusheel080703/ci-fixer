"""Checkout identity of the running executor (M5, SPEC §7.3 `GET /version`, §10 M5 freeze).

The jobs.v1 evaluation runs the executor from a separate plain git clone checked out at the eval
tag. `checkout_identity` reads the checkout the executor code was imported from; with
`CIFIXER_EVAL_TAG` set, `build()` calls `require_frozen` before anything else, so an executor
started (or restarted) from a dirty, untagged or worktree checkout refuses to run.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import cifixer

PKG_ROOT = Path(cifixer.__file__).resolve().parents[2]  # <checkout>/src/cifixer/__init__.py
GIT_TIMEOUT_S = 30
# The user's normal git config applies: this is our own checkout, not an untrusted job repo, and
# Git for Windows keeps core.autocrlf=true in its system config. Without it a CRLF working-tree
# copy of an LF blob looks modified (M5 pilot finding).


class FrozenCheckoutError(RuntimeError):
    pass


@dataclass(frozen=True)
class CheckoutIdentity:
    git_sha: str
    tags: tuple[str, ...]
    dirty: bool
    plain_clone: bool


UNKNOWN = CheckoutIdentity(git_sha="unknown", tags=(), dirty=True, plain_clone=False)


def checkout_identity(
    root: Path = PKG_ROOT, run: Callable[..., subprocess.CompletedProcess] = subprocess.run
) -> CheckoutIdentity:
    """HEAD sha, tags pointing at HEAD, tracked-file changes, and whether `root/.git` is a
    directory (a plain clone) rather than a worktree's `.git` file. Outside git: UNKNOWN."""

    def git(*args: str) -> subprocess.CompletedProcess:
        return run(["git", "-C", str(root), *args], capture_output=True, text=True,
                   timeout=GIT_TIMEOUT_S)  # fmt: skip

    top = git("rev-parse", "--show-toplevel")
    if top.returncode != 0 or Path(top.stdout.strip()).resolve() != root.resolve():
        return UNKNOWN
    sha = git("rev-parse", "HEAD")
    tags = git("tag", "--points-at", "HEAD")
    status = git("status", "--porcelain", "--untracked-files=no")
    if sha.returncode != 0 or tags.returncode != 0 or status.returncode != 0:
        return UNKNOWN
    return CheckoutIdentity(
        git_sha=sha.stdout.strip(),
        tags=tuple(sorted(t for t in tags.stdout.split() if t)),
        dirty=bool(status.stdout.strip()),
        plain_clone=(root / ".git").is_dir(),
    )


def require_frozen(identity: CheckoutIdentity, tag: str) -> None:
    """Raise FrozenCheckoutError naming every reason this checkout cannot serve the evaluation."""
    problems = []
    if identity.git_sha == "unknown":
        problems.append("not a git checkout")
    if identity.dirty:
        problems.append("dirty checkout")
    if tag not in identity.tags:
        problems.append(f"HEAD is not tagged {tag}")
    if not identity.plain_clone:
        problems.append("not a plain clone (git worktree)")
    if problems:
        raise FrozenCheckoutError("; ".join(problems))
