[![CI](https://github.com/rounakkumarsah/invoice-po-verification-agent/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/rounakkumarsah/invoice-po-verification-agent/actions/workflows/ci.yml)

# Invoice-to-PO Verification Agent

Production-grade **3-way B2B invoice verification agent** (`PO + GRN + Invoice`) built with **FastAPI**, **LangGraph**, **PostgreSQL (`pgvector` + `pg_trgm` + `AsyncPostgresSaver`)**, and **Gemini API**.

## Why This Architecture?

Most LLM agent demos let the model compute totals and decide approvals, store state in memory, and lack idempotency. In finance/procurement, a single hallucinated approval leaks money.

This system enforces a strict separation of concerns:

- **LLM only extracts unstructured fields** into strict Pydantic schemas (`str` money fields, no arithmetic validators so retries never fudge numbers, untrusted document text isolated in XML tags, zero tools attached).
- **100% deterministic Python (`Decimal`) & SQL decide approvals** — 3-way quantity cap (`min(ordered, grn_accepted) - already_billed`), UoM conversions (`DRUM -> LITER`), Indian GST intra/inter-state validation (`CGST+SGST` vs `IGST`), ±₹1 rounding tolerance, and ±2% upward price variance cap.
- **Hybrid Retrieval (SQL-first, vectors as fallback):** Confirmed `sku_alias` -> `pg_trgm` trigram similarity -> `pgvector` (768-dim) semantic fallback -> Human Review (confirmed mappings save back to `sku_alias`).
- **Crash-Safe Human-in-the-Loop (HITL):** LangGraph `interrupt()` runs in a dedicated side-effect-free node persisted via `AsyncPostgresSaver` (`LANGGRAPH_STRICT_MSGPACK=true`). Paused threads survive full process restarts.
- **Concurrency & Idempotency Guards:** Separate direct connection pool with PostgreSQL session advisory locks (`pg_try_advisory_lock`) prevents concurrent `thread_id` races; `interrupt_id` validation blocks stale double-resumes (`409 Conflict`); atomic `SELECT ... FOR UPDATE` + `ON CONFLICT DO NOTHING` guarantees exactly-once ledger commits.

## Workflow Graph

```text
POST /invoices/verify (PostgreSQL Advisory Lock)
        |
        v
1. extract_invoice      --> Gemini (json_schema + Postgres llm_cache) / Mock
        |
        v
2. retrieve_and_audit   --> SQL (PO + GRN + Duplicates) + Hybrid SKU RAG + Decimal Audit Engine
        |
        +-- AUTO_APPROVE / AUTO_REJECT --> 4. commit_ledger (Atomic FOR UPDATE + Audit Log) --> END
        |
        +-- HUMAN_REVIEW --> 3. human_review [LangGraph interrupt() -> Postgres Checkpoint]
                                        |
                             POST /invoices/{thread_id}/decision (interrupt_id verified)
                                        |
                                        v
                             4. commit_ledger (Updates PO billed_qty + Learns SKU Alias) --> END
```

## Quick Start

```bash
# 1. Start PostgreSQL (pgvector + pg_trgm)
docker compose up -d

# 2. Setup environment
cp .env.example .env
python -m venv .venv
source .venv/bin/activate   # Windows: .\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"

# 3. Initialize LangGraph checkpointer tables & seed sample PO/GRN data
python -m db.setup_checkpointer
python -m db.seed

# 4. Run full test suite (Unit + Postgres Hybrid RAG + Restart-Resume HITL + 25-Case Eval Gate)
pytest -v

# 5. Run CLI evaluation report (mock or live Gemini API)
python -m evals.run_evals --mode mock
# python -m evals.run_evals --mode live --limit 5

# 6. Start FastAPI server
uvicorn src.api.main:app --reload
```

## Evaluation Coverage (25 Golden Cases)

| Category | Count | Target |
| --- | --- | --- |
| Auto-Approve (clean alias, UoM conversion, fuzzy TRGM, partial shipment, ±₹1 rounding, ≤2% price) | 8 | 100% |
| Human Review (GRN short delivery, cumulative overbill, >2% price variance, missing UoM, IGST/CGST mismatch, GST rate mismatch, math errors, non-PO freight, >₹50k threshold, credit notes, >16 char inv no, near-duplicate, prompt injection) | 16 | 100% |
| Hard Reject (exact case-insensitive duplicate per vendor + FY) | 1 | 100% |
| **False Approval Rate** | **0 / 25** | **0%** |

See [SPEC.md](SPEC.md) for failure modes, database schema decisions, and Gemini free-tier rate-limit design.
