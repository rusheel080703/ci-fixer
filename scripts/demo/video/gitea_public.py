"""Make the local Gitea repo cifixer/black-17 readable without a login, for the demo video's PR shot.

    .venv-video\\Scripts\\python.exe scripts\\demo\\video\\gitea_public.py           # apply
    .venv-video\\Scripts\\python.exe scripts\\demo\\video\\gitea_public.py --check   # read-only

Gitea hides a public repo inside a private org from anonymous users, so this sets the org
`cifixer` to visibility "public" and the repo to private=false. The org's other repos stay private
(their own flag is unchanged). Branch protection is not touched. The admin token is read from
.env (GITEA_ADMIN_TOKEN) and never printed. Prints only HTTP status codes."""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request

from common import ROOT

GITEA = "http://127.0.0.1:3000"
ORG, REPO = "cifixer", "black-17"


def admin_token() -> str:
    for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
        if line.startswith("GITEA_ADMIN_TOKEN="):
            return line.split("=", 1)[1].strip().strip('"')
    raise SystemExit("GITEA_ADMIN_TOKEN not in .env")


def anon_status(path: str) -> int:
    try:
        with urllib.request.urlopen(f"{GITEA}{path}", timeout=10) as r:
            return int(r.status)
    except urllib.error.HTTPError as e:
        return int(e.code)


def patch(path: str, body: dict[str, object], token: str) -> str:
    """PATCH and report the status plus the fields we asked to change as Gitea returns them
    (Gitea 1.23.8 answers 200 to an org visibility change without applying it)."""
    req = urllib.request.Request(
        f"{GITEA}/api/v1{path}", data=json.dumps(body).encode(), method="PATCH",
        headers={"Authorization": f"token {token}", "Content-Type": "application/json"},
    )  # fmt: skip
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            got = json.load(r)
            return f"{r.status} now {{{', '.join(f'{k}={got.get(k)!r}' for k in body)}}}"
    except urllib.error.HTTPError as e:
        return str(e.code)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="only report anonymous access")
    args = ap.parse_args()
    if not args.check:
        tok = admin_token()
        print(
            f"PATCH /orgs/{ORG} visibility=public -> {patch(f'/orgs/{ORG}', {'visibility': 'public'}, tok)}"
        )
        print(
            f"PATCH /repos/{ORG}/{REPO} private=false -> {patch(f'/repos/{ORG}/{REPO}', {'private': False}, tok)}"
        )
    code = anon_status(f"/{ORG}/{REPO}")
    print(f"anonymous GET /{ORG}/{REPO} -> {code}")
    others = {r: anon_status(f"/{ORG}/{r}") for r in ("thefuck-10", "tornado-11")}
    print(f"anonymous GET other repos (expect 404): {others}")
    return 0 if code == 200 else 1


if __name__ == "__main__":
    sys.exit(main())
