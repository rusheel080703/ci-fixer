"""Read-only checks before the demo recording (run_all.ps1 step 0). Starts, stops and writes nothing.

    .venv-video\\Scripts\\python.exe scripts\\demo\\video\\preflight.py [--skip-display]

Exit 0 only if every check passes; each check prints PASS/FAIL with the value it saw."""

from __future__ import annotations

import argparse
import ctypes
import json
import subprocess
import sys
import urllib.error
import urllib.request

import facts as fx
import hostdb
from common import EXPECTED_GIT_SHA, I5_RUNS, OUT, S2_EXPECTED, ffmpeg_bin

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, seen: object) -> None:
    RESULTS.append((name, ok, str(seen)))
    print(f"{'PASS' if ok else 'FAIL'}  {name}: {seen}", flush=True)


def http(url: str) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return int(r.status), r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return int(e.code), ""
    except OSError as e:
        return 0, type(e).__name__


def sh(argv: list[str], timeout: int = 120) -> str:
    r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    return (r.stdout + r.stderr).strip()


def display() -> tuple[int, int, int]:
    u = ctypes.windll.user32
    u.SetProcessDPIAware()
    w, h = u.GetSystemMetrics(0), u.GetSystemMetrics(1)
    dc = u.GetDC(0)
    dpi = ctypes.windll.gdi32.GetDeviceCaps(dc, 88)  # LOGPIXELSX
    u.ReleaseDC(0, dc)
    return w, h, dpi


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--skip-display", action="store_true", help="for a dry run only")
    a = ap.parse_args()

    if not a.skip_display:
        w, h, dpi = display()
        check(
            "display 1920x1080 at 100% (DPI 96)",
            (w, h, dpi) == (1920, 1080, 96),
            f"{w}x{h} DPI {dpi}",
        )
    try:
        check("ffmpeg present", True, ffmpeg_bin())
    except Exception as exc:  # noqa: BLE001  (reported as a failed check, not swallowed)
        check("ffmpeg present", False, exc)

    code, body = http("http://127.0.0.1:8700/version")
    v = json.loads(body) if code == 200 else {}
    check("executor /version frozen executor-v1", code == 200 and v.get("frozen") is True
          and v.get("tag") == "executor-v1" and v.get("git_sha") == EXPECTED_GIT_SHA and v.get("dirty") is False,
          {k: v.get(k) for k in ("git_sha", "tag", "dirty", "frozen")} if v else code)  # fmt: skip
    code, _ = http("http://127.0.0.1:8701/approvals/none")
    check("approval service up (/approvals/none -> 404)", code == 404, code)
    code, _ = http("http://127.0.0.1:3000/api/v1/version")
    check("Gitea up", code == 200, code)
    code, _ = http("http://127.0.0.1:3000/cifixer/black-17")
    check("cifixer/black-17 readable without login (PR shot)", code == 200, code)

    ps = sh(["docker", "ps", "--format", "{{.Names}} {{.Status}}"])
    check("checkpoints DB healthy", any(ln.startswith("cifixer-checkpoints-db-1") and "healthy" in ln for ln in ps.splitlines()),
          [ln for ln in ps.splitlines() if "checkpoints" in ln])  # fmt: skip
    st = sh(["wsl.exe", "-d", "Ubuntu-24.04", "--", "bash", "-lc", "openshell status"])
    check("OpenShell gateway connected", "Connected" in st, st.splitlines()[:2])
    sb = sh(["wsl.exe", "-d", "Ubuntu-24.04", "--", "bash", "-lc", "openshell sandbox list"])
    check(
        "no demo-a/demo-b sandbox", "demo-a" not in sb and "demo-b" not in sb, sb.splitlines()[:4]
    )
    img = sh(
        [
            "docker",
            "run",
            "--rm",
            "--entrypoint",
            "cat",
            "cifixer-agent:executor-v1",
            "/app/GIT_SHA",
        ]
    )
    check("agent image carries the tag sha (S4)", img.strip() == EXPECTED_GIT_SHA, img[:60])

    with hostdb.connect_ro(hostdb.HOST_DB) as c:
        seeded = c.execute(
            "select repo from gitea_repos where job_id = 'bugsinpy:black-17'"
        ).fetchone()
    check("black-17 seeded in MAIN host DB (S3)", seeded is not None, seeded)
    i5 = hostdb.i5_statuses(I5_RUNS)
    check("I5 approvals pending", all(s == "pending" for s in i5.values()), i5)
    s2 = hostdb.s2_count()
    check("S2 eval DB count", s2 == S2_EXPECTED, s2)

    narr_p = OUT / "narration.json"
    if narr_p.exists():
        narr = fx.read_narration(narr_p)
        combos = [
            {"first_verify": v, "reject": r}
            for v in ("failed", "passed")
            for r in ("ran", "skipped_cap")
        ]
        bad = []
        for f in combos:
            try:
                fx.pick(narr, f)
            except ValueError as exc:
                bad.append(f"{f}: {exc}")
        check(
            "narration.json has a variant for every outcome",
            not bad,
            bad or f"{len(fx.slots(narr))} slots",
        )
        spec = json.loads(
            (OUT.parents[2] / "scripts" / "demo" / "video" / "sections.json").read_text(
                encoding="utf-8"
            )
        )
        keys = [k for k in narr if not k.startswith("_")]
        missing = [k for k in keys if k not in spec]
        check("sections.json covers every narration key", not missing, missing or "ok")
    else:
        check("narration.json present", False, narr_p)

    failed = [n for n, ok, _ in RESULTS if not ok]
    print(
        f"\npreflight: {len(RESULTS) - len(failed)}/{len(RESULTS)} passed"
        + (f"; FAILED: {failed}" if failed else "")
    )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
