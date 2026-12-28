# 🛡️ ReturnGuard

A governed, 100% local multi-agent AI system for e-commerce return and refund review. ReturnGuard automatically approves low-risk, policy-compliant returns, escalates high-value or suspicious requests to a human reviewer, pauses AI-proposed denials at a **Governance Gate**, and records every decision in a **SHA-256 hash-chained audit log**.

---

## Architecture

ReturnGuard uses a **Two-Phase Async Pipeline** (see [ARCHITECTURE.md](ARCHITECTURE.md)) so FastAPI returns quickly while LangGraph + LLM + Vision agents run safely in `arq` background workers:

```mermaid
flowchart LR
    UI["React + Vite SPA<br/>(Keycloak PKCE + WS)"] -->|Bearer JWT| API["FastAPI Backend<br/>(:8000 /api + /ws + /metrics)"]
    API -->|Upload Photo| MinIO["MinIO S3 (:9000)"]
    API -->|Enqueue Job| Redis["Redis (:6379)"]
    Redis --> Worker["arq AI Worker (:8001/metrics)"]

    subgraph LangGraph["LangGraph Pipeline (Postgres Checkpointer)"]
        DQ["Data-Quality Gate"] --> IMG["Image Inspector<br/>(Gemini Vision)"]
        IMG --> BEH["Behavior Analyzer"]
        BEH --> FRD["Fraud Detector<br/>(Groq)"]
        FRD --> RAG["Policy Engine<br/>(Qdrant + Gemini Embeddings)"]
        RAG --> DEC["Decision Maker"]
        DEC --> CRT["Critic Agent"]
        CRT --> OPA["OPA Fail-Closed<br/>(:8181)"]
        OPA --> EXP["Explanation Agent"]
        EXP -->|deny| GATE["Governance Gate<br/>(HITL Pause)"]
    end

    Worker --> LangGraph
    Worker -->|Append-Only SHA-256 Chain| PG["PostgreSQL (:5432)"]
    Worker -->|Email| Mail["MailHog (:8025)"]
    Worker -->|Live Status| Redis
    API -->|Verify Chain| PG
    Prom["Prometheus (:9090)"] --> API
    Prom --> Worker
    Graf["Grafana (:3000)"] --> Prom
```

### Key Governance & Security Controls
- **OIDC + PKCE Authentication**: `keycloak-js` (`onLoad: "login-required"`, `S256`) with backend `RS256` JWT verification (cached JWKS) and role-based access (`customer`, `reviewer`, `admin`).
- **Fail-Closed Policy Enforcement**: Policy LLM errors, Critic LLM errors, and unreachable/non-200 OPA responses all fail closed to `"escalated"` for human inspection.
- **Hard Deterministic OPA Rules** ([infra/opa/policy.rego](infra/opa/policy.rego)): Enforces 30-day return window, 14-day laptop/computer window, clearance final-sale items, `amount > $1000`, `fraud_score > 80`, and repeat-return abuse (`past_return_count >= 2` and `return_rate >= 0.5`).
- **Human-in-the-Loop Governance Gate**: AI-proposed denials pause via `AsyncPostgresSaver` (`interrupt_before=["governance_gate"]`) until a reviewer confirms denial or overrides to approve via `POST /api/returns/{id}/resume`.
- **Tamper-Evident Audit Log** ([backend/app/audit.py](backend/app/audit.py)): Every AI and human decision appends a new `Decision` row chained with `SHA-256(previous_decision)`, verifiable via `GET /api/audit/verify`.

---

## Quick Start (Docker Compose)

### 1. Configure `.env`
Ensure `.env` in the repository root has your Postgres, Redis, MinIO, Qdrant, and LLM keys:
```env
POSTGRES_USER=returnguard
POSTGRES_PASSWORD=returnguard_secret
POSTGRES_DB=returnguard
REDIS_URL=redis://redis:6379/0
MINIO_ROOT_USER=minioadmin
MINIO_ROOT_PASSWORD=minioadmin_secret
MINIO_BUCKET=return-photos
GEMINI_API_KEY=your_gemini_api_key
GROQ_API_KEY=your_groq_api_key
QDRANT_URL=http://qdrant:6333

# Optional Langfuse tracing
LANGFUSE_PUBLIC_KEY=
LANGFUSE_SECRET_KEY=
LANGFUSE_HOST=https://cloud.langfuse.com
```

### 2. Start all services
```powershell
docker compose up -d --build
```

### 3. Seed demo orders and Qdrant policies
```powershell
docker exec returnguard-backend-1 python -m app.seed
docker exec returnguard-backend-1 python -m app.scripts.seed_policy
```
*(Backend startup also auto-seeds Qdrant if the `return_policy` collection is missing or empty.)*

---

## Services, Ports & Demo Credentials

| Service | URL | Credentials / Notes |
| :--- | :--- | :--- |
| **ReturnGuard App** | http://localhost:5173 | Reviewer: `reviewer1` / `password` • Customer: `customer1` / `password` |
| **FastAPI Docs & Metrics** | http://localhost:8000/docs | Health: `/health` • Prometheus: `/metrics` |
| **Keycloak Admin** | http://localhost:8080 | `admin` / `admin` (realm: `returnguard`) |
| **MailHog (Emails)** | http://localhost:8025 | Captures automated approval/escalation/denial emails |
| **MinIO Console** | http://localhost:9001 | `minioadmin` / `minioadmin_secret` (bucket: `return-photos`) |
| **Qdrant** | http://localhost:6333/dashboard | Collection: `return_policy` |
| **OPA** | http://localhost:8181 | Policy endpoint: `/v1/data/returnguard/policy` |
| **Prometheus** | http://localhost:9090 | Scrapes `backend:8000` and `worker:8001` |
| **Grafana** | http://localhost:3000 | `admin` / `admin` (Prometheus pre-provisioned) |

---

## API Endpoints

| Method & Path | Auth / Role | Description |
| :--- | :--- | :--- |
| `GET /health` | Public | API health check |
| `GET /metrics` | Public | Prometheus HTTP metrics |
| `WS /ws` | Public | Live Redis pub/sub return status updates |
| `GET /api/orders/?scope=own\|all` | Authenticated | List orders |
| `POST /api/returns/` | Authenticated | Submit return + optional photo (enqueues `arq` job) |
| `GET /api/returns/?scope=own\|all` | `scope=all` requires `reviewer`/`admin` | List returns with latest `decision` explanation |
| `GET /api/returns/{return_id}` | Owner or `reviewer`/`admin` | Return details + latest decision |
| `POST /api/returns/{return_id}/resume` | `reviewer` / `admin` | Confirm denial or override to approve; resumes LangGraph & appends chained `Decision` |
| `GET /api/audit/verify` | `reviewer` / `admin` | Walk `decisions` table and verify SHA-256 hash chain |

---

## Testing & Scenario Evaluation

```powershell
# Run unit tests (RBAC, audit chain, fail-closed governance)
docker exec returnguard-backend-1 pytest -v

# Run 20-scenario benchmark (offline mocked or live against Groq/Qdrant/OPA)
docker exec returnguard-backend-1 python -m app.scripts.evaluate_scenarios --mode offline
docker exec returnguard-backend-1 python -m app.scripts.evaluate_scenarios --mode live
```

### Benchmark Results *(update after running `evaluate_scenarios.py`)*
| Mode | Scenarios Passed | Escalation Rate | Avg Latency |
| :--- | :--- | :--- | :--- |
| Offline (mocked LLM/OPA) | _TBD_ | _TBD_ | _TBD_ |
| Live (Groq + Qdrant + OPA) | _TBD_ | _TBD_ | _TBD_ |

---

## 3-Minute Demo Walkthrough

1. Open **http://localhost:5173** and log in as `reviewer1` / `password`.
2. **Auto-Approval**: Submit a recent order with a clear reason (10+ chars) and optional product photo → watch the card update live via WebSocket from `processing` to `approved` with the AI Decision Note, and view the HTML email in MailHog (`http://localhost:8025`).
3. **Escalation & HITL Governance Gate**: Submit a return for a high-value item, clearance item, or out-of-window order → observe it pause as `escalated`, inspect the AI Decision Note on `/reviewer`, and click **Confirm Denial** or **Override → Approve**.
4. **Audit Verification**: Call `GET /api/audit/verify` with `reviewer1`'s token to verify the unbroken SHA-256 chain.
5. **Observability**: Open Grafana (`http://localhost:3000`) and Prometheus (`http://localhost:9090`) to inspect request latency, `returnguard_returns_processed_total`, and `returnguard_pipeline_duration_seconds` (plus Langfuse if configured).
