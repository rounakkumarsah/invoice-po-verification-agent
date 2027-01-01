import hashlib
import json
from decimal import Decimal
from typing import Any

from langgraph.types import interrupt
from psycopg_pool import AsyncConnectionPool

from src.config import settings
from src.models.schemas import (
    AuditDecision,
    AuditPolicy,
    ExtractedInvoice,
    ResolvedInvoiceLine,
)
from src.services.llm import InvoiceExtractor, TextEmbedder
from src.services.math_engine import audit_invoice
from src.services.retriever import (
    check_duplicates,
    derive_indian_fy,
    fetch_vendor_by_gstin,
    normalize_alias,
    resolve_invoice_lines,
    retrieve_policy_clauses,
)


def make_nodes(
    pool: AsyncConnectionPool,
    extractor: InvoiceExtractor,
    embedder: TextEmbedder,
):
    async def extract_invoice_node(state: dict[str, Any]) -> dict[str, Any]:
        raw_text = state["raw_invoice_text"]
        file_sha = state.get("file_sha256") or hashlib.sha256(raw_text.encode("utf-8")).hexdigest()
        async with pool.connection() as conn:
            extracted = await extractor.extract(raw_text, conn=conn)
        return {
            "file_sha256": file_sha,
            "extracted_invoice": extracted.model_dump(mode="json"),
        }

    async def retrieve_and_audit_node(state: dict[str, Any]) -> dict[str, Any]:
        invoice = ExtractedInvoice.model_validate(state["extracted_invoice"])
        fy = derive_indian_fy(invoice.invoice_date)
        policy = AuditPolicy(
            auto_approve_max_amount=settings.auto_approve_max_amount,
            tax_rounding_tolerance_inr=settings.tax_rounding_tolerance_inr,
            price_variance_tolerance_pct=settings.price_variance_tolerance_pct,
        )

        async with pool.connection() as conn:
            vendor = await fetch_vendor_by_gstin(conn, invoice.vendor_gstin)
            if vendor is None:
                audit = audit_invoice(
                    invoice,
                    [],
                    policy,
                    vendor_exists=False,
                )
                return {
                    "vendor_id": None,
                    "fy": fy,
                    "resolved_lines": [],
                    "audit_result": audit.model_dump(mode="json"),
                    "policy_clauses": [],
                }

            vendor_id = vendor["id"]
            is_exact_dup, is_near_dup = await check_duplicates(
                conn, vendor_id, fy, invoice.invoice_number
            )
            resolved = await resolve_invoice_lines(conn, vendor_id, invoice, embedder)
            audit = audit_invoice(
                invoice,
                resolved,
                policy,
                is_exact_duplicate=is_exact_dup,
                is_near_duplicate=is_near_dup,
                vendor_exists=True,
            )

            clauses: list[dict[str, Any]] = []
            if audit.decision == AuditDecision.HUMAN_REVIEW and audit.flags:
                flag_summary = "; ".join(f"{f.code}: {f.message}" for f in audit.flags)
                raw_clauses = await retrieve_policy_clauses(conn, flag_summary, embedder, top_k=2)
                clauses = [
                    {
                        "section": c["section"],
                        "body": c["body"],
                        "similarity": round(float(c["similarity"]), 4),
                    }
                    for c in raw_clauses
                ]

        return {
            "vendor_id": vendor_id,
            "fy": fy,
            "resolved_lines": [r.model_dump(mode="json") for r in resolved],
            "audit_result": audit.model_dump(mode="json"),
            "policy_clauses": clauses,
        }

    async def human_review_node(state: dict[str, Any]) -> dict[str, Any]:
        # Dedicated interrupt node: zero side effects before interrupt(), no try/except wrapper.
        payload = {
            "thread_id": state["thread_id"],
            "invoice_number": state["extracted_invoice"]["invoice_number"],
            "vendor_gstin": state["extracted_invoice"]["vendor_gstin"],
            "audit_result": state["audit_result"],
            "policy_clauses": state.get("policy_clauses", []),
        }
        decision = interrupt(payload)
        return {"human_decision": decision}

    async def commit_ledger_node(state: dict[str, Any]) -> dict[str, Any]:
        invoice = ExtractedInvoice.model_validate(state["extracted_invoice"])
        audit_dict = state["audit_result"]
        vendor_id = state.get("vendor_id")
        human_decision = state.get("human_decision")

        if human_decision is not None:
            final_status = "APPROVED" if human_decision["decision"] == "APPROVED" else "REJECTED"
            actor = human_decision["actor"]
            interrupt_id = human_decision.get("interrupt_id")
        elif audit_dict["decision"] == AuditDecision.AUTO_APPROVE:
            final_status = "APPROVED"
            actor = "system:deterministic_audit"
            interrupt_id = None
        else:
            final_status = "REJECTED"
            actor = "system:deterministic_audit"
            interrupt_id = None

        # Unknown vendor cannot be inserted due to FK constraint; return clean terminal rejection.
        if vendor_id is None:
            return {"final_status": "REJECTED", "invoice_db_id": None}

        resolved_lines = [
            ResolvedInvoiceLine.model_validate(r) for r in state.get("resolved_lines", [])
        ]

        async with pool.connection() as conn, conn.transaction():
            # 1. Upsert invoice by unique thread_id (idempotent across retries)
            cur = await conn.execute(
                """
                INSERT INTO invoice (
                    vendor_id, fy, number_raw, number_norm, doc_type,
                    status, file_sha256, total_amount, thread_id
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (thread_id) DO UPDATE SET status = EXCLUDED.status
                RETURNING id
                """,
                (
                    vendor_id,
                    state["fy"],
                    invoice.invoice_number.strip(),
                    audit_dict["invoice_number_norm"],
                    invoice.doc_type,
                    final_status,
                    state["file_sha256"],
                    Decimal(str(audit_dict["computed_total"])),
                    state["thread_id"],
                ),
            )
            invoice_db_id = (await cur.fetchone())["id"]

            # 2. Insert invoice lines once
            cur = await conn.execute(
                "SELECT COUNT(*) AS cnt FROM invoice_line WHERE invoice_id = %s",
                (invoice_db_id,),
            )
            if (await cur.fetchone())["cnt"] == 0:
                for line in resolved_lines:
                    await conn.execute(
                        """
                        INSERT INTO invoice_line (
                            invoice_id, po_line_id, description_raw, qty, uom, unit_price, gst_rate
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s)
                        """,
                        (
                            invoice_db_id,
                            line.po_line.po_line_id if line.po_line else None,
                            line.description_raw,
                            line.invoiced_qty,
                            line.invoiced_uom,
                            line.invoiced_unit_price,
                            line.invoiced_gst_rate,
                        ),
                    )

            # 3. Record approval row idempotently (returns row ONLY on first commit)
            evidence = {
                "audit_result": audit_dict,
                "policy_clauses": state.get("policy_clauses", []),
                "human_note": human_decision.get("note") if human_decision else None,
            }
            cur = await conn.execute(
                """
                INSERT INTO approval (invoice_id, decision, actor, interrupt_id, evidence)
                VALUES (%s, %s, %s, %s, %s::jsonb)
                ON CONFLICT (invoice_id) DO NOTHING
                RETURNING invoice_id
                """,
                (invoice_db_id, final_status, actor, interrupt_id, json.dumps(evidence)),
            )
            newly_committed = (await cur.fetchone()) is not None

            # 4. Update PO billed_qty ONLY on first APPROVED commit with row-level locks
            if newly_committed and final_status == "APPROVED" and invoice.doc_type == "INVOICE":
                updates: dict[int, Decimal] = {}
                for line in resolved_lines:
                    if line.po_line is None:
                        continue
                    factor = line.uom_conversion_factor or Decimal(1)
                    base_qty = abs(line.invoiced_qty) * factor
                    updates[line.po_line.po_line_id] = (
                        updates.get(line.po_line.po_line_id, Decimal(0)) + base_qty
                    )

                for po_line_id in sorted(updates):
                    await conn.execute(
                        "SELECT id FROM po_line WHERE id = %s FOR UPDATE",
                        (po_line_id,),
                    )
                    await conn.execute(
                        "UPDATE po_line SET billed_qty = billed_qty + %s WHERE id = %s",
                        (updates[po_line_id], po_line_id),
                    )

            # 5. Learn human-confirmed SKU alias so future invoices resolve in SQL
            if human_decision and human_decision.get("confirmed_aliases"):
                for alias_entry in human_decision["confirmed_aliases"]:
                    await conn.execute(
                        """
                        INSERT INTO sku_alias (
                            vendor_id, alias_norm, sku_id, uom_conversion_factor, confirmed_by
                        )
                        VALUES (%s, %s, %s, %s, %s)
                        ON CONFLICT (vendor_id, alias_norm) DO NOTHING
                        """,
                        (
                            vendor_id,
                            normalize_alias(alias_entry["raw_description"]),
                            alias_entry["sku_id"],
                            Decimal(str(alias_entry.get("uom_conversion_factor", "1.0"))),
                            actor,
                        ),
                    )

        return {"final_status": final_status, "invoice_db_id": invoice_db_id}

    return {
        "extract_invoice": extract_invoice_node,
        "retrieve_and_audit": retrieve_and_audit_node,
        "human_review": human_review_node,
        "commit_ledger": commit_ledger_node,
    }