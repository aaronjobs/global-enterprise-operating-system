"""GEOS Agent Harness policy validation and fail-closed gate evaluation."""

from __future__ import annotations

import argparse
import base64
import binascii
import fnmatch
import hashlib
import hmac
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path, PurePosixPath
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, field_validator, model_validator


APPROVAL_MAX_TTL_SECONDS = 300
SENSITIVE_KEY_PATTERN = re.compile(
    r"(password|secret|token|authorization|api[_-]?key|access[_-]?key)",
    re.IGNORECASE,
)
EMAIL_PATTERN = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.IGNORECASE)
PHONE_PATTERN = re.compile(r"(?<!\w)\+?\d[\d .()-]{7,}\d(?!\w)")
SECRET_ASSIGNMENT_PATTERN = re.compile(
    r"\b(password|secret|token|api[_-]?key|access[_-]?key)\b\s*[:=]\s*\S+",
    re.IGNORECASE,
)


class HarnessMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1)
    description: str = ""


class SandboxConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: Literal["disabled", "local", "container", "openshell"] = "container"
    network_access: Literal["none", "restricted", "full"] = "restricted"
    read_only_workspace_default: bool = True


class RuntimeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["dry-run", "specialist-review", "controlled-live"] = "dry-run"
    max_turns: int = Field(default=16, ge=1, le=200)
    step_timeout_seconds: int = Field(default=120, ge=5, le=3600)
    workspace_path: str = "."
    sandbox: SandboxConfig = Field(default_factory=SandboxConfig)


class ModelConfig(BaseModel):
    model_config = ConfigDict(extra="allow")
    provider: str | None = None
    name: str = Field(min_length=1)
    temperature: float = Field(default=0.0, ge=0.0, le=2.0)
    max_tokens: int | None = Field(default=None, ge=1)
    base_url: str = "http://127.0.0.1:1234/v1"
    api_key_env: str | None = None


class SupervisorRouting(BaseModel):
    model_config = ConfigDict(extra="forbid")
    allowed_sub_agents: list[str] = Field(min_length=1)
    require_plan_before_dispatch: bool = True
    max_parallel_sub_agents: int = Field(default=2, ge=1, le=32)


class SupervisorConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1)
    role: str = "Orchestrator"
    model: ModelConfig
    routing: SupervisorRouting


class AgentPermissions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    read: list[str] = Field(default_factory=list)
    write: list[str] = Field(default_factory=list)


class RetryPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_attempts: int = Field(default=2, ge=1, le=10)
    backoff_seconds: float = Field(default=2.0, ge=0.0, le=300.0)


class SubAgentConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: str = Field(min_length=1)
    model: ModelConfig
    permissions: AgentPermissions = Field(default_factory=AgentPermissions)
    tools: list[str] = Field(default_factory=list)
    retries: RetryPolicy = Field(default_factory=RetryPolicy)


class ShortTermMemory(BaseModel):
    model_config = ConfigDict(extra="forbid")
    backend: str = "in-memory-session"
    max_messages: int = Field(default=40, ge=1)
    compaction_strategy: str = "truncate-oldest-messages"


class LongTermMemory(BaseModel):
    model_config = ConfigDict(extra="forbid")
    backend: str = "postgres-pgvector"
    dsn_env: str = "GEOS_MEMORY_DSN"
    namespace_isolation: str = "per-tenant-and-run"
    retention_days: int = Field(default=90, ge=1)


class ArtifactCache(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = "artifacts/geos-cache"
    content_addressed: bool = True


class MemoryConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    short_term: ShortTermMemory = Field(default_factory=ShortTermMemory)
    long_term: LongTermMemory = Field(default_factory=LongTermMemory)
    artifact_cache: ArtifactCache = Field(default_factory=ArtifactCache)


class TraceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    exporter: Literal["otlp", "jsonl-file"] = "jsonl-file"
    endpoint_env: str | None = None
    fallback_path: str = "artifacts/geos-telemetry/traces.jsonl"


class MetricsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    track_tokens: bool = True
    track_latency_ms: bool = True
    track_tool_failures: bool = True


class EvalsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    suite_path: str = "evals/geos-smoke.jsonl"
    fail_on_regression: bool = False
    min_pass_rate: float = Field(default=0.9, ge=0.0, le=1.0)


class TelemetryConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = True
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    redact_pii_and_secrets: bool = True
    traces: TraceConfig = Field(default_factory=TraceConfig)
    metrics: MetricsConfig = Field(default_factory=MetricsConfig)
    evaluations: EvalsConfig = Field(default_factory=EvalsConfig)


class GateTrigger(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tool_category: str | None = None
    path_glob: str | None = None
    action: Literal["read", "write", "publish", "tool_call"] | None = None
    estimated_cost_usd_gt: float | None = Field(default=None, ge=0.0)

    @model_validator(mode="after")
    def require_condition(self) -> GateTrigger:
        if not any((self.tool_category, self.path_glob, self.action, self.estimated_cost_usd_gt is not None)):
            raise ValueError("A gate trigger must define at least one condition.")
        return self


class ApprovalGate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1)
    triggers: list[GateTrigger] = Field(min_length=1)
    require_qa_policy_pass: bool = False
    approvers: list[str] = Field(default_factory=list)
    timeout_minutes: int = Field(default=60, ge=1)
    on_timeout: Literal["deny", "escalate"] = "deny"


class ApprovalGatesConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    default_policy: Literal["require-approval-for-mutations"] = "require-approval-for-mutations"
    gates: list[ApprovalGate] = Field(default_factory=list)


class AgentHarnessConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    apiVersion: str
    kind: Literal["AgentHarnessConfig"]
    metadata: HarnessMetadata
    runtime: RuntimeConfig = Field(default_factory=RuntimeConfig)
    supervisor: SupervisorConfig
    sub_agents: dict[str, SubAgentConfig]
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    telemetry: TelemetryConfig = Field(default_factory=TelemetryConfig)
    approval_gates: ApprovalGatesConfig = Field(default_factory=ApprovalGatesConfig)

    @field_validator("apiVersion")
    @classmethod
    def check_api_version(cls, value: str) -> str:
        if not value.startswith("geos.harness/"):
            raise ValueError(f"Unsupported apiVersion: {value}")
        return value

    @model_validator(mode="after")
    def check_routing_targets(self) -> AgentHarnessConfig:
        missing = [
            agent_id
            for agent_id in self.supervisor.routing.allowed_sub_agents
            if agent_id not in self.sub_agents
        ]
        if missing:
            raise ValueError(f"Supervisor routes to undefined sub_agents: {', '.join(missing)}")
        if self.approval_gates.default_policy == "require-approval-for-mutations" and not self.approval_gates.gates:
            raise ValueError("Default mutation policy requires at least one approval gate.")
        return self


class ActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent_id: str = Field(min_length=1)
    action: Literal["read", "write", "publish", "tool_call"] = "tool_call"
    tool_category: str | None = None
    target_path: str | None = Field(default=None, min_length=1)
    estimated_cost_usd: float = Field(default=0.0, ge=0.0)
    qa_policy_passed: StrictBool = False
    approval_tokens: list[str] = Field(default_factory=list)


class ApprovalTokenClaims(BaseModel):
    model_config = ConfigDict(extra="forbid")
    jti: str = Field(min_length=16)
    approver_id: str = Field(min_length=1)
    gate_id: str = Field(min_length=1)
    action: Literal["read", "write", "publish", "tool_call"]
    target_path: str | None = None
    tool_category: str | None = None
    issued_at: StrictInt = Field(gt=0)
    expires_at: StrictInt = Field(gt=0)


def _normalize_path(value: str) -> str | None:
    normalized = value.replace("\\", "/")
    path = PurePosixPath(normalized)
    if ".." in path.parts:
        return None
    return path.as_posix()


def _path_is_allowed(target_path: str, patterns: list[str]) -> bool:
    normalized_path = _normalize_path(target_path)
    if normalized_path is None:
        return False
    for pattern in patterns:
        normalized_pattern = pattern.replace("\\", "/")
        if ".." in PurePosixPath(normalized_pattern).parts:
            continue
        if fnmatch.fnmatchcase(normalized_path, normalized_pattern):
            return True
        if not any(char in normalized_pattern for char in "*?["):
            prefix = normalized_pattern.rstrip("/")
            if normalized_path == prefix or normalized_path.startswith(prefix + "/"):
                return True
    return False


def _encode_token_part(payload: bytes) -> str:
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def create_approval_token(claims: ApprovalTokenClaims, signing_key: str) -> str:
    if len(signing_key.encode("utf-8")) < 32:
        raise ValueError("Approval signing key must be at least 32 bytes.")
    payload = json.dumps(claims.model_dump(mode="json"), sort_keys=True, separators=(",", ":")).encode("utf-8")
    encoded_payload = _encode_token_part(payload)
    signature = hmac.new(signing_key.encode("utf-8"), encoded_payload.encode("ascii"), hashlib.sha256).digest()
    return f"{encoded_payload}.{_encode_token_part(signature)}"


def _decode_approval_token(token: str, signing_key: str, now: int) -> ApprovalTokenClaims | None:
    if len(signing_key.encode("utf-8")) < 32:
        return None
    try:
        encoded_payload, encoded_signature = token.split(".", maxsplit=1)
        signature = base64.urlsafe_b64decode(encoded_signature + "=" * (-len(encoded_signature) % 4))
        expected = hmac.new(signing_key.encode("utf-8"), encoded_payload.encode("ascii"), hashlib.sha256).digest()
        if not hmac.compare_digest(signature, expected):
            return None
        payload = base64.urlsafe_b64decode(encoded_payload + "=" * (-len(encoded_payload) % 4))
        claims = ApprovalTokenClaims.model_validate(json.loads(payload))
    except (ValueError, UnicodeDecodeError, binascii.Error, json.JSONDecodeError):
        return None
    lifetime = claims.expires_at - claims.issued_at
    if claims.issued_at > now + 30 or claims.expires_at <= now or lifetime <= 0 or lifetime > APPROVAL_MAX_TTL_SECONDS:
        return None
    if claims.target_path is not None and _normalize_path(claims.target_path) is None:
        return None
    return claims


def _claim_matches_request(claims: ApprovalTokenClaims, gate: ApprovalGate, request: ActionRequest) -> bool:
    claim_path = _normalize_path(claims.target_path) if claims.target_path is not None else None
    request_path = _normalize_path(request.target_path) if request.target_path is not None else None
    return (
        claims.gate_id == gate.id
        and claims.action == request.action
        and claims.approver_id in gate.approvers
        and claim_path == request_path
        and claims.tool_category == request.tool_category
    )


def _consume_approvals(claims: list[ApprovalTokenClaims]) -> bool:
    database_path = Path(os.environ.get("GEOS_APPROVAL_DB", "artifacts/geos-approvals.sqlite3"))
    database_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(database_path, timeout=5.0) as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS approval_audit (
                jti TEXT PRIMARY KEY,
                gate_id TEXT NOT NULL,
                approver_id TEXT NOT NULL,
                action TEXT NOT NULL,
                target_path TEXT,
                tool_category TEXT,
                issued_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                consumed_at INTEGER NOT NULL
            )
            """
        )
        try:
            connection.execute("BEGIN IMMEDIATE")
            for claim in claims:
                connection.execute(
                    """
                    INSERT INTO approval_audit (
                        jti, gate_id, approver_id, action, target_path, tool_category,
                        issued_at, expires_at, consumed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        claim.jti,
                        claim.gate_id,
                        claim.approver_id,
                        claim.action,
                        claim.target_path,
                        claim.tool_category,
                        claim.issued_at,
                        claim.expires_at,
                        int(time.time()),
                    ),
                )
            connection.commit()
        except sqlite3.IntegrityError:
            connection.rollback()
            return False
    return True


def _redact_telemetry_value(value: Any, key: str = "") -> Any:
    if SENSITIVE_KEY_PATTERN.search(key):
        return "[REDACTED]"
    if isinstance(value, dict):
        return {item_key: _redact_telemetry_value(item_value, str(item_key)) for item_key, item_value in value.items()}
    if isinstance(value, list):
        return [_redact_telemetry_value(item) for item in value]
    if isinstance(value, str):
        text = SECRET_ASSIGNMENT_PATTERN.sub(r"\1=[REDACTED]", value)
        text = EMAIL_PATTERN.sub("[REDACTED_EMAIL]", text)
        return PHONE_PATTERN.sub("[REDACTED_PHONE]", text)
    return value


def evaluate_gates(config: AgentHarnessConfig, request: ActionRequest, runtime_mode: str) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    matched_gates: list[ApprovalGate] = []

    if runtime_mode not in {"dry-run", "specialist-review", "controlled-live"}:
        return False, [f"Blocked: unsupported runtime mode '{runtime_mode}'."]
    if runtime_mode == "dry-run" and request.action in {"write", "publish"}:
        reasons.append("Blocked: mutations are disabled in dry-run mode.")

    if request.agent_id != config.supervisor.id and request.agent_id not in config.sub_agents:
        reasons.append(f"Blocked: unknown agent_id '{request.agent_id}'.")
        return False, reasons
    if request.agent_id == config.supervisor.id:
        reasons.append("Blocked: supervisor is routing-only and cannot execute actions.")

    if request.agent_id in config.sub_agents:
        sub_agent = config.sub_agents[request.agent_id]
        if request.action == "tool_call":
            if not request.tool_category or request.tool_category not in sub_agent.tools:
                reasons.append(f"Blocked: '{request.agent_id}' is not allowed to use tool '{request.tool_category or '<unspecified>'}'.")
            if request.target_path and _normalize_path(request.target_path) is None:
                reasons.append("Blocked: tool_call target_path contains parent traversal.")
        elif not request.target_path:
            reasons.append(f"Blocked: '{request.agent_id}' {request.action} action requires a target_path.")
        elif request.action == "read" and not _path_is_allowed(request.target_path, sub_agent.permissions.read):
            reasons.append(f"Blocked: '{request.agent_id}' lacks read permission for '{request.target_path}'.")
        elif request.action in {"write", "publish"} and not _path_is_allowed(request.target_path, sub_agent.permissions.write):
            reasons.append(f"Blocked: '{request.agent_id}' lacks write permission for '{request.target_path}'.")

    normalized_target = _normalize_path(request.target_path) if request.target_path else None

    def trigger_matches(trigger: GateTrigger) -> bool:
        conditions: list[bool] = []
        if trigger.tool_category is not None:
            conditions.append(request.tool_category == trigger.tool_category)
        if trigger.action is not None:
            conditions.append(request.action == trigger.action)
        if trigger.path_glob is not None:
            normalized_glob = trigger.path_glob.replace("\\", "/")
            conditions.append(
                normalized_target is not None
                and ".." not in PurePosixPath(normalized_glob).parts
                and fnmatch.fnmatchcase(normalized_target, normalized_glob)
            )
        if trigger.estimated_cost_usd_gt is not None:
            conditions.append(request.estimated_cost_usd > trigger.estimated_cost_usd_gt)
        return bool(conditions) and all(conditions)

    for gate in config.approval_gates.gates:
        if any(trigger_matches(trigger) for trigger in gate.triggers):
            matched_gates.append(gate)
            if gate.require_qa_policy_pass and not request.qa_policy_passed:
                reasons.append(f"Gate '{gate.id}' requires qa_policy_passed=true.")

    if request.action in {"write", "publish"} and not matched_gates:
        reasons.append("Blocked: default policy requires a matching approval gate for mutations.")

    signing_key = os.environ.get("GEOS_APPROVAL_HMAC_KEY", "")
    now = int(time.time())
    valid_claims = [
        claim
        for token in request.approval_tokens
        if (claim := _decode_approval_token(token, signing_key, now)) is not None
    ]
    claims_by_gate: list[ApprovalTokenClaims] = []
    for gate in matched_gates:
        matching = next((claim for claim in valid_claims if _claim_matches_request(claim, gate, request)), None)
        if matching is None:
            reasons.append(f"Gate '{gate.id}' requires a valid, unexpired approval token bound to this action and target.")
        else:
            claims_by_gate.append(matching)

    if reasons:
        return False, reasons
    if claims_by_gate and not _consume_approvals(claims_by_gate):
        return False, ["Blocked: an approval token has already been used."]
    return True, ["Allowed"]


def load_harness_config(path: Path) -> AgentHarnessConfig:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("Harness YAML must parse to a mapping.")
    return AgentHarnessConfig.model_validate(raw)


def write_telemetry_record(config: AgentHarnessConfig, payload: dict[str, Any]) -> None:
    if not config.telemetry.enabled:
        return
    out_path = Path(config.telemetry.traces.fallback_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    record = _redact_telemetry_value(payload) if config.telemetry.redact_pii_and_secrets else payload
    with out_path.open("a", encoding="utf-8") as file_handle:
        file_handle.write(json.dumps(record) + "\n")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="GEOS Agent Harness validator and gate runner.")
    parser.add_argument("--config", type=Path, default=Path("geos-harness.yaml"))
    subparsers = parser.add_subparsers(dest="command", required=True)

    validate_parser = subparsers.add_parser("validate", help="Validate geos-harness.yaml schema and routing.")
    validate_parser.add_argument("--config", type=Path, default=argparse.SUPPRESS)

    run_parser = subparsers.add_parser("run", help="Evaluate an action against approval gates.")
    run_parser.add_argument("--config", type=Path, default=argparse.SUPPRESS)
    run_parser.add_argument("--task", required=True)
    run_parser.add_argument("--mode", choices=["dry-run", "specialist-review", "controlled-live"])
    run_parser.add_argument("--agent-id", default="compute-agent")
    run_parser.add_argument("--action", choices=["read", "write", "publish", "tool_call"], default="tool_call")
    run_parser.add_argument("--tool-category")
    run_parser.add_argument("--target-path")
    run_parser.add_argument("--cost-usd", type=float, default=0.0)
    run_parser.add_argument("--qa-passed", action="store_true")
    run_parser.add_argument(
        "--approval-token-stdin",
        action="store_true",
        help="Read one token or a JSON array of tokens from stdin.",
    )

    execute_parser = subparsers.add_parser(
        "execute", help="Run a local OpenAI-compatible model through the GEOS supervisor."
    )
    execute_parser.add_argument("--config", type=Path, default=argparse.SUPPRESS)
    execute_parser.add_argument("--task", required=True)
    execute_parser.add_argument(
        "--mode", choices=["dry-run", "specialist-review", "controlled-live"]
    )
    execute_parser.add_argument("--agent-id")
    execute_parser.add_argument(
        "--action", choices=["task", "read", "write"], default="task"
    )
    execute_parser.add_argument("--target-path")
    execute_parser.add_argument(
        "--workspace",
        type=Path,
        help="Workspace root for file operations (defaults to runtime.workspace_path).",
    )
    execute_parser.add_argument(
        "--approval-token-stdin",
        action="store_true",
        help="Read one token or a JSON array of tokens from stdin.",
    )
    return parser


def _read_approval_tokens() -> list[str]:
    raw = sys.stdin.read().strip()
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        return [raw]
    if isinstance(value, str):
        return [value]
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return value
    raise ValueError("Approval token input must be a token string or JSON array.")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        config = load_harness_config(args.config)
    except Exception as exc:
        print(f"CONFIG ERROR: {exc}", file=sys.stderr)
        return 2

    if args.command == "validate":
        print(f"VALID: {config.metadata.name} ({len(config.sub_agents)} sub-agents)")
        return 0

    if args.command == "execute":
        from geos.runtime import ExecutionError, execute_command

        try:
            return execute_command(config, args)
        except (ExecutionError, sqlite3.Error) as exc:
            print(f"EXECUTION ERROR: {exc}", file=sys.stderr)
            return 1

    try:
        approval_tokens = _read_approval_tokens() if args.approval_token_stdin else []
        request = ActionRequest(
            agent_id=args.agent_id,
            action=args.action,
            tool_category=args.tool_category,
            target_path=args.target_path,
            estimated_cost_usd=args.cost_usd,
            qa_policy_passed=args.qa_passed,
            approval_tokens=approval_tokens,
        )
    except (ValueError, TypeError) as exc:
        print(f"REQUEST ERROR: {exc}", file=sys.stderr)
        return 2

    mode = args.mode or config.runtime.mode
    try:
        allowed, reasons = evaluate_gates(config, request, runtime_mode=mode)
    except sqlite3.Error as exc:
        print(f"APPROVAL STORE ERROR: {exc}", file=sys.stderr)
        return 2

    record = {
        "task": args.task,
        "mode": mode,
        "agent_id": request.agent_id,
        "action": request.action,
        "allowed": allowed,
        "reasons": reasons,
    }
    write_telemetry_record(config, {key: value for key, value in record.items() if key != "task"})
    print(json.dumps(record, indent=2))
    return 0 if allowed else 1


if __name__ == "__main__":
    raise SystemExit(main())
