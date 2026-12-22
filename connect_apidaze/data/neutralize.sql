UPDATE connect_apidaze_config SET enabled = false, callback_ready = false, callback_hash = NULL;
UPDATE connect_apidaze_endpoint SET approved = false;
UPDATE connect_apidaze_intent SET stop = true, consumed = true;

-- A copy must never ask the carrier about, or end, the calls of the database it came from.
UPDATE ir_cron
   SET active = false
 WHERE id IN (
    SELECT res_id FROM ir_model_data
     WHERE module = 'connect_apidaze'
       AND model = 'ir.cron'
 );

-- Blank every credential, the retired .api_secret rows included. The row stays
-- empty for the holder to re-enter; an enforced Vault binding is not stopped by this.
UPDATE ir_config_parameter SET value = '' WHERE key LIKE 'connect.apidaze.%';

-- Neutralization can run before the module update on a copied database. An old
-- schema still has the retired api_key column, NOT NULL and UNIQUE on the oldest,
-- and the oldest has no application_hash.
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
         WHERE table_schema = current_schema()
           AND table_name = 'connect_apidaze_config'
           AND column_name = 'api_key'
    ) THEN
        UPDATE connect_apidaze_config SET api_key = 'neutralized-' || id WHERE api_key IS NOT NULL;
    END IF;
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
         WHERE table_schema = current_schema()
           AND table_name = 'connect_apidaze_config'
           AND column_name = 'application_hash'
    ) THEN
        UPDATE connect_apidaze_config SET application_hash = NULL;
    END IF;
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
         WHERE table_schema = current_schema()
           AND table_name = 'connect_apidaze_config'
           AND column_name = 'dial_enabled'
    ) THEN
        UPDATE connect_apidaze_config SET dial_enabled = false;
    END IF;
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
         WHERE table_schema = current_schema()
           AND table_name = 'connect_apidaze_config'
           AND column_name = 'script_readback_hash'
    ) THEN
        UPDATE connect_apidaze_config SET script_readback_hash = NULL;
    END IF;
END
$$;

-- A copy never asks the carrier about a call the original placed, so every copied open call is
-- closed here.
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
         WHERE table_schema = current_schema()
           AND table_name = 'connect_apidaze_intent'
           AND column_name = 'ledger_done'
    ) THEN
        UPDATE connect_apidaze_intent SET state = 'completed', ledger_done = true
         WHERE state != 'completed';
    END IF;
END
$$;
