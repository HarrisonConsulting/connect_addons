"""Credential parameter names and rejection of unresolved credential values."""
API_KEY = 'api_key'
SECRET = 'secret'


def parameter_key(customer_identity, name):
    # These two suffixes are the ones Vault's shipped patterns recognize.
    if name not in (API_KEY, SECRET):
        raise ValueError('Unknown credential')
    return 'connect.apidaze.%s.%s' % (customer_identity, name)


def credential(value):
    # Never send a custody URI (including transparent encrypted/base64 forms).
    if (not isinstance(value, str) or not value or len(value) > 4096
            or ':' in value or any(ord(c) < 33 or ord(c) == 127 for c in value)):
        raise ValueError('Credential unavailable')
    return value

# The company that sells the customer this phone service, and its web address. Not secrets.
PROVIDER_NAME = 'connect_apidaze.provider_name'
PROVIDER_URL = 'connect_apidaze.provider_url'
