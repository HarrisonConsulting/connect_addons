import logging

from odoo import api, models

logger = logging.getLogger(__name__)


class IrModelData(models.Model):
    _inherit = 'ir.model.data'

    @api.model
    def _process_end_unlink_record(self, record):
        """Never delete a customized FreeSWITCH template at the end of an update.

        When a template's xmlid is no longer loaded, Odoo deletes the record.
        For a customized one that would destroy the customer's text, so keep
        it and stop later updates from retrying. Uninstall still removes it.
        Nothing here may raise: it runs in the unattended module update.
        """
        try:
            if (record._name == 'connect.freeswitch.template'
                    and record.exists() and record.is_customized):
                logger.warning(
                    "Keeping customized FreeSWITCH template '%s' at end of "
                    "update: its xmlid is no longer loaded.", record.key)
                with self.env.cr.savepoint():
                    self.env['ir.model.data'].sudo().search([
                        ('model', '=', record._name), ('res_id', '=', record.id),
                    ]).write({'noupdate': True})
                return
        except Exception:
            logger.exception("Could not guard FreeSWITCH template at end of update")
            return
        return super()._process_end_unlink_record(record)
