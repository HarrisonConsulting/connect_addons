-- Neutralized clones must not send or accept relay posts. Preserve legacy
-- credentials/references for governed migration; no parameter values are read.
UPDATE connect_textable_number SET active = false;
-- Without a hash no relay post reaches the organization check, so a pending
-- verification echo is never held either.
UPDATE connect_textable_relay SET token_hash = NULL;
