-- =============================================================================
-- Grimnir — Migration 010: a label can't have a negative number of occupants
-- =============================================================================
-- Freki used to store whatever count it was sent. A negative one means nothing,
-- so it becomes 0 here. Left alone, it would block every later change to its
-- label, and any rename of the label's room (#108).
-- =============================================================================

UPDATE labels SET occupants = 0 WHERE occupants < 0;

ALTER TABLE labels DROP CONSTRAINT IF EXISTS labels_occupants_not_negative;
ALTER TABLE labels
    ADD CONSTRAINT labels_occupants_not_negative CHECK (occupants >= 0);
