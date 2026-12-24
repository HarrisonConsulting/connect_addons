{
    'name': 'Connect Texting Pages',
    'version': '19.0.1.0.0',
    'category': 'Website',
    'summary': 'Public texting terms, privacy clause and opt-in page that record consent with its evidence',
    'description': """
The public side of texting registration.

* /call-terms serves the published calling and recording terms. A company
  that names its own page for any of the three is sent there instead.
* /sms-terms and /sms-privacy serve the published program terms and privacy
  clause of the company, with the version number and the start of the SHA-256
  of the text shown.
* /sms-opt-in/<campaign> is the opt-in page of a texting campaign: a phone
  field, one unchecked consent box and the published opt-in disclosure beside
  it. A submission records a consent on each Textable number attached to the
  campaign, with the disclosure version and hash, the page address, the time,
  the visitor's address and browser.
* A building block places the published privacy clause on any page, and an
  optional footer adds links to the two pages.

No website page is created and the general terms and privacy pages are not
edited.
""",
    'author': 'Harrison Consulting, LLC',
    'website': 'https://www.harrison.consulting',
    'license': 'Other proprietary',
    'depends': ['website', 'google_recaptcha', 'connect_provisioning', 'connect_textable'],
    'data': [
        'views/templates.xml',
        'views/snippets.xml',
        'views/footer.xml',
        'views/res_config_settings_views.xml',
    ],
    'installable': True,
    'application': False,
    'auto_install': False,
}
