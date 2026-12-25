# ReturnGuard Fixing & Completion Plan (Stages 1–5)

This checklist captures the fixes and remaining feature work from `implementation_plan.md`, ordered so existing bugs and security/governance gaps are resolved before adding new capabilities.

---

## Stage 1: Fix Existing Bugs & Close the Core Loop (Days 1–2)

Fix these first—they affect correctness, security, and the end-to-end demo flow.

- [x] **1. Make Governance & Fallbacks Fail-Closed** (`backend/app/graph.py`)
  - `policy_engine_node` currently defaults to `"YES"` on Groq errors.
  - `critic_agent_node` currently defaults to `"ACCEPT"` on Groq errors.
  - `opa_enforcement_node` currently catches connection errors and lets `"approved"` pass through.
  - Change all three fallbacks to **escalate** (`"escalated"`) on error or when OPA is unreachable so governance fails closed.

- [x] **2. Fix Hash-Chained Audit Log & True LangGraph Resume** (`backend/app/routers/returns.py`, `backend/app/audit.py`)
  - `resume_return` currently mutates the existing `Decision` row in place (breaking the append-only SHA-256 hash chain in `audit.py`) and never resumes the paused LangGraph checkpoint.
  - Update `resume_return` to insert a new append-only `Decision` row, resume the paused `thread_id` checkpoint via `AsyncPostgresSaver`, and trigger `send_decision_email` for the final human decision.

- [x] **3. Enforce Backend Role Checks & Token Refresh** (`backend/app/routers/returns.py`, `backend/app/auth.py`, `frontend/src/pages/ReviewerPage.tsx`, `frontend/src/components/ReturnCard.tsx`)
  - Restrict `scope="all"` in `list_returns` and `POST /api/returns/{return_id}/resume` to users with `"reviewer"` or `"admin"` roles (currently any `"customer"` can view all returns and call `/resume`).
  - Cache Keycloak JWKS keys in `backend/app/auth.py` instead of fetching them over HTTP on every API request.
  - Call `await kc.updateToken(30)` before `listReturns` in `ReviewerPage.tsx` and before `resumeReturn` in `ReturnCard.tsx` (matching `NewReturnPage.tsx`) so long-lived sessions do not fail with `401 Unauthorized (Signature has expired)`.

- [x] **4. Restore Live WebSocket Updates & Decision Explanations in UI** (`frontend/src/pages/ReviewerPage.tsx`, `frontend/src/lib/ws.ts`, `frontend/src/components/ReturnCard.tsx`, `backend/app/ws.py`, `backend/app/main.py`, `backend/app/routers/returns.py`)
  - Wire `subscribeWS` from `frontend/src/lib/ws.ts` into `ReviewerPage.tsx` to update cards live on WebSocket events (and reload on unknown return IDs) instead of relying solely on polling.
  - Close the Redis client cleanly in `broadcast_update` (`backend/app/ws.py`) and safely prune disconnected WebSocket clients in `ws.py` and `main.py`.
  - Include the `Decision` (`explanation`, `human_override`) in the returns list/detail payload so `ReturnCard.tsx` shows **why** the AI flagged or escalated a return before a reviewer clicks Confirm/Override.

---

## Stage 2: Finish Phase 5 — Complete the Agent & RAG Pipeline (Days 3–5)

- [ ] **1. Replace Hash Embeddings with Real Semantic Embeddings** (`backend/app/scripts/seed_policy.py`, `backend/app/graph.py`)
  - `simple_embed` hashes exact strings, so queries like `"Return policy for Electronics"` do not semantically match stored policy chunks.
  - Switch both `seed_policy.py` and `policy_engine_node` to a real embedding model (e.g., Gemini `text-embedding-004` via `langchain-google-genai`, already listed in `backend/requirements.txt`) and auto-seed Qdrant on startup or via a Compose init job.

- [ ] **2. Add Missing Pipeline Nodes** (matching `implementation_plan.md`)
  - **Data-Quality Gate**: Validate reason length and required order fields before running LLMs so malformed inputs are flagged early without wasting tokens.
  - **Image Inspection Node**: Fetch uploaded photos from MinIO (`photo_url`) and inspect them with Gemini multimodal (`langchain-google-genai`) instead of only passing `Has Photo: Yes/No`.
  - **Behavior Node**: Compute user return rate (`returns / total_orders`) and recent return velocity, not just `past_return_count`.
  - **Wire `customer_email_draft`**: Pass `explanation_agent_node`'s `customer_email_draft` (`backend/app/graph.py`) into `send_decision_email` in `backend/app/worker.py`.

---

## Stage 3: Phase 6 & Phase 8 — Governance Audit & Local ML Risk Model (Days 6–8)

*(Keeping `ContextForge`, `Bifrost`, `Vault`, and `CLIP` on the cut list from `implementation_plan.md`.)*

- [ ] **1. Audit Chain Verification Endpoint** (`backend/app/audit.py`, `backend/app/routers/`)
  - Add an admin/reviewer endpoint (e.g., `GET /api/audit/verify`) using `audit.py` to walk the `decisions` table and verify no rows were tampered with.

- [ ] **2. Expand OPA Policies** (`infra/opa/policy.rego`)
  - Add dollar-threshold rules (e.g., `amount > 1000` must escalate) and tool/action policies so hard rules live in OPA rather than only in LLM prompts.

- [ ] **3. Train & Integrate Scikit-Learn Fraud Model (Phase 8)** (`backend/app/graph.py`)
  - Generate a synthetic orders/returns dataset (~5–10% fraud rate).
  - Train a Logistic Regression / Random Forest classifier, save the model artifact, and combine its probability with LLM and behavior signals inside `fraud_detector_node`.

---

## Stage 4: Phase 7 — Observability (Days 9–10)

- [ ] **1. Langfuse Tracing** (`backend/app/worker.py`, `backend/app/models.py`)
  - Add Langfuse SDK callbacks to `graph.ainvoke(...)` in `worker.py`.
  - Populate the existing `Decision.agent_trace_id` column in `models.py`.

- [ ] **2. Prometheus + Grafana** (`backend/app/main.py`, `backend/app/worker.py`, `docker-compose.yml`)
  - Expose `/metrics` in FastAPI (`prometheus-fastapi-instrumentator`) and add worker latency and decision-outcome counters.
  - Add Prometheus and Grafana services and dashboards to `docker-compose.yml`.

---

## Stage 5: Phase 9 — Automated Tests, Evaluation & Portfolio Polish (Days 11–12)

- [ ] **1. Automated Test Suite & Scenario Runner** (`tests/`)
  - Add `pytest` unit/integration tests covering auth/RBAC, OPA fail-closed behavior, hash-chain verification, and `resume_return`.
  - Create a 20–30 scenario evaluation script (clear auto-approves, clearance/expired-window denials, high-value escalations, prompt-injection attempts in `reason`) and record accuracy, latency, and escalation metrics.

- [ ] **2. Documentation & Demo** (`README.md`)
  - Add one-command Docker setup instructions (including `seed.py` and `seed_policy.py`), an architecture diagram, and evaluation metrics.
  - Record the 3-minute walkthrough demo video.
