def _post_init_hook(env):
    """On install, mirror Connect credentials and numbers to sms_twilio for
    the companies whose SMS provider is already Twilio. The provider itself
    is a company choice and is left as it is."""
    env['connect.settings']._sync_credentials_to_companies()
    env['connect.twilio.outgoing_callerid']._sync_to_sms_twilio_numbers()
