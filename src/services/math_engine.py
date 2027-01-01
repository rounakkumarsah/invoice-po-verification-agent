import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from src.models.schemas import (
    AuditDecision,
    AuditFlag,
    AuditPolicy,
    AuditResult,
    AuditSeverity,
    ExtractedInvoice,
    ResolvedInvoiceLine,
)

GSTIN_REGEX = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z]{1}[1-9A-Z]{1}Z[0-9A-Z]{1}$")
TWO_PLACES = Decimal("0.01")


def normalize_invoice_number(raw: str) -> str:
    """Canonical key for near-duplicate detection (INV-2026-001 == INV/2026/001)."""
    return re.sub(r"[^a-z0-9]", "", raw.strip().lower())


def parse_decimal(raw: str, field_name: str) -> Decimal:
    cleaned = raw.strip().replace(",", "").replace("₹", "").replace("INR", "").strip()
    try:
        val = Decimal(cleaned)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid decimal value for {field_name}: {raw!r}") from exc
    if not val.is_finite():
        raise ValueError(f"Non-finite decimal value for {field_name}: {raw!r}")
    return val


def _q2(val: Decimal) -> Decimal:
    return val.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def audit_invoice(
    invoice: ExtractedInvoice,
    resolved_lines: list[ResolvedInvoiceLine],
    policy: AuditPolicy,
    *,
    is_exact_duplicate: bool = False,
    is_near_duplicate: bool = False,
    vendor_exists: bool = True,
) -> AuditResult:
    """
    100% deterministic 3-way (PO + GRN + Invoice) & GST audit engine.
    LLM never decides approval; this function owns all financial and compliance rules.
    """
    flags: list[AuditFlag] = []
    inv_norm = normalize_invoice_number(invoice.invoice_number)

    # 1. Duplicate & Vendor Identity Checks
    if is_exact_duplicate:
        flags.append(
            AuditFlag(
                code="EXACT_DUPLICATE_INVOICE",
                severity=AuditSeverity.HARD_REJECT,
                message=f"Invoice {invoice.invoice_number!r} already exists for this vendor and FY.",
            )
        )
    elif is_near_duplicate:
        flags.append(
            AuditFlag(
                code="NEAR_DUPLICATE_INVOICE",
                severity=AuditSeverity.REVIEW,
                message=(
                    f"Invoice {invoice.invoice_number!r} matches an existing normalized invoice "
                    f"key ({inv_norm}). Verify distinct series before payment."
                ),
            )
        )

    if not vendor_exists:
        flags.append(
            AuditFlag(
                code="UNKNOWN_VENDOR_GSTIN",
                severity=AuditSeverity.HARD_REJECT,
                message=f"Vendor GSTIN {invoice.vendor_gstin!r} not found in master records.",
            )
        )

    gstin_clean = invoice.vendor_gstin.strip().upper()
    if not GSTIN_REGEX.match(gstin_clean):
        flags.append(
            AuditFlag(
                code="INVALID_VENDOR_GSTIN_FORMAT",
                severity=AuditSeverity.HARD_REJECT,
                message=f"Vendor GSTIN {invoice.vendor_gstin!r} fails 15-char GSTIN format check.",
            )
        )

    # GST Rule 46(b): invoice number max 16 characters
    if len(invoice.invoice_number.strip()) > 16:
        flags.append(
            AuditFlag(
                code="INVOICE_NO_EXCEEDS_16_CHARS",
                severity=AuditSeverity.REVIEW,
                message="Invoice number exceeds 16 characters (GST Rule 46(b)).",
            )
        )

    # 2. Parse Header Money Fields
    header_subtotal = parse_decimal(invoice.subtotal, "subtotal")
    header_cgst = parse_decimal(invoice.cgst_amount, "cgst_amount")
    header_sgst = parse_decimal(invoice.sgst_amount, "sgst_amount")
    header_igst = parse_decimal(invoice.igst_amount, "igst_amount")
    header_total = parse_decimal(invoice.total_amount, "total_amount")
    header_tax = header_cgst + header_sgst + header_igst

    # 3. Intra-state (CGST+SGST) vs Inter-state (IGST) Validation
    if GSTIN_REGEX.match(gstin_clean):
        supplier_state = gstin_clean[:2]
        pos_state = invoice.place_of_supply_state.strip().zfill(2)
        if supplier_state == pos_state:
            if header_igst != Decimal(0):
                flags.append(
                    AuditFlag(
                        code="TAX_TYPE_MISMATCH_INTRA_STATE",
                        severity=AuditSeverity.REVIEW,
                        message=(
                            f"Intra-state supply (state {supplier_state}) billed with IGST "
                            f"({header_igst}) instead of CGST+SGST."
                        ),
                    )
                )
        else:
            if header_cgst != Decimal(0) or header_sgst != Decimal(0):
                flags.append(
                    AuditFlag(
                        code="TAX_TYPE_MISMATCH_INTER_STATE",
                        severity=AuditSeverity.REVIEW,
                        message=(
                            f"Inter-state supply ({supplier_state} -> {pos_state}) billed with "
                            f"CGST/SGST instead of IGST."
                        ),
                    )
                )

    # 4. Line-Level 3-Way Match (PO + GRN + Invoice) & Math Verification
    computed_subtotal = Decimal(0)
    computed_tax_line_sum = Decimal(0)

    for line in resolved_lines:
        qty_abs = abs(line.invoiced_qty)
        line_taxable = qty_abs * line.invoiced_unit_price
        line_tax = line_taxable * (line.invoiced_gst_rate / Decimal(100))
        computed_subtotal += line_taxable
        computed_tax_line_sum += _q2(line_tax)

        if line.po_line is None:
            flags.append(
                AuditFlag(
                    code="UNMATCHED_PO_LINE",
                    severity=AuditSeverity.REVIEW,
                    message=f"Line {line.line_index} ({line.description_raw!r}) has no matched PO line.",
                    line_index=line.line_index,
                )
            )
            continue

        po = line.po_line

        # UoM conversion check
        inv_uom = line.invoiced_uom.strip().upper()
        po_uom = po.base_uom.strip().upper()
        if inv_uom == po_uom:
            factor = Decimal(1)
        elif line.uom_conversion_factor is not None and line.uom_conversion_factor > 0:
            factor = line.uom_conversion_factor
        else:
            flags.append(
                AuditFlag(
                    code="UOM_CONVERSION_MISSING",
                    severity=AuditSeverity.REVIEW,
                    message=(
                        f"Line {line.line_index} billed in {inv_uom}, PO is in {po_uom}, "
                        "and no verified conversion factor exists."
                    ),
                    line_index=line.line_index,
                )
            )
            continue

        base_qty = qty_abs * factor
        base_unit_price = line.invoiced_unit_price / factor

        # Skip GRN overbilling check for Credit Notes (they reduce payable)
        if invoice.doc_type == "INVOICE" and base_qty > po.billable_qty:
            flags.append(
                AuditFlag(
                    code="GRN_OR_PO_QTY_EXCEEDED",
                    severity=AuditSeverity.REVIEW,
                    message=(
                        f"Line {line.line_index} bills {base_qty} {po_uom}, exceeding "
                        f"billable 3-way qty {po.billable_qty} {po_uom} "
                        f"(ordered={po.ordered_qty}, grn={po.grn_accepted_qty}, "
                        f"already_billed={po.already_billed_qty})."
                    ),
                    line_index=line.line_index,
                )
            )

        # Unit price variance check (only upward variance breaches tolerance; lower price is logged)
        if po.unit_price > 0:
            variance_pct = ((base_unit_price - po.unit_price) / po.unit_price) * Decimal(100)
            if variance_pct > policy.price_variance_tolerance_pct:
                flags.append(
                    AuditFlag(
                        code="PRICE_VARIANCE_EXCEEDED",
                        severity=AuditSeverity.REVIEW,
                        message=(
                            f"Line {line.line_index} base unit price {base_unit_price:.4f} exceeds "
                            f"PO price {po.unit_price:.4f} by {variance_pct:.2f}% "
                            f"(max {policy.price_variance_tolerance_pct}%)."
                        ),
                        line_index=line.line_index,
                    )
                )

        # GST rate match against PO
        if line.invoiced_gst_rate != po.gst_rate:
            flags.append(
                AuditFlag(
                    code="GST_RATE_MISMATCH",
                    severity=AuditSeverity.REVIEW,
                    message=(
                        f"Line {line.line_index} GST rate {line.invoiced_gst_rate}% "
                        f"differs from PO rate {po.gst_rate}%."
                    ),
                    line_index=line.line_index,
                )
            )

    computed_subtotal = _q2(computed_subtotal)
    computed_tax = _q2(computed_tax_line_sum)
    computed_total = _q2(computed_subtotal + computed_tax)

    # 5. Header vs Computed Arithmetic & Sub-Paise Rounding Checks
    subtotal_diff = abs(abs(header_subtotal) - computed_subtotal)
    if subtotal_diff > policy.tax_rounding_tolerance_inr:
        flags.append(
            AuditFlag(
                code="SUBTOTAL_MATH_MISMATCH",
                severity=AuditSeverity.REVIEW,
                message=(
                    f"Header subtotal {header_subtotal} differs from computed line sum "
                    f"{computed_subtotal} by {subtotal_diff}."
                ),
            )
        )

    tax_diff = abs(abs(header_tax) - computed_tax)
    if tax_diff > policy.tax_rounding_tolerance_inr:
        flags.append(
            AuditFlag(
                code="TAX_MATH_MISMATCH",
                severity=AuditSeverity.REVIEW,
                message=(
                    f"Header tax {header_tax} differs from computed tax {computed_tax} "
                    f"by {tax_diff} (tolerance {policy.tax_rounding_tolerance_inr})."
                ),
            )
        )
    elif tax_diff > Decimal(0):
        flags.append(
            AuditFlag(
                code="TAX_ROUNDING_TOLERANCE_APPLIED",
                severity=AuditSeverity.INFO,
                message=f"Tax rounding delta of INR {tax_diff} accepted within policy tolerance.",
            )
        )

    total_diff = abs(abs(header_total) - computed_total)
    if total_diff > policy.tax_rounding_tolerance_inr:
        flags.append(
            AuditFlag(
                code="GRAND_TOTAL_MATH_MISMATCH",
                severity=AuditSeverity.REVIEW,
                message=(
                    f"Header total {header_total} differs from computed total {computed_total} "
                    f"by {total_diff}."
                ),
            )
        )

    # 6. Credit Note Sign Handling & High-Value Threshold
    if invoice.doc_type == "CREDIT_NOTE":
        net_payable = -computed_total
        flags.append(
            AuditFlag(
                code="CREDIT_NOTE_REQUIRES_REVIEW",
                severity=AuditSeverity.REVIEW,
                message="Credit notes require human confirmation before adjusting vendor ledger.",
            )
        )
    else:
        net_payable = computed_total
        if computed_total > policy.auto_approve_max_amount:
            flags.append(
                AuditFlag(
                    code="HIGH_VALUE_THRESHOLD_EXCEEDED",
                    severity=AuditSeverity.REVIEW,
                    message=(
                        f"Invoice total {computed_total} exceeds auto-approve limit "
                        f"{policy.auto_approve_max_amount}."
                    ),
                )
            )

    # 7. Final Deterministic Decision
    if any(f.severity == AuditSeverity.HARD_REJECT for f in flags):
        decision = AuditDecision.AUTO_REJECT
    elif any(f.severity == AuditSeverity.REVIEW for f in flags):
        decision = AuditDecision.HUMAN_REVIEW
    else:
        decision = AuditDecision.AUTO_APPROVE

    return AuditResult(
        decision=decision,
        invoice_number_norm=inv_norm,
        computed_subtotal=computed_subtotal,
        computed_tax=computed_tax,
        computed_total=computed_total,
        net_payable=net_payable,
        flags=flags,
    )