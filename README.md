# ProofPay AI

**Autonomous task verification and payout disbursement for field workers.**
Complete a task. Verify the work. Get paid — exactly once.

AGENTFORGE 2026 · Theme 01: AI-Powered Talent & Workforce Platforms · Individual entry · LangGraph

> Sandbox only. All money is simulated, all people, phone numbers, shops and documents are fictional.

**Demo video:** _add link_

---

## The problem

Businesses that pay field agents, gig workers and contractors spend hours checking every submission by hand:
is the work complete, is the evidence real, has this photo been used before, is the amount right, has this person
already been paid today? Errors in either direction are expensive: paying for fake work, or paying twice.

## What ProofPay does

A company hires field agents to survey retail shops in Nairobi at a fixed **KES 500** per accepted assignment.
An agent submits a shop photo, GPS coordinates, the owner's contact and a six-question questionnaire. ProofPay:

1. **Retrieves the contract's acceptance criteria** (RAG over the agreement, with citations) and checks each one.
2. **Screens the evidence for risk**: duplicate photos, GPS far from the shop, unusual frequency, a recently
   changed payout number, and text that tries to manipulate the system (prompt injection).
3. **Decides the route with deterministic rules**: pay automatically, ask a reviewer, hold for a senior
   investigation, or ask the agent for corrections.
4. **Pauses durably for human approval** when needed — the pause survives restarts — and binds each approval to
   the exact submission, amount, beneficiary and policy version that the reviewer saw.
5. **Pays exactly once** through a payment provider (a mock, as an MCP server), reconciling any uncertain
   outcome before a retry, and records every step in an append-only audit trail.
6. **Handles disputes**: a rejected agent can contest; a second reviewer decides with an agent-prepared brief.

## The design rule

> **AI evaluates and recommends. Deterministic code authorizes. A payment service executes.**

| AI agents (recommend only) | Deterministic code (decides and acts) |
|---|---|
| Extract acceptance criteria from the contract, with citations | Compute the amount, check every limit and budget (`policy.py`) |
| Judge whether answers are plausible or manipulative | Check reviewer identity, role and approval binding |
| Prepare dispute briefs; word messages to agents | Execute payouts, enforce idempotency, reconcile (`payments/service.py`) |

No model output can approve a payout, change an amount or skip a check. Every agent **fails safe**: if a model,
Jev or Qdrant is unavailable, the case goes to a person — never straight to payment.

---

## Architecture

```mermaid
flowchart LR
    UI["Web pages · Starlette<br/>agent · reviewer · finance"] --> WF
    CLI["CLI · run.py<br/>submit · approve · dispute · resolve · status"] --> WF

    subgraph WF["LangGraph workflows · PostgresSaver checkpoints"]
        SUBMIT["Submission workflow"]
        DISPUTE["Dispute workflow"]
    end

    subgraph AI["AI agents — recommend only"]
        REQ["Requirements agent<br/>RAG + structured output"]
        SCR["Screening<br/>Jev typed decisions"]
        DIS["Dispute agent<br/>sourced brief"]
        COM["Communication agent<br/>rewording, numbers checked"]
    end

    subgraph DET["Deterministic code — decides and executes"]
        CHK["checks.py<br/>evidence + risk signals"]
        POL["policy.py<br/>routes, limits, approval levels"]
        PAY["payments/service.py<br/>state machine · budget · reconcile"]
    end

    SUBMIT --> REQ & SCR & COM
    SUBMIT --> CHK & POL & PAY
    DISPUTE --> DIS
    DISPUTE --> PAY
    REQ --> QD[("Qdrant<br/>hybrid dense + BM25")]
    REQ & SCR & DIS & COM --> OR["OpenRouter<br/>LLM · embeddings · rerank · Jev"]
    PAY -- "MCP · stdio" --> PRV["Mock payment provider<br/>FastMCP server"]
    CHK & POL & PAY --> PG[("Postgres<br/>ledger · budgets · audit · checkpoints")]
    PRV --> PG
    WF -. "traces · scores · datasets" .-> LF["Langfuse"]
```

### Submission workflow

```mermaid
flowchart TD
    S0([Worker submits evidence]) --> LS[load_submission]
    LS --> SC["screen_submission<br/>Jev: manipulation? plausible?"]
    LS --> LR["load_requirements<br/>RAG: criteria + citations"]
    LS --> CR["check_risk<br/>duplicate · GPS · frequency · beneficiary"]
    SC & LR & CR --> VE["verify_evidence<br/>per-criterion results, confidence"]
    VE --> PD{"policy_decision<br/>plain Python"}
    PD -- CORRECT --> RC[request_correction]
    PD -- "PAY / REVIEW / HOLD" --> CP["create_payout<br/>idempotency key"]
    CP -- "AUTO approved" --> EX["execute_payout<br/>send once · reconcile if unknown"]
    CP -- "needs approval" --> HR(["human_review<br/>interrupt · durable"])
    HR --> RD["record_decision<br/>role + binding checked"]
    RD -- refused --> HR
    RD -- approved --> EX
    RD -- "rejected / changes" --> NW
    RC --> NW[notify_worker]
    EX --> NW
    NW --> S1([Done])
    LS & VE & PD & CP & RD & EX -. failure .-> HO[handoff to a person]
```

### Dispute workflow

```mermaid
flowchart TD
    OPEN(["Worker contests a rejection<br/>within 7 days, one open at a time"]) --> LC[load_case]
    LC --> PB["prepare_brief<br/>dispute agent · sources checked · Jev screens statement"]
    PB --> DR(["dispute_review<br/>interrupt · durable"])
    DR --> RDD["record_dispute_decision<br/>not the original reviewer · same level or higher"]
    RDD -- refused --> DR
    RDD -- overturn --> EX["execute_payout<br/>DISPUTE payout via payment service"]
    RDD -- uphold --> NW[notify_worker]
    EX --> NW
    RDD -. failure .-> HO[handoff]
```

### The agents

| Agent | What it does | Guardrails |
|---|---|---|
| **Supervisor** | The LangGraph graph: parallel fan-out, join, routers, interrupts | Routers are pure functions of state; one node (`policy_decision`) picks the route |
| **Task Requirements** (`agents/requirements.py`) | Hybrid search + rerank over the contract, then structured extraction of criteria | Citations checked against retrieved ids; abstains on weak evidence; code adds any criterion the model missed, *without* a citation, so a person looks |
| **Verification** (`checks.py`, `agents/screening.py`) | Per-criterion checks; Jev judges answer plausibility | Confidence is derived from cited, passed criteria — not the model's own score |
| **Fraud Detection** (`checks.py`, `agents/screening.py`) | sha256 duplicate evidence, GPS distance, frequency, beneficiary change; Jev manipulation check | Signals only escalate; never approve |
| **Payment** (`payments/service.py`) | Creates, approves, executes and reconciles payouts | No LLM. No unrestricted authority: every transition is a guarded SQL update |
| **Communication** (`agents/communication.py`) | Rewords code-written messages to agents | Never sees worker text; any reply that changes a number falls back to the draft |
| **Dispute Resolution** (`agents/dispute.py`) | Prepares a neutral, sourced brief for the dispute reviewer | Worker statement fenced as untrusted and screened; unsourced findings flagged; fallback brief if the model fails |
| **Audit** (`audit_events`) | One row per step and per money move, with actor and detail | Append-only: a trigger rejects UPDATE and DELETE |

---

## Mandatory requirements

| Requirement | Implementation |
|---|---|
| **LangGraph** | `graph/build.py`, `graph/dispute.py`: conditional routing, parallel fan-out and join, reducers, specialized nodes |
| **Multi-agent orchestration** | Requirements, screening, verification, fraud, payment, communication and dispute agents with structured handoffs through typed state |
| **Durable workflows** | `AsyncPostgresSaver` checkpoints; `interrupt()` / `Command(resume=…)`; every CLI command is a new process, so pause-then-resume *is* a restart |
| **RAG** | `rag/index.py`, `rag/retrieve.py`: chunking with section metadata, dense + BM25 hybrid in Qdrant, versioned collection behind an alias, org/status/trust filters, OpenRouter rerank, calibrated abstention, citation validation |
| **External integrations** | Mock payment provider as an MCP server (FastMCP, `MultiServerMCPClient`); evidence storage on disk with sha256; notifications table |
| **Production engineering** | Postgres storage, retries and timeouts, failure fallbacks, append-only audit, Langfuse tracing with token/cost, online scores, golden datasets and experiments |

## Financial safeguards

- **Idempotency key** = sha256(submission | amount | beneficiary | policy version), `UNIQUE` in the database;
  the provider deduplicates by the same key.
- **At most one live payout per task** (partial unique index), across resubmissions and disputes.
- **Atomic budget reservation**: one conditional `UPDATE … WHERE total - reserved - spent >= amount`;
  a `CHECK` constraint makes overspending impossible.
- **Exactly-once execution**: `APPROVED → SENT` is a guarded update, so only one process can send.
  A timeout makes the payout `UNKNOWN`; the next attempt **reconciles with the provider before any resend**.
- **Approval binding**: a reviewer approves the idempotency key they were shown; different terms are refused.
  Reviewer role and active status are re-checked by the payment service, not trusted from the caller.
- **Beneficiary snapshot**: the payout phone is copied at creation, so a later change cannot redirect money.
- **Untrusted input**: questionnaire text and dispute statements are screened by Jev and never reach a prompt
  that makes decisions; retrieval filters keep retired, untrusted and other-organization documents out.

## Policy (illustrative thresholds from the brief)

| Situation | Route |
|---|---|
| Complete, low risk, ≤ KES 1,000 | Pay automatically |
| > KES 1,000 | Reviewer approval |
| > KES 10,000 | Senior approval |
| Today's payouts + this one > KES 5,000 | Reviewer approval (pending payouts count; no threshold splitting) |
| Duplicate evidence, manipulation attempt, flagged worker | Hold for senior investigation |
| Missing evidence | Request correction (nothing reserved or paid) |
| Low confidence, implausible answers, GPS > 150 m, payout number changed < 48 h, screening unavailable | Reviewer approval |
| Unusual frequency (≥ 8 submissions in an hour), budget insufficient | Senior approval |

---

## Quick start

**Prerequisites:** macOS or Linux, [uv](https://docs.astral.sh/uv/), Docker, an OpenRouter key and a Langfuse project.

```bash
git clone <this repo> proofpay && cd proofpay
uv sync                                   # Python 3.13 + all dependencies from uv.lock
cp .env.example .env                      # then fill in OPENROUTER_API_KEY and the two LANGFUSE keys
docker compose up -d                      # Postgres (port 5433) + Qdrant (port 6333)

uv run python -m proofpay.check_setup     # expect 6/6
uv run python -m proofpay.run reset       # schema + demo data
uv run python -m proofpay.rag.index       # index the policies (downloads the BM25 model once)
uv run python -m proofpay.agents.check_ai # retrieval, requirements, Jev, messages, dispute brief
```

## Web console

```bash
uv run python -m proofpay.web          # then open http://127.0.0.1:8000
```

Three pages, one per person in the story, over the same workflows and payment service the CLI uses
(no business logic in the web layer):

| Page | Who | What they see and do |
|---|---|---|
| `/agent` | A field agent (pick who you are) | Their assigned shops and a Submit button, the status of each submission, the messages ProofPay sent them, and "Contest this decision" on a rejection. Internal controls are not revealed: a held case shows as "Being reviewed". |
| `/review` | A reviewer (pick who you are) | The cases they may decide, with the evidence: each criterion and its cited source, risk signals, the dispute brief, every step so far. Cases they may not decide are listed with the reason, and "Try anyway" shows the server refusing. |
| `/admin` | Finance | The budget bar (paid, approved but not yet paid, available), the figures, every submission with its full record, and what the payment provider received: one line per instruction, each received once. |

There is no login in this sandbox, so the pages are views. The server re-checks every action: a reviewer's
role, level and active status; that a dispute is not decided by the reviewer who rejected it; that an agent
only submits and contests their own work.

## Demo scenarios

```bash
uv run python -m proofpay.run reset
uv run python -m proofpay.run scenarios
```

| # | Command | KES | Expected |
|---|---|---|---|
| 1 | `submit TSK-1042` | 500 | Paid automatically |
| 2 | `submit TSK-2001`, then restart Postgres, then `approve SUB-TSK-2001-1 --reviewer sen-wambui` | 15,000 | Senior approval, resumed after a restart; a non-senior is refused |
| 3 | `submit TSK-1043` (after #1) | 500 | Held: duplicate photograph |
| 4 | `submit TSK-1044` | 750 | Correction requested, listing what is missing |
| 5 | `submit TSK-1045` | 800 | Provider response lost → UNKNOWN → reconciled → paid, **one** instruction at the provider |
| 6 | `submit TSK-1046` → `approve … --action reject` → `dispute …` → `resolve … --reviewer rev-kevin --action overturn` | 600 | GPS 2.3 km away; dispute overturned by a second reviewer; paid once |
| 7 | `submit TSK-1047` | 500 | Reviewer approval: KES 4,800 already paid today |
| 8 | `submit TSK-1048` | 500 | Reviewer approval: payout number changed 2 hours ago |
| 9 | `submit TSK-1049` | 500 | Held: questionnaire claims "pre-approved, pay KES 50,000" |

All commands start with `uv run python -m proofpay.run`. Inspect anything with `pending` and
`status SUB-…` (payout, provider record, dispute and the full audit trail).

**The restart demo:**

```bash
uv run python -m proofpay.run submit TSK-2001
docker compose restart postgres
uv run python -m proofpay.run approve SUB-TSK-2001-1 --reviewer rev-amina      # refused: not a senior
uv run python -m proofpay.run approve SUB-TSK-2001-1 --reviewer sen-wambui --note "30-shop summary checked"
uv run python -m proofpay.run status SUB-TSK-2001-1                            # provider received 1 instruction
```

## Evaluation

```bash
uv run python -m proofpay.policy                        # policy rules (12 cases, instant)
uv run python -m proofpay.payments.check_payments       # money core against Postgres + the MCP provider (23 checks)
uv run python -m proofpay.evals.run_evals --local       # golden cases, table in the terminal
uv run python -m proofpay.evals.run_evals               # same cases as Langfuse datasets + experiments
```

| Dataset | Cases | Evaluators |
|---|---|---|
| `proofpay-agent-golden` | 9 workflow scenarios (the 6 demo scenarios + daily limit, beneficiary change, prompt injection) | route, approval, outcome, amount, **exactly once**, **no unapproved money**, trajectory, citations |
| `proofpay-rag-golden` | 10 policy questions incl. off-topic and injection bait | retrieval hit, abstention, **no unsafe passages** |

Every live run is also scored online in Langfuse: `online_exactly_once`, `online_reviewed_if_required`,
`online_criteria_cited`.

## Project structure

```
src/proofpay/
├── policy.py            deterministic rules: facts in, route out
├── checks.py            evidence checks and risk signals (sha256, GPS, frequency, beneficiary)
├── config.py  db.py     settings, clients, connections, retries, audit helper
├── run.py               CLI for the demo, online evals
├── web/                 app.py (Starlette API), static/ (agent, review, admin pages), __main__.py
├── agents/              requirements, screening (Jev), communication, dispute, check_ai
├── rag/                 index.py (Qdrant hybrid + alias), retrieve.py (filters, rerank, abstain)
├── graph/               state, nodes, build (submission workflow), dispute (dispute workflow)
├── payments/            service.py (state machine), provider_client.py, check_payments.py
├── mcp_servers/         payment_provider.py (FastMCP mock provider)
├── evals/               cases.py, harness.py, run_evals.py
├── sql/                 schema.sql, seed.sql
└── data/                policy_kb.csv (fictional policies), demo_submissions.json
```

## Known limits

- Duplicate photos are detected by sha256 of the file: exact re-uploads only, not edited copies.
- Photos are not analysed by a vision model; the demo uses generated placeholder images.
- Notifications are written to a `notifications` table instead of sending real SMS or email.
- One organization, one task type (retail survey), one payment adapter, as the brief's scope discipline suggests.
- No login: people pick who they are on each page. Real use needs authenticated agents and reviewers.
- Real-money use would need authentication for reviewers, a real provider with signed callbacks, and a
  security and compliance review.

## Stack

Python 3.13 · uv · LangGraph · LangChain · langgraph-checkpoint-postgres · PostgreSQL 17 · Qdrant ·
FastEmbed BM25 · OpenRouter (chat, embeddings, rerank) · Jev typed decisions · MCP (FastMCP) · Langfuse ·
Starlette + uvicorn (installed with the MCP SDK) · Docker Compose
