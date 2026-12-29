from odoo.tests import HttpCase, tagged

from .common_voicemail_copy import VoicemailCopyMixin


@tagged('post_install', '-at_install')
class TestVoicemailCopyInOdoo(VoicemailCopyMixin, HttpCase):
    """Voicemails kept as Odoo files."""
