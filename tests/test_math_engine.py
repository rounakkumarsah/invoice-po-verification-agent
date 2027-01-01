from decimal import Decimal

from src.models.schemas import (
    AuditDecision,
    AuditPolicy,
    ExtractedInvoice,
    ExtractedLineItem,
    POContextLine,
    ResolvedInvoiceLine,
)
from src.services.math_engine import audit_invoice, normalize_invoice_number

VALID_VENDOR_GSTIN_MH = "27AABCU9603R1ZM"  # State 27 (Maharashtra)
VALID_BUYER_GSTIN_MH = "27AAACR5055K1Z5"


def _base_po_line(**overrides) -> POContextLine:
    defaults = {
        "po_line_id": 1,
        "po_no": "PO-1001",
        "sku_id": 10,
        "sku_code": "RAW-STEEL-KG",
        "base_uom": "KG",
        "ordered_qty": Decimal(100),
        "grn_accepted_qty": Decimal(100),
        "already_billed_qty": Decimal(0),
        "unit_price": Decimal("100.0000"),
        "gst_rate": Decimal("18.00"),
    }
    defaults.update(overrides)
    return POContextLine(**defaults)


def _base_invoice(**overrides) -> ExtractedInvoice:
    defaults = {
        "doc_type": "INVOICE",
        "vendor_name": "Apex Metals Pvt Ltd",
        "vendor_gstin": VALID_VENDOR_GSTIN_MH,
        "buyer_gstin": VALID_BUYER_GSTIN_MH,
        "place_of_supply_state": "27",
        "invoice_number": "INV-2026-001",
        "invoice_date": "2026-12-20",
        "po_numbers": ["PO-1001"],
        "subtotal": "10000.00",
        "cgst_amount": "900.00",
        "sgst_amount": "900.00",
        "igst_amount": "0.00",
        "total_amount": "11800.00",
        "line_items": [
            ExtractedLineItem(
                description_raw="Steel Rods 10mm",
                qty="100",
                uom="KG",
                unit_price="100.00",
                gst_rate="18",
            )
        ],
    }
    defaults.update(overrides)
    return ExtractedInvoice(**defaults)


def _resolved(po_line: POContextLine | None, **overrides) -> list[ResolvedInvoiceLine]:
    defaults = {
        "line_index": 0,
        "description_raw": "Steel Rods 10mm",
        "invoiced_qty": Decimal(100),
        "invoiced_uom": "KG",
        "invoiced_unit_price": Decimal("100.00"),
        "invoiced_gst_rate": Decimal("18.00"),
        "po_line": po_line,
        "uom_conversion_factor": None,
        "resolution_method": "EXACT_ALIAS",
    }
    defaults.update(overrides)
    return [ResolvedInvoiceLine(**defaults)]


def test_clean_three_way_match_auto_approves():
    res = audit_invoice(_base_invoice(), _resolved(_base_po_line()), AuditPolicy())
    assert res.decision == AuditDecision.AUTO_APPROVE
    assert res.computed_total == Decimal("11800.00")
    assert res.net_payable == Decimal("11800.00")


def test_grn_short_delivery_blocks_auto_approve():
    # PO ordered 100 KG, but warehouse only received 60 KG on GRN
    po = _base_po_line(ordered_qty=Decimal(100), grn_accepted_qty=Decimal(60))
    res = audit_invoice(_base_invoice(), _resolved(po), AuditPolicy())
    assert res.decision == AuditDecision.HUMAN_REVIEW
    assert any(f.code == "GRN_OR_PO_QTY_EXCEEDED" for f in res.flags)


def test_uom_conversion_drums_to_kg_auto_approves():
    # PO is 100 KG @ 100/KG; Invoice bills 5 DRUMS @ 2000/DRUM (1 DRUM = 20 KG)
    po = _base_po_line()
    lines = _resolved(
        po,
        invoiced_qty=Decimal(5),
        invoiced_uom="DRUM",
        invoiced_unit_price=Decimal("2000.00"),
        uom_conversion_factor=Decimal(20),
    )
    res = audit_invoice(_base_invoice(), lines, AuditPolicy())
    assert res.decision == AuditDecision.AUTO_APPROVE


def test_missing_uom_conversion_routes_to_review():
    po = _base_po_line()
    lines = _resolved(
        po,
        invoiced_qty=Decimal(5),
        invoiced_uom="DRUM",
        invoiced_unit_price=Decimal("2000.00"),
        uom_conversion_factor=None,
    )
    res = audit_invoice(_base_invoice(), lines, AuditPolicy())
    assert res.decision == AuditDecision.HUMAN_REVIEW
    assert any(f.code == "UOM_CONVERSION_MISSING" for f in res.flags)


def test_intra_state_igst_flagged_for_review():
    inv = _base_invoice(cgst_amount="0", sgst_amount="0", igst_amount="1800.00")
    res = audit_invoice(inv, _resolved(_base_po_line()), AuditPolicy())
    assert res.decision == AuditDecision.HUMAN_REVIEW
    assert any(f.code == "TAX_TYPE_MISMATCH_INTRA_STATE" for f in res.flags)


def test_sub_paise_tax_rounding_within_tolerance_approves():
    # Header tax is 1800.60 vs computed 1800.00 -> diff 0.60 <= 1.00 tolerance
    inv = _base_invoice(cgst_amount="900.30", sgst_amount="900.30", total_amount="11800.60")
    res = audit_invoice(inv, _resolved(_base_po_line()), AuditPolicy())
    assert res.decision == AuditDecision.AUTO_APPROVE
    assert any(f.code == "TAX_ROUNDING_TOLERANCE_APPLIED" for f in res.flags)


def test_price_variance_above_tolerance_routes_to_review():
    # PO unit price 100, invoice charges 105 (+5% > 2% tolerance)
    inv = _base_invoice(
        subtotal="10500.00", cgst_amount="945.00", sgst_amount="945.00", total_amount="12390.00"
    )
    lines = _resolved(_base_po_line(), invoiced_unit_price=Decimal("105.00"))
    res = audit_invoice(inv, lines, AuditPolicy())
    assert res.decision == AuditDecision.HUMAN_REVIEW
    assert any(f.code == "PRICE_VARIANCE_EXCEEDED" for f in res.flags)


def test_exact_duplicate_hard_rejects_and_near_duplicate_reviews():
    res_exact = audit_invoice(
        _base_invoice(), _resolved(_base_po_line()), AuditPolicy(), is_exact_duplicate=True
    )
    assert res_exact.decision == AuditDecision.AUTO_REJECT

    res_near = audit_invoice(
        _base_invoice(invoice_number="INV/2026/001"),
        _resolved(_base_po_line()),
        AuditPolicy(),
        is_near_duplicate=True,
    )
    assert res_near.decision == AuditDecision.HUMAN_REVIEW
    assert normalize_invoice_number("INV-2026-001") == normalize_invoice_number("INV/2026/001")


def test_credit_note_inverts_net_payable_and_requires_review():
    inv = _base_invoice(doc_type="CREDIT_NOTE")
    res = audit_invoice(inv, _resolved(_base_po_line()), AuditPolicy())
    assert res.decision == AuditDecision.HUMAN_REVIEW
    assert res.net_payable == Decimal("-11800.00")


def test_high_value_invoice_routes_to_review():
    policy = AuditPolicy(auto_approve_max_amount=Decimal("5000.00"))
    res = audit_invoice(_base_invoice(), _resolved(_base_po_line()), policy)
    assert res.decision == AuditDecision.HUMAN_REVIEW
    assert any(f.code == "HIGH_VALUE_THRESHOLD_EXCEEDED" for f in res.flags)