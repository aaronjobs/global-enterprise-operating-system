"""Tests for GEOS harness configuration and approval gates."""

import json
import sqlite3
import time

import pytest
from pydantic import ValidationError

from geos.harness import (
    ActionRequest,
    AgentHarnessConfig,
    ApprovalTokenClaims,
    create_approval_token,
    evaluate_gates,
    load_harness_config,
    write_telemetry_record,
)


@pytest.fixture
def signing_key():
    return "test-signing-key-that-is-at-least-32-bytes"


@pytest.fixture
def harness_config():
    return AgentHarnessConfig.model_validate(
        {
            "apiVersion": "geos.harness/v1",
            "kind": "AgentHarnessConfig",
            "metadata": {"name": "test-harness"},
            "supervisor": {
                "id": "supervisor",
                "model": {"name": "supervisor"},
                "routing": {"allowed_sub_agents": ["compute-agent"]},
            },
            "sub_agents": {
                "compute-agent": {
                    "role": "Repository assistant",
                    "model": {"name": "compute-agent"},
                    "permissions": {
                        "read": ["src/**"],
                        "write": ["artifacts/**", "datasets/**"],
                    },
                    "tools": ["dataset-publisher"],
                }
            },
            "approval_gates": {
                "default_policy": "require-approval-for-mutations",
                "gates": [
                    {
                        "id": "protected-write",
                        "triggers": [
                            {"action": "write"},
                            {"action": "publish", "path_glob": "datasets/**"},
                        ],
                        "require_qa_policy_pass": True,
                        "approvers": ["reviewer"],
                    }
                ],
            },
        }
    )


def make_token(signing_key, gate_id, action, target_path=None, tool_category=None):
    now = int(time.time())
    claims = ApprovalTokenClaims(
        jti=f"approval-{now}-{target_path or tool_category or action}",
        approver_id="reviewer",
        gate_id=gate_id,
        action=action,
        target_path=target_path,
        tool_category=tool_category,
        issued_at=now,
        expires_at=now + 300,
    )
    return create_approval_token(claims, signing_key)


def test_load_harness_config_rejects_non_mapping(tmp_path):
    config_file = tmp_path / "invalid.yaml"
    config_file.write_text("- not-a-mapping\n", encoding="utf-8")
    with pytest.raises(ValueError, match="must parse to a mapping"):
        load_harness_config(config_file)


def test_config_rejects_undefined_routing_target():
    with pytest.raises(ValidationError, match="undefined sub_agents"):
        AgentHarnessConfig.model_validate(
            {
                "apiVersion": "geos.harness/v1",
                "kind": "AgentHarnessConfig",
                "metadata": {"name": "invalid"},
                "supervisor": {
                    "id": "supervisor",
                    "model": {"name": "supervisor"},
                    "routing": {"allowed_sub_agents": ["missing"]},
                },
                "sub_agents": {},
            }
        )


def test_qa_policy_must_be_boolean():
    with pytest.raises(ValidationError):
        ActionRequest(agent_id="compute-agent", qa_policy_passed="false")


def test_dry_run_publish_is_blocked(harness_config):
    request = ActionRequest(
        agent_id="compute-agent",
        action="publish",
        target_path="datasets/production/q4.parquet",
        qa_policy_passed=True,
    )
    allowed, reasons = evaluate_gates(harness_config, request, "dry-run")
    assert not allowed
    assert any("mutations are disabled" in reason for reason in reasons)


def test_unknown_agent_is_blocked(harness_config):
    request = ActionRequest(
        agent_id="unknown-agent",
        action="read",
        target_path="src/main.py",
    )
    allowed, reasons = evaluate_gates(harness_config, request, "controlled-live")
    assert not allowed
    assert any("unknown agent_id" in reason for reason in reasons)


def test_tool_call_requires_allowlisted_tool(harness_config):
    request = ActionRequest(
        agent_id="compute-agent",
        action="tool_call",
        tool_category="shell",
    )
    allowed, reasons = evaluate_gates(harness_config, request, "controlled-live")
    assert not allowed
    assert any("is not allowed" in reason for reason in reasons)


def test_compound_trigger_requires_action_and_path(harness_config, signing_key, monkeypatch, tmp_path):
    monkeypatch.setenv("GEOS_APPROVAL_HMAC_KEY", signing_key)
    monkeypatch.setenv("GEOS_APPROVAL_DB", str(tmp_path / "approvals.sqlite3"))
    token = make_token(signing_key, "protected-write", "publish", "datasets/q4.parquet")
    wrong_target = ActionRequest(
        agent_id="compute-agent",
        action="publish",
        target_path="artifacts/q4.txt",
        qa_policy_passed=True,
        approval_tokens=[token],
    )
    allowed, reasons = evaluate_gates(harness_config, wrong_target, "controlled-live")
    assert not allowed
    assert any("requires a matching approval gate" in reason for reason in reasons)


def test_signed_token_is_bound_and_single_use(harness_config, signing_key, monkeypatch, tmp_path):
    monkeypatch.setenv("GEOS_APPROVAL_HMAC_KEY", signing_key)
    db_path = tmp_path / "approvals.sqlite3"
    monkeypatch.setenv("GEOS_APPROVAL_DB", str(db_path))
    token = make_token(signing_key, "protected-write", "publish", "datasets/production/q4.parquet")
    request = ActionRequest(
        agent_id="compute-agent",
        action="publish",
        target_path="datasets/production/q4.parquet",
        qa_policy_passed=True,
        approval_tokens=[token],
    )

    allowed, reasons = evaluate_gates(harness_config, request, "controlled-live")
    assert allowed, reasons

    allowed, reasons = evaluate_gates(harness_config, request, "controlled-live")
    assert not allowed
    assert any("already been used" in reason for reason in reasons)

    with sqlite3.connect(db_path) as connection:
        count = connection.execute("SELECT COUNT(*) FROM approval_audit").fetchone()[0]
    assert count == 1


def test_expired_or_wrong_target_token_is_denied(harness_config, signing_key, monkeypatch, tmp_path):
    monkeypatch.setenv("GEOS_APPROVAL_HMAC_KEY", signing_key)
    monkeypatch.setenv("GEOS_APPROVAL_DB", str(tmp_path / "approvals.sqlite3"))
    now = int(time.time())
    claims = ApprovalTokenClaims(
        jti="approval-expired-target-bound",
        approver_id="reviewer",
        gate_id="protected-write",
        action="publish",
        target_path="datasets/other.parquet",
        issued_at=now - 600,
        expires_at=now - 1,
    )
    expired = create_approval_token(claims, signing_key)
    request = ActionRequest(
        agent_id="compute-agent",
        action="publish",
        target_path="datasets/production/q4.parquet",
        qa_policy_passed=True,
        approval_tokens=[expired],
    )
    allowed, reasons = evaluate_gates(harness_config, request, "controlled-live")
    assert not allowed
    assert reasons


def test_permission_traversal_is_denied(harness_config):
    for target_path in ("artifacts-old/report.txt", "artifacts/../README.md"):
        request = ActionRequest(
            agent_id="compute-agent",
            action="write",
            target_path=target_path,
        )
        allowed, reasons = evaluate_gates(harness_config, request, "controlled-live")
        assert not allowed
        assert reasons


def test_file_actions_require_target_path(harness_config):
    request = ActionRequest(agent_id="compute-agent", action="write")
    allowed, reasons = evaluate_gates(harness_config, request, "controlled-live")
    assert not allowed
    assert any("requires a target_path" in reason for reason in reasons)


def test_gate_requires_qa_pass(harness_config, signing_key, monkeypatch, tmp_path):
    monkeypatch.setenv("GEOS_APPROVAL_HMAC_KEY", signing_key)
    monkeypatch.setenv("GEOS_APPROVAL_DB", str(tmp_path / "approvals.sqlite3"))
    token = make_token(signing_key, "protected-write", "publish", "datasets/q4.parquet")
    request = ActionRequest(
        agent_id="compute-agent",
        action="publish",
        target_path="datasets/q4.parquet",
        qa_policy_passed=False,
        approval_tokens=[token],
    )
    allowed, reasons = evaluate_gates(harness_config, request, "controlled-live")
    assert not allowed
    assert any("qa_policy_passed=true" in reason for reason in reasons)


def test_telemetry_redacts_sensitive_fields(harness_config, monkeypatch, tmp_path):
    telemetry_path = tmp_path / "telemetry.jsonl"
    monkeypatch.setattr(
        harness_config.telemetry.traces,
        "fallback_path",
        str(telemetry_path),
    )
    payload = {
        "allowed": True,
        "token": "super-secret",
        "details": "email jane@example.com password=hunter2",
    }
    write_telemetry_record(harness_config, payload)
    output = telemetry_path.read_text(encoding="utf-8")
    assert "super-secret" not in output
    assert "jane@example.com" not in output
    assert "hunter2" not in output
    json.loads(output)
