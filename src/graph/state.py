from typing import Any, Literal, TypedDict


class InvoiceGraphState(TypedDict, total=False):
    thread_id: str
    raw_invoice_text: str
    file_sha256: str
    extracted_invoice: dict[str, Any]
    vendor_id: int | None
    fy: str
    resolved_lines: list[dict[str, Any]]
    audit_result: dict[str, Any]
    policy_clauses: list[dict[str, Any]]
    human_decision: dict[str, Any] | None
    final_status: Literal["APPROVED", "REJECTED"]
    invoice_db_id: int | None