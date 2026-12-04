"""Model-facing tools. The model can only ask for `exec` (read-and-run, G2 on the executor) and
`apply_patch` (the single write path, checker on the executor); both go through the executor API.
"""

from __future__ import annotations

from typing import Any

EXEC_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "exec",
        "description": (
            "Run one read-only command in the job's container as an argv list (no shell: no "
            "pipes, redirects, ';' or '&&'). Allowed: python -m pytest|unittest, pytest, pip "
            "show|list|freeze, git status|diff|log|show, ls, cat, head, tail, grep, find, "
            "sed -n, cd, export, echo. Files can only be changed with apply_patch."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "argv": {"type": "array", "items": {"type": "string"}, "minItems": 1},
            },
            "required": ["argv"],
        },
    },
}

APPLY_PATCH_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "apply_patch",
        "description": (
            "Apply a unified diff (git diff format, paths relative to the repo root) to the "
            "workspace. The executor's patch checker may reject it; the reason comes back."
        ),
        "parameters": {
            "type": "object",
            "properties": {"diff": {"type": "string", "minLength": 1}},
            "required": ["diff"],
        },
    },
}
