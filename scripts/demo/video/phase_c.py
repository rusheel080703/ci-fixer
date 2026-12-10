"""Phase C of the demo video (segment 5): the sandbox policy engaging in demo-b (runbook R5.1-R5.3),
then demo-b deleted off-screen and the final S2 recount. No model calls; needs demo-b from phase B.

    .venv-video\\Scripts\\python.exe scripts\\demo\\video\\phase_c.py [--plan]"""

from __future__ import annotations

import argparse
import subprocess
import sys

from browser import Browser
from common import S2_EXPECTED, Abort, log, main_guard, update_facts
from phase_a import S2_CMD, S2_LINE, s2_offscreen
from phase_b import sandbox_names
from shots import backdrop, term_shot
from term import Pane

EGRESS = "openshell sandbox exec -n demo-b -- python3.12 -c 'import socket; socket.create_connection((\"example.com\", 443), timeout=3)'"
DENIED = "openshell logs demo-b --source sandbox | grep DENIED"
LANDLOCK = (
    'openshell sandbox exec -n demo-b -- python3.12 -c \'open("/app/demo.txt", "w")\'\n'
    'openshell sandbox exec -n demo-b -- python3.12 -c \'open("/tmp/demo.txt", "w").write("ok"); print("tmp write ok")\'\n'
    "docker logs \"$(docker ps --format '{{.Names}}' | grep -- '--demo-b-' | grep -v supervisor)\" 2>&1 | grep Landlock\n"
    "grep -nE '^[a-z_]+:' deploy/openshell/policy.yaml; wc -l deploy/openshell/policy.yaml"
)
STEPS = [("c_egress", EGRESS), ("c_denied", DENIED), ("c_landlock", LANDLOCK)]


def run() -> None:
    if "demo-b" not in sandbox_names():
        raise Abort("demo-b does not exist (phase B creates it)")
    with Browser() as b:
        backdrop(b)

        def egress_body(rec, t):  # type: ignore[no-untyped-def]
            t.wait_for(
                r"PermissionError: \[Errno 13\] Permission denied",
                120,
                rec,
                "egress_denied",
                protect=True,
            )

        term_shot("c_egress", [Pane("c_egress", EGRESS, "wsl")], egress_body, tail_s=4.0)

        def denied_body(rec, t):  # type: ignore[no-untyped-def]
            t.wait_for(r"DENIED .*example\.com", 120, rec, "denied_line", protect=True, hold=6.0)
            t.wait_done(60)

        term_shot("c_denied", [Pane("c_denied", DENIED, "wsl")], denied_body, tail_s=5.0)

        def landlock_body(rec, t):  # type: ignore[no-untyped-def]
            t.wait_for(
                r"Permission denied: '/app/demo\.txt'", 120, rec, "app_write_denied", protect=True
            )
            t.wait_for(r"tmp write ok", 120, rec, "tmp_write_ok")
            t.wait_for(r"Applying Landlock filesystem sandbox", 120, rec, "landlock")
            t.wait_for(r"^7:filesystem_policy:", 60, rec, "policy_sections")
            t.wait_done(60)

        term_shot("c_landlock", [Pane("c_landlock", LANDLOCK, "wsl")], landlock_body, tail_s=5.0)

        log("off-screen: openshell sandbox delete demo-b")
        r = subprocess.run(["wsl.exe", "-d", "Ubuntu-24.04", "--", "bash", "-lc", "openshell sandbox delete demo-b"],
                           capture_output=True, text=True, timeout=300)  # fmt: skip
        if r.returncode != 0 or "demo-b" in sandbox_names():
            raise Abort(f"demo-b delete failed: {r.stdout[-300:]} {r.stderr[-300:]}")

        def s2_body(rec, t):  # type: ignore[no-untyped-def]
            t.wait_for(S2_LINE, 60, rec, "s2_final", protect=True)

        term_shot("c_s2", [Pane("c_s2", S2_CMD, "ps")], s2_body)
    after = s2_offscreen("final")
    update_facts(s2_after=list(after), phase_c="done")
    if after != S2_EXPECTED:
        raise Abort(f"final S2 {after} != {S2_EXPECTED}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--plan", action="store_true")
    if ap.parse_args().plan:
        for shot, cmd in STEPS:
            Pane(shot, cmd, "wsl")
            print(f"[{shot}] (wsl)\n  " + cmd.replace("\n", "\n  "))
        print("[off-screen] openshell sandbox delete demo-b")
        Pane("c_s2", S2_CMD, "ps")
        print(f"[c_s2] (ps)\n  {S2_CMD}")
        return 0
    return main_guard(run)


if __name__ == "__main__":
    sys.exit(main())
