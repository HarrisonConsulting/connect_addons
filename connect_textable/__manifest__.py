{
    'name': 'Connect Textable',
    'version': '19.0.1.4.0',
    'category': 'Phone',
    'summary': 'Send and receive SMS through a Textable tenant',
    'description': """
SMS carrier for Connect through a white-label Textable tenant run by your
provider, named with its website in Textable Settings.

* Sends with POST /api/send using the token of the Textable user that holds
  the sender number, behind a local gate (assigned sender, approved 10DLC
  campaign, NANP destination, phone blacklist, per-number and per-recipient
  caps) and a send intent committed before the request.
* Records what is actually known: accepted is "sent, delivery unconfirmed",
  and an ambiguous outcome is never sent again.
* Receives inbound messages and outbound echoes on a per-user relay webhook
  guarded by a path token per Textable user, kept only as a hash.
* Is a company's Odoo SMS provider ("Send via Connect"): chatter, marketing
  and automated texts go through the same gate and the same send intent.
* Keeps the SMS compliance policy the gate consults: text consents on the
  contact consent record that STOP revokes and START re-grants, marketing only with consent and outside
  the recipient's quiet hours, each category within the number's 10DLC use
  case, per-number HELP and STOP replies (off by default), and a record of
  every refusal.
* Serves the provisioning requests of Connect as the provider of record's
  adapter: it lands and assigns the numbers an operator records, records the
  page, disclosure text and visit behind a consent given on a web form, and
  shows a registered campaign's state and HELP and STOP texts on its numbers
  without letting anyone edit them there.
""",
    'author': 'Harrison Consulting, LLC',
    'website': 'https://www.harrison.consulting',
    'license': 'Other proprietary',
    'depends': ['connect', 'sms_twilio', 'phone_validation'],
    'data': [
        'security/ir.model.access.csv',
        'security/record_rules.xml',
        'data/contact_egress_gate.xml',
        'wizard/onboarding_views.xml',
        'wizard/test_message_views.xml',
        'views/settings_views.xml',
        'views/number_views.xml',
        'views/send_views.xml',
        'views/message_views.xml',
        'views/compliance_views.xml',
        'views/menu.xml',
    ],
    'assets': {
        'web.assets_tests': ['connect_textable/static/tests/tours/onboarding_tour.js'],
    },
    'installable': True,
    'application': False,
    'auto_install': False,
}
