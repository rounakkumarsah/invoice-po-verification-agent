CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_trgm;

-- 1. Vendors & SKUs
CREATE TABLE vendor (
    id BIGSERIAL PRIMARY KEY,
    gstin VARCHAR(15) NOT NULL UNIQUE,
    name TEXT NOT NULL,
    state_code CHAR(2) NOT NULL
);

CREATE TABLE sku (
    id BIGSERIAL PRIMARY KEY,
    code VARCHAR(50) NOT NULL UNIQUE,
    hsn_code VARCHAR(10) NOT NULL,
    description TEXT NOT NULL,
    base_uom VARCHAR(20) NOT NULL,
    default_gst_rate NUMERIC(5, 2) NOT NULL,
    embedding vector(768)
);

CREATE INDEX idx_sku_description_trgm ON sku USING gin (description gin_trgm_ops);

CREATE TABLE sku_alias (
    vendor_id BIGINT NOT NULL REFERENCES vendor(id) ON DELETE CASCADE,
    alias_norm TEXT NOT NULL,
    sku_id BIGINT NOT NULL REFERENCES sku(id) ON DELETE CASCADE,
    uom_conversion_factor NUMERIC(12, 4) NOT NULL DEFAULT 1.0000,
    confirmed_by TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (vendor_id, alias_norm)
);

CREATE TABLE uom_conversion (
    vendor_id BIGINT NOT NULL REFERENCES vendor(id) ON DELETE CASCADE,
    sku_id BIGINT NOT NULL REFERENCES sku(id) ON DELETE CASCADE,
    from_uom VARCHAR(20) NOT NULL,
    to_uom VARCHAR(20) NOT NULL,
    factor NUMERIC(12, 4) NOT NULL CHECK (factor > 0),
    PRIMARY KEY (vendor_id, sku_id, from_uom, to_uom)
);

-- 2. Purchase Orders & Goods Receipt Notes (3-Way Matching)
CREATE TABLE po (
    id BIGSERIAL PRIMARY KEY,
    vendor_id BIGINT NOT NULL REFERENCES vendor(id),
    po_no VARCHAR(50) NOT NULL,
    buyer_gstin VARCHAR(15) NOT NULL,
    place_of_supply_state CHAR(2) NOT NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN', 'PARTIALLY_BILLED', 'CLOSED')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (vendor_id, po_no)
);

CREATE TABLE po_line (
    id BIGSERIAL PRIMARY KEY,
    po_id BIGINT NOT NULL REFERENCES po(id) ON DELETE CASCADE,
    sku_id BIGINT NOT NULL REFERENCES sku(id),
    ordered_qty NUMERIC(14, 3) NOT NULL CHECK (ordered_qty > 0),
    billed_qty NUMERIC(14, 3) NOT NULL DEFAULT 0.000 CHECK (billed_qty >= 0),
    unit_price NUMERIC(14, 4) NOT NULL CHECK (unit_price >= 0),
    gst_rate NUMERIC(5, 2) NOT NULL
);

CREATE TABLE grn_line (
    id BIGSERIAL PRIMARY KEY,
    po_line_id BIGINT NOT NULL REFERENCES po_line(id) ON DELETE CASCADE,
    grn_no VARCHAR(50) NOT NULL,
    accepted_qty NUMERIC(14, 3) NOT NULL CHECK (accepted_qty >= 0),
    received_on DATE NOT NULL
);

-- 3. Invoices & Audit Trail
CREATE TABLE invoice (
    id BIGSERIAL PRIMARY KEY,
    vendor_id BIGINT NOT NULL REFERENCES vendor(id),
    fy VARCHAR(10) NOT NULL,
    number_raw VARCHAR(64) NOT NULL,
    number_norm VARCHAR(64) NOT NULL,
    doc_type VARCHAR(20) NOT NULL DEFAULT 'INVOICE' CHECK (doc_type IN ('INVOICE', 'CREDIT_NOTE')),
    status VARCHAR(30) NOT NULL DEFAULT 'PROCESSING'
        CHECK (status IN ('PROCESSING', 'PENDING_REVIEW', 'APPROVED', 'REJECTED')),
    file_sha256 CHAR(64) NOT NULL,
    total_amount NUMERIC(14, 2) NOT NULL,
    thread_id TEXT NOT NULL UNIQUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Hard block exact case-insensitive duplicate per vendor + FY (matches GST e-invoice rule)
CREATE UNIQUE INDEX idx_invoice_exact_once
    ON invoice (vendor_id, fy, upper(number_raw))
    WHERE status <> 'REJECTED';

-- Fast lookup for punctuation-stripped near-duplicates (routed to Human Review)
CREATE INDEX idx_invoice_near_dup ON invoice (vendor_id, fy, number_norm);

CREATE TABLE invoice_line (
    id BIGSERIAL PRIMARY KEY,
    invoice_id BIGINT NOT NULL REFERENCES invoice(id) ON DELETE CASCADE,
    po_line_id BIGINT REFERENCES po_line(id),
    description_raw TEXT NOT NULL,
    qty NUMERIC(14, 3) NOT NULL,
    uom VARCHAR(20) NOT NULL,
    unit_price NUMERIC(14, 4) NOT NULL,
    gst_rate NUMERIC(5, 2) NOT NULL
);

-- 4. Policy Clauses (Vector-backed explanation retrieval) & Final Approvals
CREATE TABLE policy_clause (
    id BIGSERIAL PRIMARY KEY,
    version VARCHAR(20) NOT NULL,
    section VARCHAR(100) NOT NULL,
    body TEXT NOT NULL,
    embedding vector(768)
);

CREATE TABLE approval (
    invoice_id BIGINT PRIMARY KEY REFERENCES invoice(id),
    decision VARCHAR(20) NOT NULL CHECK (decision IN ('APPROVED', 'REJECTED')),
    actor TEXT NOT NULL,
    interrupt_id TEXT,
    evidence JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 5. LLM Response Cache (prevents re-spending Gemini free-tier quota during evals)
CREATE TABLE llm_cache (
    cache_key CHAR(64) PRIMARY KEY,
    model_id TEXT NOT NULL,
    response_json JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);