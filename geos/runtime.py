"""Local, file-only execution runtime for the GEOS harness."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import sys
import time
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import (
    HTTPRedirectHandler,
    ProxyHandler,
    Request,
    build_opener,
)

from geos.harness import (
    ActionRequest,
    AgentHarnessConfig,
    ModelConfig,
    RetryPolicy,
    _normalize_path,
    _path_is_allowed,
    evaluate_gates,
    write_telemetry_record,
)


class ExecutionError(Exception):
    """An execution request could not safely complete."""


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, _request, _file, _code, _message, _headers, _new_url):
        return None


_LOCAL_OPENER = build_opener(ProxyHandler({}), _NoRedirectHandler())


def urlopen(request: Request, timeout: int):
    return _LOCAL_OPENER.open(request, timeout=timeout)


class LocalModelClient:
    """Minimal OpenAI chat-completions client with bounded retries and timeouts."""

    def complete(
        self,
        model: ModelConfig,
        messages: list[dict[str, str]],
        timeout_seconds: int,
        retries: RetryPolicy,
    ) -> str:
        endpoint = _model_endpoint(model)
        headers = {"Content-Type": "application/json"}
        if model.api_key_env:
            api_key = os.environ.get(model.api_key_env)
            if not api_key:
                raise ExecutionError(
                    f"Model API key is missing; set the {model.api_key_env} environment variable."
                )
            headers["Authorization"] = f"Bearer {api_key}"

        payload: dict[str, Any] = {
            "model": model.name,
            "messages": messages,
            "temperature": model.temperature,
        }
        if model.max_tokens is not None:
            payload["max_tokens"] = model.max_tokens
        request = Request(
            endpoint,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )

        for attempt in range(retries.max_attempts):
            try:
                with urlopen(request, timeout=timeout_seconds) as response:
                    body = json.loads(response.read().decode("utf-8"))
                try:
                    content = body["choices"][0]["message"]["content"]
                except (KeyError, IndexError, TypeError):
                    raise ExecutionError(
                        "Local model returned an invalid chat-completions response."
                    ) from None
                if not isinstance(content, str):
                    raise ExecutionError("Model returned a non-text chat completion.")
                return content
            except HTTPError as exc:
                if exc.code < 500 or attempt + 1 == retries.max_attempts:
                    raise ExecutionError(
                        f"Local model request failed with HTTP {exc.code}; "
                        "check the configured local OpenAI-compatible server."
                    ) from None
            except (URLError, TimeoutError, OSError, UnicodeDecodeError, json.JSONDecodeError):
                if attempt + 1 == retries.max_attempts:
                    raise ExecutionError(
                        f"Could not get a valid response from the local model after "
                        f"{retries.max_attempts} attempt(s); check that the server is running "
                        "and increase runtime.step_timeout_seconds if needed."
                    ) from None
            if retries.backoff_seconds:
                time.sleep(retries.backoff_seconds)
        raise ExecutionError("Local model request exhausted its retry policy.")


def _model_endpoint(model: ModelConfig) -> str:
    if model.provider not in (None, "local", "openai-compatible"):
        raise ExecutionError(
            f"Model provider '{model.provider}' is unsupported; configure a local "
            "OpenAI-compatible model."
        )
    try:
        parsed = urlsplit(model.base_url)
    except ValueError:
        raise ExecutionError("Model base_url must be a valid localhost or loopback URL.") from None
    hostname = parsed.hostname
    is_loopback = False
    if hostname:
        try:
            is_loopback = ipaddress.ip_address(hostname).is_loopback
        except ValueError:
            is_loopback = hostname.lower() == "localhost"
    if (
        parsed.scheme not in {"http", "https"}
        or not is_loopback
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ExecutionError(
            "Model base_url must point to localhost or a loopback address."
        )
    try:
        parsed.port
    except ValueError:
        raise ExecutionError("Model base_url contains an invalid port.") from None
    base = model.base_url.rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    return f"{base}/chat/completions"


def _parse_object(response: str, label: str) -> dict[str, Any]:
    text = response.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text, flags=re.DOTALL | re.IGNORECASE)
    if fenced:
        text = fenced.group(1)
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        raise ExecutionError(f"{label} must return a JSON object.") from None
    if not isinstance(value, dict):
        raise ExecutionError(f"{label} must return a JSON object.")
    return value


def _validate_local_execution_config(config: AgentHarnessConfig) -> None:
    if config.memory.short_term.backend != "in-memory-session":
        raise ExecutionError(
            f"Short-term memory backend '{config.memory.short_term.backend}' is unsupported; "
            "set memory.short_term.backend to in-memory-session."
        )
    if config.memory.short_term.compaction_strategy != "truncate-oldest-messages":
        raise ExecutionError(
            "Short-term memory compaction is unsupported; set "
            "memory.short_term.compaction_strategy to truncate-oldest-messages."
        )
    if config.memory.long_term.backend != "disabled":
        raise ExecutionError(
            f"Long-term memory backend '{config.memory.long_term.backend}' is not implemented "
            "by the local execute runner; set memory.long_term.backend to disabled."
        )
    if config.runtime.sandbox.provider != "disabled":
        raise ExecutionError(
            f"Sandbox provider '{config.runtime.sandbox.provider}' is not implemented by the "
            "local execute runner; set runtime.sandbox.provider to disabled. The runner only "
            "supports permission-checked file operations."
        )
    if config.telemetry.enabled and not config.telemetry.redact_pii_and_secrets:
        raise ExecutionError(
            "Unredacted telemetry is unsupported; set telemetry.redact_pii_and_secrets to true "
            "or disable telemetry."
        )

    _model_endpoint(config.supervisor.model)
    for agent_id in config.supervisor.routing.allowed_sub_agents:
        _model_endpoint(config.sub_agents[agent_id].model)


def run_local_agent(
    config: AgentHarnessConfig,
    task: str,
    client: LocalModelClient | None = None,
) -> str:
    _validate_local_execution_config(config)
    model_client = client or LocalModelClient()
    allowed_agents = config.supervisor.routing.allowed_sub_agents
    agent_retries = RetryPolicy()
    history = [{"role": "user", "content": task}]
    supervisor_system = (
        "You are the GEOS routing-only supervisor. Route each turn to exactly one allowed "
        "specialist by returning JSON with agent_id, task, and a non-empty plan. When the task "
        "is complete, return JSON with a final string. Never request shell, network, or other "
        "tools."
    )
    for _ in range(config.runtime.max_turns):
        supervisor_response = model_client.complete(
            config.supervisor.model,
            [{"role": "system", "content": supervisor_system}, *history],
            config.runtime.step_timeout_seconds,
            agent_retries,
        )
        route = _parse_object(supervisor_response, "Supervisor")
        if isinstance(route.get("final"), str):
            return route["final"]
        agent_id = route.get("agent_id")
        specialist_task = route.get("task")
        plan = route.get("plan")
        if not isinstance(agent_id, str) or agent_id not in allowed_agents:
            raise ExecutionError(
                f"Supervisor selected an unauthorized specialist '{agent_id}'. "
                "Check supervisor.routing.allowed_sub_agents."
            )
        if not isinstance(specialist_task, str) or not specialist_task.strip():
            raise ExecutionError("Supervisor route must include a non-empty task.")
        if config.supervisor.routing.require_plan_before_dispatch and not (
            isinstance(plan, str) and plan.strip()
            or isinstance(plan, list) and any(isinstance(step, str) and step.strip() for step in plan)
        ):
            raise ExecutionError(
                "Supervisor route is missing a plan; provide a non-empty plan before dispatch."
            )

        specialist = config.sub_agents[agent_id]
        specialist_response = model_client.complete(
            specialist.model,
            [
                {
                    "role": "system",
                    "content": (
                        f"You are the {agent_id} specialist. {specialist.role} "
                        "Answer the assigned task directly. You have no tools."
                    ),
                },
                {"role": "user", "content": specialist_task},
            ],
            config.runtime.step_timeout_seconds,
            specialist.retries,
        )
        history.extend(
            [
                {"role": "assistant", "content": supervisor_response},
                {"role": "assistant", "content": specialist_response},
            ]
        )
        history = history[-config.memory.short_term.max_messages :]
    raise ExecutionError(
        f"Supervisor reached runtime.max_turns ({config.runtime.max_turns}) without a final answer."
    )


def _workspace(config: AgentHarnessConfig, workspace_path: Path | None = None) -> Path:
    root = (workspace_path or Path(config.runtime.workspace_path)).expanduser().resolve()
    if not root.is_dir():
        raise ExecutionError(
            f"Workspace '{root}' does not exist or is not a directory; configure "
            "runtime.workspace_path to an existing workspace."
        )
    return root


def _resolve_workspace_file(root: Path, target_path: str) -> Path:
    normalized = _normalize_path(target_path)
    if (
        normalized is None
        or PurePosixPath(normalized).is_absolute()
        or normalized in {"", "."}
        or "\x00" in target_path
    ):
        raise ExecutionError("File target must be a safe relative path inside the workspace.")
    candidate = root
    for part in PurePosixPath(normalized).parts:
        candidate = candidate / part
        if candidate.is_symlink():
            raise ExecutionError("File targets cannot traverse symlinks.")
    candidate = candidate.resolve()
    if not candidate.is_relative_to(root):
        raise ExecutionError("File target resolves outside the configured workspace.")
    return candidate


def read_workspace_file(root: Path, target_path: str) -> str:
    path = _resolve_workspace_file(root, target_path)
    if not path.is_file():
        raise ExecutionError(f"Read target '{target_path}' is not an existing regular file.")
    try:
        return path.read_text(encoding="utf-8", errors="strict")
    except UnicodeDecodeError:
        raise ExecutionError(f"Read target '{target_path}' is not valid UTF-8 text.") from None
    except OSError:
        raise ExecutionError(f"Could not read '{target_path}' from the configured workspace.") from None


def _validate_file_permission(
    config: AgentHarnessConfig,
    agent_id: str,
    action: str,
    target_path: str,
    root: Path,
) -> None:
    if agent_id not in config.sub_agents:
        raise ExecutionError(f"File action is not permitted for unknown agent '{agent_id}'.")
    permission = "read" if action == "read" else "write"
    patterns = getattr(config.sub_agents[agent_id].permissions, permission)
    if not _path_is_allowed(target_path, patterns):
        raise ExecutionError(
            f"Agent '{agent_id}' lacks {permission} permission for '{target_path}'."
        )
    _resolve_workspace_file(root, target_path)


def write_workspace_file(root: Path, target_path: str, content: str) -> None:
    path = _resolve_workspace_file(root, target_path)
    try:
        content.encode("utf-8", errors="strict")
        path.parent.mkdir(parents=True, exist_ok=True)
        path = _resolve_workspace_file(root, target_path)
        if path.exists() and not path.is_file():
            raise ExecutionError(f"Write target '{target_path}' is not a regular file.")
        path.write_text(content, encoding="utf-8", errors="strict")
    except UnicodeEncodeError:
        raise ExecutionError("Write content is not valid UTF-8 text.") from None
    except OSError:
        raise ExecutionError(f"Could not write '{target_path}' in the configured workspace.") from None


def _load_approval_tokens(read_stdin: bool) -> list[str]:
    if not read_stdin:
        return []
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
    raise ExecutionError("Approval token input must be a token string or JSON array.")


def _load_eval_cases(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        raise ExecutionError(
            f"Eval suite '{path}' is missing; add JSONL evaluation cases before enabling writes."
        )
    cases: list[dict[str, Any]] = []
    try:
        for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                continue
            value = json.loads(line)
            if (
                not isinstance(value, dict)
                or not isinstance(value.get("prompt"), str)
                or not value["prompt"].strip()
                or not isinstance(value.get("expected_contains"), str)
                or not value["expected_contains"]
            ):
                raise ExecutionError(
                    f"Eval case on line {line_number} must include non-empty prompt and "
                    "expected_contains strings."
                )
            cases.append(value)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ExecutionError(f"Could not load eval suite '{path}': {exc}") from None
    if not cases:
        raise ExecutionError(f"Eval suite '{path}' has no evaluation cases.")
    return cases


def run_eval_suite(
    config: AgentHarnessConfig,
    client: LocalModelClient | None = None,
    workspace_path: Path | None = None,
) -> bool:
    if config.telemetry.evaluations.min_pass_rate <= 0:
        raise ExecutionError(
            "Eval suite min_pass_rate must be greater than zero before controlled-live writes."
        )
    root = _workspace(config, workspace_path)
    suite_path = Path(config.telemetry.evaluations.suite_path)
    if not suite_path.is_absolute():
        suite_path = root / suite_path
    suite_path = suite_path.resolve()
    if not suite_path.is_relative_to(root):
        raise ExecutionError("Eval suite must be located inside the configured workspace.")
    cases = _load_eval_cases(suite_path)
    model_client = client or LocalModelClient()
    passed = 0
    allowed_agents = config.supervisor.routing.allowed_sub_agents
    for index, case in enumerate(cases, 1):
        agent_id = case.get("agent_id", allowed_agents[0])
        if not isinstance(agent_id, str) or agent_id not in allowed_agents:
            raise ExecutionError(
                f"Eval case {index} names an unauthorized specialist; use an allowed sub-agent."
            )
        specialist = config.sub_agents[agent_id]
        result = model_client.complete(
            specialist.model,
            [
                {
                    "role": "system",
                    "content": f"You are {agent_id}. {specialist.role} Answer the user's prompt.",
                },
                {"role": "user", "content": case["prompt"]},
            ],
            config.runtime.step_timeout_seconds,
            specialist.retries,
        )
        if case["expected_contains"].casefold() in result.casefold():
            passed += 1
    pass_rate = passed / len(cases)
    if pass_rate < config.telemetry.evaluations.min_pass_rate:
        raise ExecutionError(
            f"Eval suite failed: {passed}/{len(cases)} passed ({pass_rate:.0%}); "
            f"minimum required is {config.telemetry.evaluations.min_pass_rate:.0%}. "
            "Writes remain disabled until the configured eval suite passes."
        )
    return True


def execute_request(
    config: AgentHarnessConfig,
    task: str,
    action: str = "task",
    target_path: str | None = None,
    agent_id: str | None = None,
    approval_tokens: list[str] | None = None,
    client: LocalModelClient | None = None,
    mode: str | None = None,
    workspace_path: Path | None = None,
) -> str:
    _validate_local_execution_config(config)
    runtime_mode = mode or config.runtime.mode
    if runtime_mode == "specialist-review":
        raise ExecutionError(
            "Runtime mode 'specialist-review' is not implemented by the local execute runner; "
            "use dry-run or controlled-live."
        )
    if runtime_mode not in {"dry-run", "controlled-live"}:
        raise ExecutionError(f"Unsupported runtime mode '{runtime_mode}'.")
    if action not in {"task", "read", "write"}:
        raise ExecutionError(f"Unsupported file action '{action}'.")
    if action == "task":
        return run_local_agent(config, task, client)
    if not target_path:
        raise ExecutionError(f"Action '{action}' requires --target-path.")

    root = _workspace(config, workspace_path)
    agent_id = agent_id or config.supervisor.routing.allowed_sub_agents[0]
    if action == "read":
        if runtime_mode != "dry-run":
            raise ExecutionError(
                "File reads are available only in dry-run mode; use --mode dry-run."
            )
        _validate_file_permission(config, agent_id, action, target_path, root)
        request = ActionRequest(
            agent_id=agent_id,
            action="read",
            target_path=target_path,
            approval_tokens=approval_tokens or [],
        )
        allowed, reasons = evaluate_gates(config, request, runtime_mode)
        if not allowed:
            raise ExecutionError("; ".join(reasons))
        file_content = read_workspace_file(root, target_path)
        return run_local_agent(
            config,
            f"{task}\n\nRead-only file content from {target_path}:\n{file_content}",
            client,
        )

    if runtime_mode != "controlled-live":
        raise ExecutionError(
            "File writes require controlled-live mode; use --mode controlled-live."
        )
    _validate_file_permission(config, agent_id, action, target_path, root)
    run_eval_suite(config, client, root)
    result = run_local_agent(config, task, client)
    request = ActionRequest(
        agent_id=agent_id,
        action="write",
        target_path=target_path,
        qa_policy_passed=True,
        approval_tokens=approval_tokens or [],
    )
    allowed, reasons = evaluate_gates(config, request, runtime_mode)
    if not allowed:
        raise ExecutionError("; ".join(reasons))
    write_workspace_file(root, target_path, result)
    return result


def execute_command(config: AgentHarnessConfig, args: Any) -> int:
    started = time.monotonic()
    tokens = _load_approval_tokens(args.approval_token_stdin)
    result = execute_request(
        config,
        task=args.task,
        action=args.action,
        target_path=args.target_path,
        agent_id=args.agent_id,
        approval_tokens=tokens,
        mode=args.mode,
        workspace_path=args.workspace,
    )
    write_telemetry_record(
        config,
        {
            "event": "execute.completed",
            "action": args.action,
            "mode": args.mode or config.runtime.mode,
            "agent_id": args.agent_id,
            "success": True,
            "duration_ms": int((time.monotonic() - started) * 1000),
        },
    )
    print(result)
    return 0
