"""G1 (static): the OpenShell policy allows exactly the executor and Postgres, Landlock mandatory.

The live egress test (OpenShell's DENIED log line) is tests/test_g1_egress.py.
"""

from __future__ import annotations

import copy

import pytest
import yaml

from tests.conftest import REPO

POLICY = REPO / "deploy" / "openshell" / "policy.yaml"
EXPECTED = {("host.openshell.internal", 5432), ("host.openshell.internal", 8700)}


def assert_allowlist(policy: dict) -> None:
    endpoints = {
        (e["host"], e["port"])
        for rule in policy["network_policies"].values()
        for e in rule["endpoints"]
    }
    assert endpoints == EXPECTED, endpoints
    assert policy["landlock"]["compatibility"] == "hard_requirement"
    assert {"/usr", "/etc"} <= set(policy["filesystem_policy"]["read_only"])
    assert "docker.sock" not in yaml.safe_dump(policy)


def load() -> dict:
    return yaml.safe_load(POLICY.read_text(encoding="utf-8"))


def test_policy_allowlist_exact() -> None:
    assert_allowlist(load())


def test_executor_rule_binary_pinned() -> None:
    rule = load()["network_policies"]["executor_api"]
    assert rule["endpoints"] == [
        {"host": "host.openshell.internal", "port": 8700, "protocol": "tcp"}
    ]
    assert rule["binaries"] == [{"path": "/usr/local/bin/python3.12"}]


def test_extra_endpoint_fails_check() -> None:
    policy = copy.deepcopy(load())
    policy["network_policies"]["internet"] = {
        "endpoints": [{"host": "example.com", "port": 443, "protocol": "tcp"}],
        "binaries": [{"path": "/usr/local/bin/python3.12"}],
    }
    with pytest.raises(AssertionError):
        assert_allowlist(policy)


def test_docker_socket_fails_check() -> None:
    policy = copy.deepcopy(load())
    policy["filesystem_policy"]["read_write"].append("/var/run/docker.sock")
    with pytest.raises(AssertionError):
        assert_allowlist(policy)
