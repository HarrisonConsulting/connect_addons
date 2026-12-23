"""Fill the new stored company, reporting and country columns in SQL.

The ORM computes a new stored field for every existing row, one record at a
time, which on a large call history holds the upgrade for a long while. Each
column is created here and filled with the value its compute gives, so the
registry finds it present and leaves it alone. Only NULL rows are filled, so a
second run changes nothing. The end script checks a sample against the ORM.
"""

COLUMNS = (
    ('connect_call', 'routing_company_id', 'int4'),
    ('connect_call', 'company_id', 'int4'),
    ('connect_call', 'average_seconds', 'float8'),
    ('connect_call', 'contact_country', 'int4'),
    ('connect_call', 'is_call_attempt', 'bool'),
    ('connect_call', 'handled_call', 'bool'),
    ('connect_channel', 'company_id', 'int4'),
    ('connect_recording', 'company_id', 'int4'),
)

FILLS = (
    """
    UPDATE connect_call c
       SET company_id = COALESCE(c.routing_company_id, p.company_id, cu.company_id, au.company_id)
      FROM connect_call c2
      LEFT JOIN res_partner p ON p.id = c2.partner
      LEFT JOIN res_users cu ON cu.id = c2.caller_user
      LEFT JOIN res_users au ON au.id = c2.answered_user
     WHERE c2.id = c.id AND c.company_id IS NULL
    """,
    """
    UPDATE connect_call SET average_seconds = COALESCE(duration, 0)
     WHERE average_seconds IS NULL
    """,
    """
    UPDATE connect_call c SET contact_country = p.country_id
      FROM res_partner p
     WHERE p.id = c.partner AND c.contact_country IS NULL AND p.country_id IS NOT NULL
    """,
    """
    UPDATE connect_call SET is_call_attempt = parent_call IS NOT NULL
     WHERE is_call_attempt IS NULL
    """,
    """
    UPDATE connect_call
       SET handled_call = answered_user IS NOT NULL
                          OR (COALESCE(direction = 'outgoing' AND status = 'completed', FALSE))
     WHERE handled_call IS NULL
    """,
    """
    UPDATE connect_channel l
       SET company_id = COALESCE(c.company_id, p.company_id, cu.company_id, du.company_id)
      FROM connect_channel l2
      LEFT JOIN connect_call c ON c.id = l2.call
      LEFT JOIN res_partner p ON p.id = l2.partner
      LEFT JOIN res_users cu ON cu.id = l2.caller_user
      LEFT JOIN res_users du ON du.id = l2.called_user
     WHERE l2.id = l.id AND l.company_id IS NULL
    """,
    """
    UPDATE connect_recording r
       SET company_id = COALESCE(c.company_id, l.company_id, p.company_id, du.company_id)
      FROM connect_recording r2
      LEFT JOIN connect_call c ON c.id = r2.call
      LEFT JOIN connect_channel l ON l.id = r2.channel
      LEFT JOIN res_partner p ON p.id = r2.partner
      LEFT JOIN res_users du ON du.id = r2.called_user
     WHERE r2.id = r.id AND r.company_id IS NULL
    """,
)


def migrate(cr, version):
    if not version:
        return
    for table, column, kind in COLUMNS:
        cr.execute(f'ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {kind}')
    for statement in FILLS:
        cr.execute(statement)
