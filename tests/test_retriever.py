from decimal import Decimal

import psycopg
import pytest
from psycopg.rows import dict_row

from db.seed import seed_database
from src.config import settings
from src.models.schemas import AuditDecision, AuditPolicy, ExtractedInvoice, ExtractedLineItem
from src.services.llm import MockTextEmbedder
from src.services.math_engine import audit_invoice
from src.services.retriever import (
    fetch_vendor_by_gstin,
    resolve_invoice_lines,
    retrieve_policy_clauses,
)


@pytest.mark.asyncio
async def test_hybrid_sku_resolution_and_three_way_match_against_postgres():
    async with await psycopg.AsyncConnection.connect(
        settings.direct_database_url, autocommit=True, row_factory=dict_row
    ) as conn:
        await seed_database(conn)

        vendor = await fetch_vendor_by_gstin(conn, "27AABCU9603R1ZM")
        assert vendor is not None

        # Line 0: resolved via EXACT_ALIAS ("MS Rebar 10mm Apex Spec")
        # Line 1: resolved via TRGM/VECTOR ("Hydraulic Lubricant Oil 68") + UoM DRUM->LITER (20x)
        invoice = ExtractedInvoice(
            doc_type="INVOICE",
            vendor_name="Apex Metals Pvt Ltd",
            vendor_gstin="27AABCU9603R1ZM",
            buyer_gstin="27AAACR5055K1Z5",
            place_of_supply_state="27",
            invoice_number="INV-2026-501",
            invoice_date="2026-12-20",
            po_numbers=["PO-2026-1001"],
            subtotal="30000.00",
            cgst_amount="2700.00",
            sgst_amount="2700.00",
            igst_amount="0.00",
            total_amount="35400.00",
            line_items=[
                ExtractedLineItem(
                    description_raw="MS Rebar 10mm Apex Spec",
                    qty="100",
                    uom="KG",
                    unit_price="100.00",
                    gst_rate="18",
                ),
                ExtractedLineItem(
                    description_raw="Hydraulic Lubricant Oil 68",
                    qty="5",
                    uom="DRUM",
                    unit_price="4000.00",
                    gst_rate="18",
                ),
            ],
        )

        embedder = MockTextEmbedder()
        resolved = await resolve_invoice_lines(conn, vendor["id"], invoice, embedder)

        assert resolved[0].resolution_method == "EXACT_ALIAS"
        assert resolved[0].po_line is not None
        assert resolved[1].resolution_method in {"TRGM", "VECTOR"}
        assert resolved[1].uom_conversion_factor == Decimal("20.0000")

        audit = audit_invoice(invoice, resolved, AuditPolicy())
        assert audit.decision == AuditDecision.AUTO_APPROVE
        assert audit.computed_total == Decimal("35400.00")

        clauses = await retrieve_policy_clauses(conn, "GRN quantity exceeded", embedder)
        assert len(clauses) >= 1