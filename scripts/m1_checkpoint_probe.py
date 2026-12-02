"""M1 durability probe: runs inside the OpenShell sandbox.

`write <thread_id>`: run a one-node graph that stops at interrupt() (a pending
approval) and checkpoints to Postgres on the host.
`read <thread_id>`: in a freshly created sandbox, load the pending interrupt from
Postgres, check it matches, resume with "approve", and check the run completes.

The test passes only if `read` succeeds after `openshell sandbox delete` and a
recreate, so the state cannot have come from the sandbox's own disk.
"""

from __future__ import annotations

import json
import os
import socket
import sys
from typing import TypedDict

from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command, interrupt

PATCH_SHA = "m1-probe-" + "0" * 55


class ProbeState(TypedDict):
    patch_sha256: str
    decision: str | None


def request_approval(state: ProbeState) -> dict[str, str]:
    decision = interrupt({"patch_sha256": state["patch_sha256"]})
    return {"decision": decision}


def build(saver: PostgresSaver) -> CompiledStateGraph:
    g = StateGraph(ProbeState)
    g.add_node("request_approval", request_approval)
    g.add_edge(START, "request_approval")
    g.add_edge("request_approval", END)
    return g.compile(checkpointer=saver)


def main() -> int:
    mode, thread_id = sys.argv[1], sys.argv[2]
    config = {"configurable": {"thread_id": thread_id}}
    report: dict[str, object] = {"mode": mode, "thread_id": thread_id, "host": socket.gethostname()}
    with PostgresSaver.from_conn_string(os.environ["CHECKPOINT_DB_URL"]) as saver:
        if mode == "write":
            saver.setup()
            app = build(saver)
            app.invoke({"patch_sha256": PATCH_SHA, "decision": None}, config)
            snap = app.get_state(config)
            report |= {
                "next": list(snap.next),
                "checkpoint_id": snap.config["configurable"]["checkpoint_id"],
            }
            ok = snap.next == ("request_approval",)
        elif mode == "read":
            app = build(saver)
            snap = app.get_state(config)
            pending = [i.value for t in snap.tasks for i in t.interrupts]
            report |= {
                "next": list(snap.next),
                "checkpoint_id": (snap.config.get("configurable") or {}).get("checkpoint_id"),
                "pending_interrupts": pending,
            }
            ok = snap.next == ("request_approval",) and pending == [{"patch_sha256": PATCH_SHA}]
            if ok:
                final = app.invoke(Command(resume="approve"), config)
                report["resumed_decision"] = final.get("decision")
                ok = final.get("decision") == "approve"
        else:
            raise SystemExit(f"unknown mode {mode!r}; use write or read")
    report["ok"] = ok
    print(json.dumps(report))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
