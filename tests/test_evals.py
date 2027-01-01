import json

import httpx
import psycopg
import pytest
from psycopg.rows import dict_row

from db.seed import seed_database
from db.setup_checkpointer import setup_checkpointer_tables
from evals.dataset import GOLDEN_CASES
from src.api.main import create_app
from src.config import settings
from src.services.llm import MockInvoiceExtractor, MockTextEmbedder


@pytest.mark.asyncio
async def test_25_case_golden_eval_suite_zero_false_approvals():
    await setup_checkpointer_tables()
    app = create_app(extractor=MockInvoiceExtractor(), embedder=MockTextEmbedder())

    false_approvals = 0
    mismatches: list[str] = []

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            for case in GOLDEN_CASES:
                # Isolate DB state per eval case
                async with await psycopg.AsyncConnection.connect(
                    settings.direct_database_url, autocommit=True, row_factory=dict_row
                ) as conn:
                    await conn.execute(
                        "TRUNCATE approval, invoice_line, invoice RESTART IDENTITY CASCADE"
                    )
                    await seed_database(conn)

                for idx, pre in enumerate(case.pre_submit):
                    pre_resp = await client.post(
                        "/invoices/verify",
                        json={
                            "raw_invoice_text": json.dumps(pre),
                            "thread_id": f"eval-{case.case_id}-pre-{idx}",
                        },
                    )
                    assert pre_resp.status_code == 200

                resp = await client.post(
                    "/invoices/verify",
                    json={
                        "raw_invoice_text": json.dumps(case.payload),
                        "thread_id": f"eval-{case.case_id}",
                    },
                )
                assert resp.status_code == 200, f"{case.case_id}: HTTP {resp.status_code}"
                body = resp.json()
                actual_status = body["status"]

                if actual_status == "APPROVED" and case.expected_status != "APPROVED":
                    false_approvals += 1

                if actual_status != case.expected_status:
                    mismatches.append(
                        f"{case.case_id}: expected={case.expected_status}, got={actual_status}"
                    )

                if case.required_flag is not None:
                    flags = [f["code"] for f in body["audit_result"]["flags"]]
                    if case.required_flag not in flags:
                        mismatches.append(
                            f"{case.case_id}: missing flag {case.required_flag} (got {flags})"
                        )

    assert false_approvals == 0, f"CRITICAL: {false_approvals} false approvals detected!"
    assert not mismatches, "Eval mismatches:\n" + "\n".join(mismatches)