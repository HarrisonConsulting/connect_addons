"""Give texts and conversations the contact they were recorded without.

Texts sent from a contact's record kept no contact when their number was
shared, and the conversations that grew from them kept none either.
"""

import logging

logger = logging.getLogger(__name__)


def backfill_contacts(cr):
    """Fill the contact of texts sent from a contact's record, then of the
    conversations whose texts all name one contact. Each step fills only
    what is empty, so a second run changes nothing."""
    cr.execute("""
        UPDATE connect_message msg
           SET partner = msg.res_id
          FROM res_partner contact
         WHERE msg.res_model = 'res.partner'
           AND msg.partner IS NULL
           AND contact.id = msg.res_id
    """)
    texts = cr.rowcount
    cr.execute("""
        UPDATE connect_conversation conv
           SET partner_id = named.partner,
               name = COALESCE(NULLIF(contact.name, ''), conv.name)
          FROM (
                SELECT conversation_id, MIN(partner) AS partner
                  FROM connect_message
                 WHERE conversation_id IS NOT NULL AND partner IS NOT NULL
                 GROUP BY conversation_id
                HAVING COUNT(DISTINCT partner) = 1
               ) named
          JOIN res_partner contact ON contact.id = named.partner
         WHERE conv.id = named.conversation_id
           AND conv.partner_id IS NULL
    """)
    conversations = cr.rowcount
    return texts, conversations


def migrate(cr, version):
    texts, conversations = backfill_contacts(cr)
    logger.info(
        'Contacts filled: %s texts, %s conversations', texts, conversations)
