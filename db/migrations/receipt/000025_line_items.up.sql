-- Line items (receipt data-model design, section 5; ADR-0011). A receipt's
-- items are written and replaced as a set, in the receipt's transaction.
ALTER TABLE receipt.receipts
    ADD COLUMN IF NOT EXISTS line_items_state TEXT,
    ADD CONSTRAINT ck_receipts_line_items_state
        CHECK (line_items_state IN ('none', 'complete', 'incomplete'));

CREATE TABLE IF NOT EXISTS receipt.line_items (
    id           UUID NOT NULL DEFAULT uuidv7(),
    receipt_id   UUID NOT NULL,
    position     SMALLINT NOT NULL,
    description  TEXT NOT NULL,
    quantity     NUMERIC(12,3),
    unit_price   NUMERIC(14,4),
    line_total   NUMERIC(12,2),
    sku          TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT pk_line_items PRIMARY KEY (id),
    CONSTRAINT fk_line_items_receipt FOREIGN KEY (receipt_id)
        REFERENCES receipt.receipts (id) ON DELETE CASCADE,
    CONSTRAINT uq_line_items_receipt_position UNIQUE (receipt_id, position),
    CONSTRAINT ck_line_items_position_positive CHECK (position > 0),
    CONSTRAINT ck_line_items_description_not_blank
        CHECK (btrim(description) <> ''),
    CONSTRAINT ck_line_items_quantity_positive CHECK (quantity > 0),
    -- The B-tree index refuses a value of more than about 2,700 bytes.
    CONSTRAINT ck_line_items_sku_length
        CHECK (char_length(sku) BETWEEN 1 AND 100)
);

CREATE INDEX IF NOT EXISTS idx_line_items_sku ON receipt.line_items (sku);
CREATE INDEX IF NOT EXISTS idx_line_items_description
    ON receipt.line_items USING gin (description gin_trgm_ops);

-- _all: full DDL access (runs migrations)
GRANT ALL PRIVILEGES ON receipt.line_items TO receipt_index_dev_all;

-- _write: insert a set, and delete the set it replaces. DELETE is new here:
-- receipts is the only other table this login can delete from. No UPDATE: a
-- set is replaced, never edited.
GRANT SELECT, DELETE ON receipt.line_items TO receipt_index_dev_write;
GRANT INSERT (receipt_id, position, description, quantity, unit_price,
              line_total, sku)
    ON receipt.line_items TO receipt_index_dev_write;
GRANT INSERT (line_items_state), UPDATE (line_items_state)
    ON receipt.receipts TO receipt_index_dev_write;

-- _read: the nightly backup and the MCP server.
GRANT SELECT ON receipt.line_items TO receipt_index_dev_read;
