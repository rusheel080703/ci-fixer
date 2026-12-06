"""M5 Task 2: the executor's checkout identity (GET /version) and the frozen start refusal
(addendum: the eval executor must run from a clean plain clone whose HEAD carries the eval tag)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from cifixer.executor.checkout import (
    CheckoutIdentity,
    FrozenCheckoutError,
    checkout_identity,
    require_frozen,
)

ENV = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
       "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
       "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}  # fmt: skip


def git(cwd: Path, *args: str) -> str:
    r = subprocess.run(["git", *args], cwd=cwd, env=ENV, capture_output=True, text=True, check=True)
    return r.stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "clone"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    git(root, "add", "a.py")
    git(root, "commit", "-q", "-m", "one")
    return root


def test_identity_reports_sha_tags_clean(repo: Path) -> None:
    git(repo, "tag", "-a", "executor-v1", "-m", "t")
    ident = checkout_identity(repo)
    assert ident.git_sha == git(repo, "rev-parse", "HEAD")
    assert ident.tags == ("executor-v1",)
    assert ident.dirty is False
    assert ident.plain_clone is True


def test_require_frozen_refuses_dirty(repo: Path) -> None:
    git(repo, "tag", "executor-v1")
    (repo / "a.py").write_text("x = 2\n", encoding="utf-8")
    with pytest.raises(FrozenCheckoutError, match="dirty checkout"):
        require_frozen(checkout_identity(repo), "executor-v1")


def test_require_frozen_refuses_untagged(repo: Path) -> None:
    with pytest.raises(FrozenCheckoutError, match="HEAD is not tagged executor-v1"):
        require_frozen(checkout_identity(repo), "executor-v1")


def test_require_frozen_refuses_wrong_tag(repo: Path) -> None:
    git(repo, "tag", "m5-pilot-1")
    with pytest.raises(FrozenCheckoutError, match="HEAD is not tagged executor-v1"):
        require_frozen(checkout_identity(repo), "executor-v1")


def test_require_frozen_refuses_worktree(repo: Path, tmp_path: Path) -> None:
    git(repo, "tag", "executor-v1")
    wt = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", "--detach", str(wt), "executor-v1")
    ident = checkout_identity(wt)
    assert ident.plain_clone is False
    with pytest.raises(FrozenCheckoutError, match="not a plain clone"):
        require_frozen(ident, "executor-v1")


def test_require_frozen_accepts_tagged_clean_clone(repo: Path) -> None:
    git(repo, "tag", "executor-v1")
    (repo / "untracked.txt").write_text("ignored by the dirty check\n", encoding="utf-8")
    assert require_frozen(checkout_identity(repo), "executor-v1") is None


def test_identity_outside_git_is_unknown(tmp_path: Path) -> None:
    ident = checkout_identity(tmp_path)
    assert ident == CheckoutIdentity(git_sha="unknown", tags=(), dirty=True, plain_clone=False)
    with pytest.raises(FrozenCheckoutError):
        require_frozen(ident, "executor-v1")


def test_identity_uses_the_users_git_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # M5 pilot finding: Git for Windows sets core.autocrlf=true in its system config. With system
    # and global config disabled, a CRLF working-tree copy of an LF blob looked modified, so a clean
    # clone was refused as "dirty checkout".
    cfg = tmp_path / "gitconfig"
    cfg.write_text("[core]\n\tautocrlf = true\n", encoding="utf-8")
    env = {**ENV, "GIT_CONFIG_GLOBAL": str(cfg)}
    root = tmp_path / "crlf"
    root.mkdir()

    def g(*args: str) -> None:
        subprocess.run(["git", *args], cwd=root, env=env, capture_output=True, check=True)

    g("init", "-q", "-b", "main")
    (root / "notes.md").write_bytes(b"line one\r\nline two\r\n")
    g("add", "notes.md")
    g("commit", "-q", "-m", "one")
    g("tag", "executor-v1")
    (root / "notes.md").unlink()
    g("checkout", "--", "notes.md")  # rewritten with CRLF by autocrlf
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    ident = checkout_identity(root)
    assert ident.dirty is False
    require_frozen(ident, "executor-v1")
