def wake_cron(env, xmlid, at=None):
    """Run the cron XMLID once this transaction commits, or at AT (a datetime or a list of them)."""
    cron = env.ref(xmlid, raise_if_not_found=False)
    if cron:
        cron.sudo()._trigger(at)
