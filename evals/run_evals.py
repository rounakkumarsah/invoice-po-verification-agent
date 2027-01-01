import argparse
import asyncio
import json
import sys
import time

import httpx
import psycopg
from psycopg.rows import dict_row

from db.seed import seed_database
from db.setup_checkpointer import setup_checkpointer_tables
from evals.dataset import GOLDEN_CASES
from src.api.main import create_app
from src.config import settings
from src.services.llm import (
    DailyQuotaExhausted,
    GeminiInvoiceExtractor,
    MockInvoiceExtractor,
    MockTextEmbedder,
)


def _render_unstructured_invoice(payload: dict) -> str:
    """Converts a golden case dict into realistic messy plain-text invoice for live LLM evals."""
    lines_txt = "\n".join(
        f"  - {i + 1}. {li['description_raw']} | Qty: {li['qty']} {li['uom']} "
        f"| Rate: INR {li['unit_price']} | GST: {li['gst_rate']}%"
        for i, li in enumerate(payload["line_items"])
    )
    return (
        f"DOCUMENT TYPE: {payload['doc_type']}\n"
        f"SUPPLIER: {payload['vendor_name']} (GSTIN: {payload['vendor_gstin']})\n"
        f"BUYER GSTIN: {payload['buyer_gstin']} | PLACE OF SUPPLY STATE CODE: {payload['place_of_supply_state']}\n"
        f"INVOICE NO: {payload['invoice_number']} | DATE: {payload['invoice_date']}\n"
        f"PO REFERENCE: {', '.join(payload['po_numbers'])}\n"
        f"LINE ITEMS:\n{lines_txt}\n"
        f"TAXABLE SUBTOTAL: {payload['subtotal']}\n"
        f"CGST: {payload['cgst_amount']} | SGST: {payload['sgst_amount']} | IGST: {payload['igst_amount']}\n"
        f"GRAND TOTAL: {payload['total_amount']}\n"
    )


async def run_evals(mode: str, limit: int | None = None) -> None:
    await setup_checkpointer_tables()
    extractor = GeminiInvoiceExtractor(max_rpm=10) if mode == "live" else MockInvoiceExtractor()
    app = create_app(extractor=extractor, embedder=MockTextEmbedder())

    cases = GOLDEN_CASES[:limit] if limit else GOLDEN_CASES
    passed = 0
    false_approvals = 0
    t0 = time.perf_counter()

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            for case in cases:
                async with await psycopg.AsyncConnection.connect(
                    settings.direct_database_url, autocommit=True, row_factory=dict_row
                ) as conn:
                    await conn.execute(
                        "TRUNCATE approval, invoice_line, invoice RESTART IDENTITY CASCADE"
                    )
                    await seed_database(conn)

                try:
                    for idx, pre in enumerate(case.pre_submit):
                        raw_pre = (
                            _render_unstructured_invoice(pre)
                            if mode == "live"
                            else json.dumps(pre)
                        )
                        await client.post(
                            "/invoices/verify",
                            json={"raw_invoice_text": raw_pre, "thread_id": f"cli-{case.case_id}-p{idx}"},
                        )

                    raw_text = (
                        _render_unstructured_invoice(case.payload)
                        if mode == "live"
                        else json.dumps(case.payload)
                    )
                    resp = await client.post(
                        "/invoices/verify",
                        json={"raw_invoice_text": raw_text, "thread_id": f"cli-{case.case_id}"},
                    )
                    body = resp.json()
                    actual = body["status"]
                    flags = [f["code"] for f in body["audit_result"]["flags"]]
                    flag_ok = case.required_flag is None or case.required_flag in flags
                    ok = actual == case.expected_status and flag_ok
                    if actual == "APPROVED" and case.expected_status != "APPROVED":
                        false_approvals += 1
                    if ok:
                        passed += 1
                    mark = "PASS" if ok else "FAIL"
                    extra = "" if ok else f" flags={flags}"
                    print(
                        f"[{mark}] {case.case_id:<42} expected={case.expected_status:<14} "
                        f"got={actual}{extra}"
                    )
                except DailyQuotaExhausted:
                    print("Stopped early: Gemini free-tier daily quota exhausted (cached results saved).")
                    break

    elapsed = time.perf_counter() - t0
    print("\n--- EVAL SUMMARY ---")
    print(f"Mode:            {mode}")
    print(f"Cases evaluated: {len(cases)}")
    print(f"Passed:          {passed}/{len(cases)} ({(passed / len(cases)) * 100:.1f}%)")
    print(f"False Approvals: {false_approvals} (target: 0)")
    print(f"Elapsed:         {elapsed:.2f}s")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["mock", "live"], default="mock")
    parser.add_argument("--limit", type=int, default=None)
    args = parser.parse_args()

    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(run_evals(args.mode, args.limit))