import asyncio
import sys

import psycopg
from psycopg.rows import dict_row

from src.config import settings
from src.services.llm import MockTextEmbedder
from src.services.retriever import format_pgvector, normalize_alias


async def seed_database(conn: psycopg.AsyncConnection) -> None:
    embedder = MockTextEmbedder()

    # 1. Vendors
    await conn.execute(
        """
        INSERT INTO vendor (gstin, name, state_code)
        VALUES
            ('27AABCU9603R1ZM', 'Apex Metals Pvt Ltd', '27'),
            ('19AAACP1234F1Z2', 'Bengal Industrial Packaging', '19')
        ON CONFLICT (gstin) DO NOTHING
        """
    )

    cur = await conn.execute("SELECT id FROM vendor WHERE gstin = '27AABCU9603R1ZM'")
    apex_id = (await cur.fetchone())["id"]

    # 2. SKUs with embeddings
    skus = [
        ("RAW-STEEL-10MM", "7214", "Mild Steel Rods 10mm Industrial Grade", "KG", 18.00),
        ("LUBE-HYD-68", "2710", "Hydraulic Lubricant Oil Grade 68", "LITER", 18.00),
        ("BOLT-M12-SS", "7318", "Stainless Steel Hex Bolt M12 Fastener", "PCS", 18.00),
    ]
    sku_ids: dict[str, int] = {}
    for code, hsn, desc, uom, gst in skus:
        vec = format_pgvector(await embedder.embed(desc))
        cur = await conn.execute(
            """
            INSERT INTO sku (code, hsn_code, description, base_uom, default_gst_rate, embedding)
            VALUES (%s, %s, %s, %s, %s, %s::vector)
            ON CONFLICT (code) DO UPDATE SET embedding = EXCLUDED.embedding
            RETURNING id
            """,
            (code, hsn, desc, uom, gst, vec),
        )
        sku_ids[code] = (await cur.fetchone())["id"]

    # 3. Confirmed Alias & UoM Conversion (1 DRUM = 20 LITER for Hydraulic Oil)
    await conn.execute(
        """
        INSERT INTO sku_alias (vendor_id, alias_norm, sku_id, uom_conversion_factor, confirmed_by)
        VALUES (%s, %s, %s, 1.0000, 'seed_admin')
        ON CONFLICT (vendor_id, alias_norm) DO NOTHING
        """,
        (apex_id, normalize_alias("MS Rebar 10mm Apex Spec"), sku_ids["RAW-STEEL-10MM"]),
    )
    await conn.execute(
        """
        INSERT INTO uom_conversion (vendor_id, sku_id, from_uom, to_uom, factor)
        VALUES (%s, %s, 'DRUM', 'LITER', 20.0000)
        ON CONFLICT (vendor_id, sku_id, from_uom, to_uom) DO NOTHING
        """,
        (apex_id, sku_ids["LUBE-HYD-68"]),
    )

    # 4. PO + PO Lines + GRN (3-way match data)
    cur = await conn.execute(
        """
        INSERT INTO po (vendor_id, po_no, buyer_gstin, place_of_supply_state, status)
        VALUES (%s, 'PO-2026-1001', '27AAACR5055K1Z5', '27', 'OPEN')
        ON CONFLICT (vendor_id, po_no) DO UPDATE SET status = EXCLUDED.status
        RETURNING id
        """,
        (apex_id,),
    )
    po_id = (await cur.fetchone())["id"]

    # Clear existing lines for idempotent re-seeding
    await conn.execute("DELETE FROM po_line WHERE po_id = %s", (po_id,))

    cur = await conn.execute(
        """
        INSERT INTO po_line (po_id, sku_id, ordered_qty, billed_qty, unit_price, gst_rate)
        VALUES
            (%s, %s, 100.000, 0.000, 100.0000, 18.00),
            (%s, %s, 100.000, 0.000, 200.0000, 18.00)
        RETURNING id, sku_id
        """,
        (po_id, sku_ids["RAW-STEEL-10MM"], po_id, sku_ids["LUBE-HYD-68"]),
    )
    po_lines = await cur.fetchall()
    po_line_map = {r["sku_id"]: r["id"] for r in po_lines}

    # GRN: 100 KG steel accepted, 100 LITER hydraulic oil accepted
    await conn.execute(
        """
        INSERT INTO grn_line (po_line_id, grn_no, accepted_qty, received_on)
        VALUES
            (%s, 'GRN-9001', 100.000, '2026-12-18'),
            (%s, 'GRN-9002', 100.000, '2026-12-19')
        """,
        (po_line_map[sku_ids["RAW-STEEL-10MM"]], po_line_map[sku_ids["LUBE-HYD-68"]]),
    )

    # 5. Approval Policy Clauses
    clauses = [
        (
            "v1",
            "3-Way Match & GRN Cap",
            "Invoices must never be auto-approved if billed quantity exceeds accepted GRN quantity.",
        ),
        (
            "v1",
            "Price Variance Tolerance",
            "Upward unit price variance above 2% requires Finance Manager human approval.",
        ),
    ]
    await conn.execute("DELETE FROM policy_clause WHERE version = 'v1'")
    for ver, sec, body in clauses:
        vec = format_pgvector(await embedder.embed(f"{sec}: {body}"))
        await conn.execute(
            """
            INSERT INTO policy_clause (version, section, body, embedding)
            VALUES (%s, %s, %s, %s::vector)
            """,
            (ver, sec, body, vec),
        )


async def main() -> None:
    async with await psycopg.AsyncConnection.connect(
        settings.direct_database_url, autocommit=True, row_factory=dict_row
    ) as conn:
        await seed_database(conn)
    print("Database seeded successfully.")


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(main())