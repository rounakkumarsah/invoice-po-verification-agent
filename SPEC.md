*(Note: README table mein Reject count `1` kar dena ya ek `26_reject_unknown_vendor` case add kar sakte ho—abhi `GOLDEN_CASES` mein exact 25 cases hain: 8 Approved, 16 Review, 1 Reject. Accuracy ke liye table mein `8 / 16 / 1` likhna!)*

---

#### 6. `SPEC.md`
```markdown
# System Specification — Invoice-to-PO Verification Agent

## 1. Core Engineering Decisions & Tradeoffs
- **Why 3-Way Match (PO + GRN + Invoice) instead of 2-Way?** Matching only Invoice to PO allows billing for goods that were ordered but never delivered. `billable_qty = min(ordered_qty, SUM(grn_accepted_qty)) - already_billed_qty`.
- **Why SQL-first Hybrid Retrieval?** Financial identity (vendor GSTIN, PO lines, duplicates, tax rates) cannot be probabilistic. `pgvector` is strictly scoped to candidate PO SKUs after exact `sku_alias` and `pg_trgm` lookups fail, plus retrieving policy text for human explanations.
- **Why Dedicated Lock Pool?** Open-source LangGraph does not serialize concurrent requests for the same `thread_id`. Running `pg_try_advisory_lock` on the checkpointer pool risks pool starvation/deadlock under load; isolating it on `DIRECT_DATABASE_URL` ensures fast-fail `409 Conflict`.
- **Why `str` Money Fields in Extraction Schema?** Prevents IEEE-754 float drift and avoids pushing the LLM to alter erroneous invoice numbers during Pydantic validation retries.

## 2. Failure Modes Handled
1. **Pre-interrupt side-effect duplication:** `human_review` contains zero DB writes; all ledger writes occur in `commit_ledger` post-resume.
2. **Stale / double-click resume:** `POST /invoices/{thread_id}/decision` verifies `interrupt_id` against `graph.aget_state(cfg).interrupts` under an advisory lock and writes `approval` with `ON CONFLICT (invoice_id) DO NOTHING`.
3. **Concurrent PO overbilling:** `commit_ledger` acquires row locks via `SELECT id FROM po_line WHERE id = %s FOR UPDATE` in sorted `po_line_id` order to prevent deadlocks and race conditions.
4. **Prompt injection in line descriptions:** Document text is wrapped in `<untrusted_invoice_document>`, extraction has no tools, and approval logic runs in deterministic Python.
5. **Gemini free-tier 429s:** SHA-256 `llm_cache` in Postgres avoids repeat calls; semaphore pacing + `Retry-After` backoff handles RPM limits; `PerDay` quota exhaustion fails fast without burning retries.