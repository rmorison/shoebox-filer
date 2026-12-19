-- Lossy: drops every stored item and state. The extraction history keeps
-- what each run read, but rolling forward doesn't put it back.
DROP TABLE IF EXISTS receipt.line_items;

-- Dropping the column also drops its constraint and column grants.
ALTER TABLE receipt.receipts DROP COLUMN IF EXISTS line_items_state;
