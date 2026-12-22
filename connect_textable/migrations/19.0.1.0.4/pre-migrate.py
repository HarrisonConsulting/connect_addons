"""Protect retired columns before registry cleanup; never read credential values.

This is schema preservation only. Shared migration owns the retained data and
must explicitly reconcile/remove it after governed custody verification.
"""
LEGACY_COLUMNS = ('account_uid', 'api_key', 'display_account_uid', 'display_api_key',
                  'credential_ref', 'vault_owner_uuid')


def migrate(cr, version):
    cr.execute("SELECT column_name FROM information_schema.columns "
               "WHERE table_schema = current_schema() "
               "AND table_name = 'connect_textable_number'")
    columns = {row[0] for row in cr.fetchall()}
    for column in LEGACY_COLUMNS:
        retained = 'connect_legacy_' + column
        if column not in columns:
            continue
        if retained in columns:
            # Never guess which copy is authoritative, even if one is empty.
            raise RuntimeError('Textable upgrade blocked: conflicting legacy columns; data preserved.')
        # Identifiers come only from the fixed list above. No value is selected,
        # copied, deleted, logged or passed to the configuration API.
        cr.execute('ALTER TABLE connect_textable_number RENAME COLUMN ' + column + ' TO ' + retained)
