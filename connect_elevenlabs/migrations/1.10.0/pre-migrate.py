"""Numbers registered with the voice agent provider let it place calls from
our Twilio account outside Odoo. The registration model is removed; this lists
any numbers still registered on the main company's contact, so an administrator
can unregister them in the provider's console. Nothing calls the provider here.
"""
import logging

from markupsafe import Markup, escape

from odoo import SUPERUSER_ID, api

logger = logging.getLogger(__name__)

TABLE = 'connect_elevenlabs_phone_registration'


def _registered(cr):
    cr.execute("SELECT to_regclass(%s)", [TABLE])
    if not cr.fetchone()[0]:
        return []
    cr.execute(
        "SELECT name, phone_number, elevenlabs_phone_id FROM " + TABLE +
        " WHERE elevenlabs_phone_id IS NOT NULL ORDER BY id")
    return cr.fetchall()


def migrate(cr, version):
    rows = _registered(cr)
    if not rows:
        return
    env = api.Environment(cr, SUPERUSER_ID, {})
    company = env.ref('base.main_company', raise_if_not_found=False) or env['res.company'].search([], limit=1)
    items = Markup('').join(
        Markup('<li>%s %s (provider id %s)</li>') % (escape(name or ''), escape(number or ''), escape(pid))
        for name, number, pid in rows)
    body = Markup(
        '<p>Connect no longer registers numbers with the voice agent provider, so AI calls '
        'are placed only through Odoo, behind consent, calling hours and the disclosure. '
        'These numbers are still registered with the provider. Unregister them in its console:</p>'
        '<ul>%s</ul>') % items
    company.partner_id.message_post(body=body, message_type='comment', subtype_xmlid='mail.mt_note')
    logger.warning('%s numbers are still registered with the voice agent provider; listed on %s.',
                   len(rows), company.partner_id.display_name)
