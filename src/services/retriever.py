import re
from decimal import Decimal

from psycopg import AsyncConnection

from src.models.schemas import ExtractedInvoice, POContextLine, ResolvedInvoiceLine
from src.services.llm import TextEmbedder
from src.services.math_engine import normalize_invoice_number, parse_decimal

TRGM_THRESHOLD = 0.35
VECTOR_COSINE_THRESHOLD = 0.72


def normalize_alias(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", text.lower())).strip()


def format_pgvector(vec: list[float]) -> str:
    return "[" + ",".join(f"{x:.6f}" for x in vec) + "]"


def derive_indian_fy(iso_date: str) -> str:
    """Derives Indian financial year (Apr-Mar), e.g. '2026-12-20' -> 'FY26-27'."""
    parts = iso_date.strip().split("-")
    year = int(parts[0])
    month = int(parts[1])
    start_year = year if month >= 4 else year - 1
    end_short = (start_year + 1) % 100
    return f"FY{start_year % 100:02d}-{end_short:02d}"


async def fetch_vendor_by_gstin(conn: AsyncConnection, gstin: str) -> dict | None:
    cur = await conn.execute(
        "SELECT id, gstin, name, state_code FROM vendor WHERE upper(gstin) = upper(%s)",
        (gstin.strip(),),
    )
    return await cur.fetchone()


async def check_duplicates(
    conn: AsyncConnection, vendor_id: int, fy: str, invoice_number_raw: str
) -> tuple[bool, bool]:
    """
    Returns (is_exact_duplicate, is_near_duplicate).
    Exact match (case-insensitive) -> hard reject.
    Punctuation-stripped match (e.g. INV-001 vs INV/001) -> human review.
    """
    cur = await conn.execute(
        """
        SELECT 1 FROM invoice
        WHERE vendor_id = %s AND fy = %s AND upper(number_raw) = upper(%s)
          AND status <> 'REJECTED'
        LIMIT 1
        """,
        (vendor_id, fy, invoice_number_raw.strip()),
    )
    if await cur.fetchone() is not None:
        return True, False

    norm = normalize_invoice_number(invoice_number_raw)
    cur = await conn.execute(
        """
        SELECT 1 FROM invoice
        WHERE vendor_id = %s AND fy = %s AND number_norm = %s
          AND status <> 'REJECTED'
        LIMIT 1
        """,
        (vendor_id, fy, norm),
    )
    if await cur.fetchone() is not None:
        return False, True

    return False, False


async def fetch_po_context_lines(
    conn: AsyncConnection, vendor_id: int, po_numbers: list[str]
) -> list[POContextLine]:
    if not po_numbers:
        return []
    cur = await conn.execute(
        """
        SELECT
            pl.id AS po_line_id,
            p.po_no,
            s.id AS sku_id,
            s.code AS sku_code,
            s.base_uom,
            pl.ordered_qty,
            COALESCE(SUM(g.accepted_qty), 0) AS grn_accepted_qty,
            pl.billed_qty AS already_billed_qty,
            pl.unit_price,
            pl.gst_rate
        FROM po p
        JOIN po_line pl ON pl.po_id = p.id
        JOIN sku s ON s.id = pl.sku_id
        LEFT JOIN grn_line g ON g.po_line_id = pl.id
        WHERE p.vendor_id = %s AND p.po_no = ANY(%s)
        GROUP BY pl.id, p.po_no, s.id, s.code, s.base_uom
        """,
        (vendor_id, po_numbers),
    )
    rows = await cur.fetchall()
    return [POContextLine.model_validate(r) for r in rows]


async def _lookup_uom_factor(
    conn: AsyncConnection, vendor_id: int, sku_id: int, from_uom: str, to_uom: str
) -> Decimal | None:
    if from_uom.strip().upper() == to_uom.strip().upper():
        return Decimal(1)
    cur = await conn.execute(
        """
        SELECT factor FROM uom_conversion
        WHERE vendor_id = %s AND sku_id = %s
          AND upper(from_uom) = upper(%s) AND upper(to_uom) = upper(%s)
        LIMIT 1
        """,
        (vendor_id, sku_id, from_uom.strip(), to_uom.strip()),
    )
    row = await cur.fetchone()
    return Decimal(str(row["factor"])) if row is not None else None


async def resolve_invoice_lines(
    conn: AsyncConnection,
    vendor_id: int,
    invoice: ExtractedInvoice,
    embedder: TextEmbedder,
) -> list[ResolvedInvoiceLine]:
    """
    Hybrid SKU resolution order:
      1. Confirmed vendor sku_alias (deterministic SQL)
      2. pg_trgm trigram similarity on candidate PO SKUs (deterministic SQL)
      3. pgvector cosine similarity on candidate PO SKUs (semantic fallback)
      4. UNRESOLVED -> routed to Human Review
    """
    all_po_nos = list({*invoice.po_numbers, *(li.po_number_ref for li in invoice.line_items if li.po_number_ref)})
    po_lines = await fetch_po_context_lines(conn, vendor_id, all_po_nos)
    po_by_sku: dict[int, POContextLine] = {pl.sku_id: pl for pl in po_lines}
    candidate_sku_ids = list(po_by_sku.keys())

    resolved: list[ResolvedInvoiceLine] = []

    for idx, item in enumerate(invoice.line_items):
        qty = parse_decimal(item.qty, f"line[{idx}].qty")
        unit_price = parse_decimal(item.unit_price, f"line[{idx}].unit_price")
        gst_rate = parse_decimal(item.gst_rate, f"line[{idx}].gst_rate")

        matched_po_line: POContextLine | None = None
        uom_factor: Decimal | None = None
        method = "UNRESOLVED"

        if candidate_sku_ids:
            alias_key = normalize_alias(item.description_raw)

            # 1. Confirmed Alias Lookup
            cur = await conn.execute(
                """
                SELECT sku_id, uom_conversion_factor
                FROM sku_alias
                WHERE vendor_id = %s AND alias_norm = %s AND sku_id = ANY(%s)
                LIMIT 1
                """,
                (vendor_id, alias_key, candidate_sku_ids),
            )
            row = await cur.fetchone()
            if row is not None:
                matched_po_line = po_by_sku[row["sku_id"]]
                method = "EXACT_ALIAS"
                alias_factor = Decimal(str(row["uom_conversion_factor"]))
                uom_factor = alias_factor if alias_factor != Decimal(1) else None

            # 2. pg_trgm Fuzzy SQL Lookup
            if matched_po_line is None:
                cur = await conn.execute(
                    """
                    SELECT id AS sku_id, similarity(description, %s) AS sim
                    FROM sku
                    WHERE id = ANY(%s) AND similarity(description, %s) >= %s
                    ORDER BY sim DESC
                    LIMIT 1
                    """,
                    (item.description_raw, candidate_sku_ids, item.description_raw, TRGM_THRESHOLD),
                )
                row = await cur.fetchone()
                if row is not None:
                    matched_po_line = po_by_sku[row["sku_id"]]
                    method = "TRGM"

            # 3. pgvector Semantic Fallback
            if matched_po_line is None:
                q_vec = format_pgvector(await embedder.embed(item.description_raw))
                cur = await conn.execute(
                    """
                    SELECT id AS sku_id, 1 - (embedding <=> %s::vector) AS cos_sim
                    FROM sku
                    WHERE id = ANY(%s) AND embedding IS NOT NULL
                      AND 1 - (embedding <=> %s::vector) >= %s
                    ORDER BY embedding <=> %s::vector
                    LIMIT 1
                    """,
                    (q_vec, candidate_sku_ids, q_vec, VECTOR_COSINE_THRESHOLD, q_vec),
                )
                row = await cur.fetchone()
                if row is not None:
                    matched_po_line = po_by_sku[row["sku_id"]]
                    method = "VECTOR"

            # Resolve UoM conversion factor if units differ
            if matched_po_line is not None and uom_factor is None:
                uom_factor = await _lookup_uom_factor(
                    conn, vendor_id, matched_po_line.sku_id, item.uom, matched_po_line.base_uom
                )

        resolved.append(
            ResolvedInvoiceLine(
                line_index=idx,
                description_raw=item.description_raw,
                invoiced_qty=qty,
                invoiced_uom=item.uom,
                invoiced_unit_price=unit_price,
                invoiced_gst_rate=gst_rate,
                po_line=matched_po_line,
                uom_conversion_factor=uom_factor,
                resolution_method=method,
            )
        )

    return resolved


async def retrieve_policy_clauses(
    conn: AsyncConnection, query_text: str, embedder: TextEmbedder, top_k: int = 2
) -> list[dict]:
    """Retrieves relevant policy clauses for human-readable exception explanations only."""
    q_vec = format_pgvector(await embedder.embed(query_text))
    cur = await conn.execute(
        """
        SELECT section, body, 1 - (embedding <=> %s::vector) AS similarity
        FROM policy_clause
        WHERE embedding IS NOT NULL
        ORDER BY embedding <=> %s::vector
        LIMIT %s
        """,
        (q_vec, q_vec, top_k),
    )
    return await cur.fetchall()