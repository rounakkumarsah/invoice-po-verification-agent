from decimal import Decimal
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field

# --- 1. LLM Extraction Schemas (Shape only, NO arithmetic checks) ---


class ExtractedLineItem(BaseModel):
    description_raw: str = Field(..., min_length=1)
    qty: str = Field(..., description="Quantity exactly as printed on the invoice")
    uom: str = Field(..., min_length=1, description="Unit of measure, e.g. KG, PCS, CARTON")
    unit_price: str = Field(..., description="Unit price before tax as printed on invoice")
    gst_rate: str = Field(..., description="GST percentage as printed, e.g. '18' or '12.0'")
    hsn_code: str | None = None
    po_number_ref: str | None = None


class ExtractedInvoice(BaseModel):
    doc_type: Literal["INVOICE", "CREDIT_NOTE"] = "INVOICE"
    vendor_name: str = Field(..., min_length=1)
    vendor_gstin: str = Field(..., min_length=1)
    buyer_gstin: str = Field(..., min_length=1)
    place_of_supply_state: str = Field(
        ..., description="2-digit Indian GST state code, e.g. '27' for Maharashtra, '19' for WB"
    )
    invoice_number: str = Field(..., min_length=1)
    invoice_date: str = Field(..., description="ISO date YYYY-MM-DD")
    po_numbers: list[str] = Field(default_factory=list)
    subtotal: str = Field(..., description="Taxable subtotal before GST")
    cgst_amount: str = "0"
    sgst_amount: str = "0"
    igst_amount: str = "0"
    total_amount: str = Field(..., description="Grand total printed on invoice")
    line_items: list[ExtractedLineItem] = Field(..., min_length=1)


# --- 2. Deterministic Audit Domain Models ---


class AuditSeverity(StrEnum):
    INFO = "INFO"
    REVIEW = "REVIEW"
    HARD_REJECT = "HARD_REJECT"


class AuditDecision(StrEnum):
    AUTO_APPROVE = "AUTO_APPROVE"
    HUMAN_REVIEW = "HUMAN_REVIEW"
    AUTO_REJECT = "AUTO_REJECT"


class AuditFlag(BaseModel):
    code: str
    severity: AuditSeverity
    message: str
    line_index: int | None = None


class POContextLine(BaseModel):
    po_line_id: int
    po_no: str
    sku_id: int
    sku_code: str
    base_uom: str
    ordered_qty: Decimal
    grn_accepted_qty: Decimal
    already_billed_qty: Decimal
    unit_price: Decimal
    gst_rate: Decimal

    @property
    def billable_qty(self) -> Decimal:
        """3-way match cap: cannot bill more than accepted GRN minus already billed."""
        return min(self.ordered_qty, self.grn_accepted_qty) - self.already_billed_qty


class ResolvedInvoiceLine(BaseModel):
    line_index: int
    description_raw: str
    invoiced_qty: Decimal
    invoiced_uom: str
    invoiced_unit_price: Decimal
    invoiced_gst_rate: Decimal
    po_line: POContextLine | None = None
    uom_conversion_factor: Decimal | None = None
    resolution_method: Literal["EXACT_ALIAS", "TRGM", "VECTOR", "UNRESOLVED"] = "UNRESOLVED"


class AuditPolicy(BaseModel):
    auto_approve_max_amount: Decimal = Decimal("50000.00")
    tax_rounding_tolerance_inr: Decimal = Decimal("1.00")
    price_variance_tolerance_pct: Decimal = Decimal("2.00")


class AuditResult(BaseModel):
    decision: AuditDecision
    invoice_number_norm: str
    computed_subtotal: Decimal
    computed_tax: Decimal
    computed_total: Decimal
    net_payable: Decimal
    flags: list[AuditFlag] = Field(default_factory=list)