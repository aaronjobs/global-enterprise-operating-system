"""Tests for the local, file-only GEOS execution runtime."""

import json
import time
from pathlib import Path
from urllib.error import URLError

import pytest

from geos.harness import (
    AgentHarnessConfig,
    ApprovalTokenClaims,
    RetryPolicy,
    create_approval_token,
)
from geos.runtime import (
    ExecutionError,
    LocalModelClient,
    _model_endpoint,
    execute_request,
    run_local_agent,
    write_workspace_file,
)


def make_config(workspace):
    return AgentHarnessConfig.model_validate(
        {
            "apiVersion": "geos.harness/v1",
            "kind": "AgentHarnessConfig",
            "metadata": {"name": "runtime-test"},
            "runtime": {
                "mode": "dry-run",
                "workspace_path": str(workspace),
                "sandbox": {"provider": "disabled"},
            },
            "supervisor": {
                "id": "supervisor",
                "model": {
                    "provider": "local",
                    "name": "supervisor",
                    "base_url": "http://127.0.0.1:1234/v1",
                },
                "routing": {"allowed_sub_agents": ["compute-agent"]},
            },
            "sub_agents": {
                "compute-agent": {
                    "role": "Repository assistant",
                    "model": {
                        "provider": "local",
                        "name": "compute-agent",
                        "base_url": "http://127.0.0.1:1234/v1",
                    },
                    "permissions": {
                        "read": ["docs/**"],
                        "write": ["artifacts/**"],
                    },
                    "retries": {"max_attempts": 1, "backoff_seconds": 0},
                }
            },
            "memory": {
                "short_term": {"backend": "in-memory-session", "max_messages": 4},
                "long_term": {"backend": "disabled"},
            },
            "telemetry": {
                "evaluations": {
                    "suite_path": "evals/geos-smoke.jsonl",
                    "min_pass_rate": 1.0,
                }
            },
            "approval_gates": {
                "default_policy": "require-approval-for-mutations",
                "gates": [
                    {
                        "id": "protected-write",
                        "triggers": [{"action": "write"}],
                        "require_qa_policy_pass": True,
                        "approvers": ["reviewer"],
                    }
                ],
            },
        }
    )


class FakeClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def complete(self, model, messages, timeout_seconds, retries):
        self.calls.append((model.name, messages, timeout_seconds, retries))
        return self.responses.pop(0)


def test_local_model_client_calls_openai_compatible_endpoint(monkeypatch):
    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self):
            return b'{"choices":[{"message":{"content":"ok"}}]}'

    captured = {}
    attempts = 0

    def fake_urlopen(request, timeout):
        nonlocal attempts
        attempts += 1
        captured["url"] = request.full_url
        captured["timeout"] = timeout
        captured["payload"] = json.loads(request.data.decode("utf-8"))
        if attempts == 1:
            raise URLError("temporary")
        return Response()

    monkeypatch.setattr("geos.runtime.urlopen", fake_urlopen)
    config = make_config(Path(".").resolve())
    result = LocalModelClient().complete(
        config.supervisor.model,
        [{"role": "user", "content": "hello"}],
        7,
        RetryPolicy(max_attempts=2, backoff_seconds=0),
    )
    assert result == "ok"
    assert attempts == 2
    assert captured["url"] == "http://127.0.0.1:1234/v1/chat/completions"
    assert captured["timeout"] == 7
    assert captured["payload"]["model"] == "supervisor"


def test_model_endpoint_rejects_nonlocal_servers():
    config = make_config(Path(".").resolve())
    model = config.supervisor.model.model_copy(update={"base_url": "https://models.example/v1"})
    with pytest.raises(ExecutionError, match="localhost or a loopback"):
        _model_endpoint(model)


def test_supervisor_routes_to_allowlisted_agent_and_returns_final(tmp_path):
    config = make_config(tmp_path)
    client = FakeClient(
        [
            json.dumps(
                {
                    "agent_id": "compute-agent",
                    "task": "Answer 6 times 7.",
                    "plan": "Compute the product.",
                }
            ),
            "42",
            json.dumps({"final": "The answer is 42."}),
        ]
    )
    assert run_local_agent(config, "What is 6 times 7?", client) == "The answer is 42."
    assert [call[0] for call in client.calls] == [
        "supervisor",
        "compute-agent",
        "supervisor",
    ]
    assert all(call[2] == config.runtime.step_timeout_seconds for call in client.calls)


def test_unsupported_memory_and_sandbox_modes_fail_with_guidance(tmp_path):
    config = make_config(tmp_path)
    config.memory.long_term.backend = "postgres-pgvector"
    with pytest.raises(ExecutionError, match="set memory.long_term.backend to disabled"):
        run_local_agent(config, "Do a task", FakeClient([]))

    config.memory.long_term.backend = "disabled"
    config.runtime.sandbox.provider = "container"
    with pytest.raises(ExecutionError, match="set runtime.sandbox.provider to disabled"):
        run_local_agent(config, "Do a task", FakeClient([]))

    config.runtime.sandbox.provider = "disabled"
    config.telemetry.redact_pii_and_secrets = False
    with pytest.raises(ExecutionError, match="Unredacted telemetry is unsupported"):
        run_local_agent(config, "Do a task", FakeClient([]))

    config.telemetry.redact_pii_and_secrets = True
    config.memory.short_term.compaction_strategy = "summarize-older-turns"
    with pytest.raises(ExecutionError, match="compaction_strategy to truncate-oldest-messages"):
        run_local_agent(config, "Do a task", FakeClient([]))


def test_dry_run_read_is_confined_to_allowed_utf8_files(tmp_path):
    config = make_config(tmp_path)
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "readme.txt").write_text("café", encoding="utf-8")
    client = FakeClient(
        [
            json.dumps(
                {
                    "agent_id": "compute-agent",
                    "task": "Summarize the provided file.",
                    "plan": "Read the supplied content.",
                }
            ),
            "It says café.",
            json.dumps({"final": "The file says café."}),
        ]
    )
    assert (
        execute_request(
            config,
            "Summarize docs/readme.txt",
            action="read",
            target_path="docs/readme.txt",
            client=client,
        )
        == "The file says café."
    )
    assert "café" in client.calls[0][1][1]["content"]
    with pytest.raises(ExecutionError, match="lacks read permission"):
        execute_request(
            config,
            "Read this",
            action="read",
            target_path="README.md",
            client=FakeClient([]),
        )


def test_file_operations_reject_traversal_and_symlink_escape(tmp_path):
    outside = tmp_path.parent / "outside-runtime.txt"
    outside.write_text("outside", encoding="utf-8")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "link.txt").symlink_to(outside)
    (workspace / "inside-target.txt").write_text("inside", encoding="utf-8")
    (workspace / "inside-link.txt").symlink_to(workspace / "inside-target.txt")
    with pytest.raises(ExecutionError, match="safe relative path"):
        write_workspace_file(workspace, "../outside-runtime.txt", "blocked")
    with pytest.raises(ExecutionError, match="symlinks"):
        write_workspace_file(workspace, "link.txt", "blocked")
    with pytest.raises(ExecutionError, match="symlinks"):
        write_workspace_file(workspace, "inside-link.txt", "blocked")
    assert outside.read_text(encoding="utf-8") == "outside"


def test_write_requires_eval_suite_permissions_and_single_use_approval(
    tmp_path, monkeypatch
):
    config = make_config(tmp_path)
    eval_dir = tmp_path / "evals"
    eval_dir.mkdir()
    (eval_dir / "geos-smoke.jsonl").write_text(
        json.dumps({"prompt": "Return 42.", "expected_contains": "42"}) + "\n",
        encoding="utf-8",
    )
    config.telemetry.evaluations.min_pass_rate = 0.0
    with pytest.raises(ExecutionError, match="min_pass_rate must be greater than zero"):
        execute_request(
            config,
            "Generate the result.",
            action="write",
            target_path="artifacts/result.txt",
            client=FakeClient([]),
            mode="controlled-live",
        )
    config.telemetry.evaluations.min_pass_rate = 1.0
    with pytest.raises(ExecutionError, match="Writes remain disabled"):
        execute_request(
            config,
            "Generate the result.",
            action="write",
            target_path="artifacts/result.txt",
            client=FakeClient(["wrong"]),
            mode="controlled-live",
        )
    assert not (tmp_path / "artifacts" / "result.txt").exists()
    signing_key = "test-signing-key-that-is-at-least-32-bytes"
    monkeypatch.setenv("GEOS_APPROVAL_HMAC_KEY", signing_key)
    monkeypatch.setenv("GEOS_APPROVAL_DB", str(tmp_path / "approvals.sqlite3"))
    now = int(time.time())
    token = create_approval_token(
        ApprovalTokenClaims(
            jti="runtime-test-write-approval",
            approver_id="reviewer",
            gate_id="protected-write",
            action="write",
            target_path="artifacts/result.txt",
            issued_at=now,
            expires_at=now + 120,
        ),
        signing_key,
    )
    client = FakeClient(
        [
            "42",
            json.dumps(
                {
                    "agent_id": "compute-agent",
                    "task": "Write the requested result.",
                    "plan": "Return the result as plain text.",
                }
            ),
            "Generated result.",
            json.dumps({"final": "Generated result."}),
        ]
    )
    assert (
        execute_request(
            config,
            "Generate the result.",
            action="write",
            target_path="artifacts/result.txt",
            approval_tokens=[token],
            client=client,
            mode="controlled-live",
        )
        == "Generated result."
    )
    assert (tmp_path / "artifacts" / "result.txt").read_text(encoding="utf-8") == (
        "Generated result."
    )
    with pytest.raises(ExecutionError, match="already been used"):
        execute_request(
            config,
            "Generate the result again.",
            action="write",
            target_path="artifacts/result.txt",
            approval_tokens=[token],
            client=FakeClient(
                [
                    "42",
                    json.dumps(
                        {
                            "agent_id": "compute-agent",
                            "task": "Write the requested result.",
                            "plan": "Return the result as plain text.",
                        }
                    ),
                    "Generated result.",
                    json.dumps({"final": "Generated result."}),
                ]
            ),
            mode="controlled-live",
        )
