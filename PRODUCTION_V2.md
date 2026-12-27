# GEOS Production v2 - Complete Specification

## Overview

GEOS Production v2 is a complete enterprise-ready implementation of the Global Enterprise Operating System with production-grade infrastructure, testing, and deployment capabilities.

## What's Included

### 1. **Correct Requirements Management** ✅
- `requirements.txt` contains ONLY Python packages (no bash commands)
- Proper version pinning for reproducibility
- No circular dependencies or infinite loops
- Easy pip installation: `pip install -r requirements.txt`

### 2. **FastAPI Service Layer** ✅
- RESTful API with OpenAPI documentation
- Structured routing (agents, plugins, health checks)
- CORS middleware configuration
- Request/response logging
- Multiple environments (dev, staging, production)

### 3. **Configuration Management** ✅
- `.env` file support with `pydantic-settings`
- Environment-specific configuration
- Type-safe settings validation
- Secure API key management

### 4. **Testing Framework** ✅
- pytest test suite with fixtures
- Unit tests for all endpoints
- Test coverage reporting
- Async test support

### 5. **Docker & Containerization** ✅
- Multi-stage Dockerfile for optimal image size
- Docker Compose for local development
- Health checks configured
- Production-ready base image (python:3.10-slim)

### 6. **CI/CD Pipeline** ✅
- GitHub Actions workflow
- Automated testing on push/PR
- Code coverage reporting
- Docker image building
- Multi-Python version testing (3.10, 3.11)

### 7. **Plugin Architecture** ✅
- Typed plugin contracts using Pydantic
- Plugin registry and discovery
- Capability provisioning layer
- Plugin lifecycle management

### 8. **Observability & Governance** ✅
- JSON logging format
- Request logging middleware
- Structured audit trails
- Performance metrics

## Quick Start

### Option 1: Local Development

```bash
# Clone the repo
git clone https://github.com/aaronjobs/global-enterprise-operating-system.git
cd global-enterprise-operating-system

# Copy environment template
cp .env.example .env

# Method A: Using Makefile (recommended)
make install
make dev

# Method B: Using start.sh
chmod +x start.sh
./start.sh development

# Method C: Manual setup
python3 -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -r requirements.txt
uvicorn geos.main:app --reload
```

### Option 2: Docker

```bash
# Build image
make docker-build

# Run container
make docker-run

# Or use Docker Compose
docker-compose up
```

### Option 3: Production Deployment

```bash
# Build Docker image
docker build -t geos:latest .

# Run with production settings
docker run -p 8000:8000 \
  -e FASTAPI_ENV=production \
  -e FASTAPI_DEBUG=false \
  --env-file .env \
  geos:latest
```

## Project Structure

```
geos/
├── __init__.py              # Package initialization
├── config.py                # Configuration management
├── main.py                  # FastAPI application
├── routers/
│   ├── __init__.py
│   ├── health.py            # Health check endpoints
│   ├── agents.py            # Agent management API
│   └── plugins.py           # Plugin management API
└── observability/
    ├── __init__.py
    └── logging.py           # Logging & observability

tests/
├── __init__.py
├── conftest.py              # pytest fixtures
├── test_health.py           # Health check tests
└── test_agents.py           # Agent API tests

requirements.txt             # Production dependencies
pyproject.toml               # Python project metadata
.env.example                 # Environment template
Makefile                     # Development commands
start.sh                     # Startup script
Dockerfile                   # Production container
docker-compose.yml          # Local development
.github/workflows/ci-cd.yml # GitHub Actions
```

## API Endpoints

### Health & Status
- `GET /` - Root endpoint
- `GET /api/health` - Health check with timestamp
- `GET /api/ready` - Readiness probe

### Agents
- `GET /api/agents` - List all agents
- `GET /api/agents/{agent_id}` - Get specific agent
- `POST /api/agents` - Create new agent

### Plugins
- `GET /api/plugins` - List installed plugins
- `GET /api/plugins/{plugin_id}` - Get plugin details
- `POST /api/plugins` - Register plugin

## Testing

```bash
# Run all tests
make test

# Run with coverage
make test-cov

# Run specific test file
pytest tests/test_health.py -v

# Run with markers
pytest -m "not slow" -v
```

## Configuration

Edit `.env` file for environment-specific settings:

```env
FASTAPI_ENV=development
FASTAPI_DEBUG=true
FASTAPI_PORT=8000
LOG_FORMAT=json
FASTAPI_LOG_LEVEL=info
```

## Deployment

### Kubernetes

```bash
# Build image
docker build -t geos:latest .

# Push to registry
docker tag geos:latest your-registry/geos:latest
docker push your-registry/geos:latest

# Deploy to cluster
kubectl apply -f k8s/deployment.yaml
```

### Railway / Cloud Platform

1. Connect GitHub repo
2. Set environment variables in platform dashboard
3. Platform auto-builds Docker image
4. Deploy and access via public URL

## Plugin Contract Example

```python
from geos.plugins import PluginBase, Capability

class MyPlugin(PluginBase):
    name = "my-plugin"
    version = "1.0.0"
    
    @capability("task_processing")
    async def process_task(self, task_id: str):
        return {"status": "complete", "task_id": task_id}
```

## Troubleshooting

### Import Errors
```bash
# Ensure virtual environment is activated
source .venv/bin/activate
pip install -r requirements.txt
```

### Port Already in Use
```bash
# Change port in .env or command line
uvicorn geos.main:app --port 8001
```

### Docker Build Fails
```bash
# Clean and rebuild
docker system prune -a
make docker-build
```

## Next Steps

1. ✅ Customize agents for your business domain
2. ✅ Implement plugin contracts
3. ✅ Deploy to production infrastructure
4. ✅ Monitor with observability stack
5. ✅ Scale agent fleet

## Further Reading

- [Agentic Warfare 1.9 (interactive PDF)](https://static.scale.com/uploads/6691558a94899f2f65a87a75/Agentic%20Warfare%201_9-interactive.pdf)

## Methodologies & Architecture Mapping

The following is an original GEOS engineering synthesis of the runtime controls,
not a summary of the linked PDF.

| Methodology | GEOS implementation | Operational effect |
|---|---|---|
| Supervised delegation | The supervisor must plan before dispatch and may route only to configured sub-agents; execution is bounded by `runtime.max_turns`. | Keeps orchestration separate from specialist work and limits uncontrolled delegation. |
| Fail-closed authority | File actions check agent path permissions and workspace confinement. Reads are dry-run only; writes require controlled-live mode, a passing eval suite, and a matching single-use signed approval. | Denies mutations by default and binds an authorized write to its approved target. |
| Evaluation before mutation | The configured JSONL suite checks model responses against expected content and enforces `min_pass_rate` before a write is attempted. A zero threshold is rejected. | Makes a passing quality gate a prerequisite for controlled writes. |
| Redacted operational telemetry | Execution emits bounded event metadata and uses the harness redaction path for secrets and PII; task and model-response text are excluded. | Supports operational visibility while limiting sensitive content in telemetry. |

## Local Execute Runner

The `geos-harness` CLI (also available through `geos_harness_runner.py`) supports a
file-only local execution mode. Configure the supervisor and sub-agent with local
OpenAI-compatible endpoints in `geos-harness.yaml`, then validate and run:

```bash
python geos_harness_runner.py --config geos-harness.yaml validate
python geos_harness_runner.py execute --config geos-harness.yaml \
  --workspace . --task "Summarize the project README"
python geos_harness_runner.py execute --config geos-harness.yaml \
  --workspace . --action read --target-path README.md \
  --task "Summarize this file"
```

Reads are restricted by the selected sub-agent's `permissions.read` patterns and
are available only in `dry-run` mode. The runner confines resolved paths to the
workspace, rejects traversal and all symlink traversal, and reads/writes strict
UTF-8 text only. It exposes no shell or arbitrary tools; model requests are restricted
to the configured localhost or loopback endpoint.

Writes are disabled unless all controls pass: use `controlled-live`, allow the
target in `permissions.write`, configure a passing JSONL eval suite, and supply a
valid single-use approval token matching the write action and target path. Feed
the signed token (or JSON array of tokens) on stdin with
`--approval-token-stdin`; set `GEOS_APPROVAL_HMAC_KEY` and optionally
`GEOS_APPROVAL_DB`. Eval lines contain `prompt` and `expected_contains` strings;
the configured minimum pass rate is enforced before any write.

Short-term context is held in memory for the current run only, with older
messages truncated to the configured limit. Prompt and response text is not
written to telemetry; enabled telemetry must retain redaction. Long-term memory
and sandbox providers are not implemented by this runner: set
`memory.long_term.backend: disabled` and `runtime.sandbox.provider: disabled`.
Other values fail with actionable configuration errors. Model endpoints must
use `localhost` or a loopback IP address.

## Decision & Outcome Records

GEOS separates a governed execution record from raw model payloads and
telemetry. A Decision & Outcome Record (DOR) captures the human judgment,
observed result, and future permission signal associated with a workflow
run. Store DORs separately from execution logs, and reference evidence only
through external or internal IDs.

| Field | Purpose |
|---|---|
| `schema_version`, `record_id`, `record_version`, `created_at` | Identify and version the record. |
| `execution_ref` | Link the record to a workflow, outcome brief, eval run, approval, and execution mode. |
| `decision` | Record the approval, rejection, exception, or override, its rationale, and context tags. |
| `outcome` | Record a pending, verified, reverted, or inconclusive real-world result and evidence reference. |
| `learning` | Define the next adjustment, whether eval updates are required, and whether permissions should hold, tighten, or widen. |

A DOR must not contain raw prompts, model responses, secrets, PII, or telemetry
payloads. The `curator` is the human owner who reviewed the decision. Store
git-tracked records under `geos/records/decisions/`; keep ephemeral redacted
operational logs under the gitignored `.geos_telemetry/` directory.

```yaml
schema_version: "1.0"
record_id: "dor-2026-12-27-001"
record_version: 1
created_at: "2026-12-27T18:15:00Z"
curator: "aaron"

execution_ref:
  workflow: "finserv-marketing-draft"
  outcome_brief_id: "ob-cd-campaign-v1"
  eval_run_id: "eval-2026-12-27-004"
  approval_id: "apr-9f3c21a"
  mode: "controlled-live"

decision:
  type: "approval"
  summary: "Approved CD rate email draft after compliance check on APY wording."
  rationale: >
    The eval gate passed structure and tone checks, but human review required
    moving the early-withdrawal disclosure above the CTA.
  context_tags:
    - "compliance-disclosure"
    - "finserv-marketing"

outcome:
  status: "verified"
  observed_result: >
    Draft cleared legal review with zero redlines and raised no flags in a
    controlled test batch.
  evidence_ref: "review-ticket-442"

learning:
  next_adjustment: "Add an explicit APY disclosure-placement check to the workflow eval JSONL."
  eval_update_required: true
  permission_signal: "hold"
```

Post-execution updates may change `outcome.status`, `outcome.observed_result`,
`outcome.evidence_ref`, and `learning`; they must preserve the original
`record_id`, `record_version`, and execution references unless a new record
version is intentionally created. The `permission_signal` is advisory evidence
for future human review. It does not automatically widen or tighten runtime
permissions.

## Support

For issues, questions, or contributions:
- 📧 Email: aaron@geos.ai
- 🐛 GitHub Issues: https://github.com/aaronjobs/global-enterprise-operating-system/issues
- 📖 Documentation: See Centers/ folder for agent specifications

---

**GEOS v2.0.0** - Enterprise AI Agent Operating System  
Built with ❤️ for scale, compliance, and impact.
