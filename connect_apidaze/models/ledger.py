from odoo import fields, models


class Channel(models.Model):
    _inherit = 'connect.channel'
    apidaze_intent_id = fields.Many2one('connect.apidaze.intent', readonly=True, index=True,
        help='Placed call this leg belongs to.')
    apidaze_inbound_id = fields.Many2one(
        'connect.apidaze.inbound', readonly=True, index=True,
        help='The incoming call this row records. Written only after the carrier confirmed the call.')
    apidaze_company_id = fields.Many2one(
        related='apidaze_intent_id.company_id', store=True, string='Placing company',
        help='Company whose APIdaze account placed the call.')


class Call(models.Model):
    _inherit = 'connect.call'
    apidaze_intent_id = fields.Many2one('connect.apidaze.intent', readonly=True, index=True,
        help='Placed call this call belongs to.')
    apidaze_inbound_id = fields.Many2one(
        'connect.apidaze.inbound', readonly=True, index=True,
        help='The incoming call this row records. Written only after the carrier confirmed the call.')
    apidaze_company_id = fields.Many2one(
        related='apidaze_intent_id.company_id', store=True, string='Placing company',
        help='Company whose APIdaze account placed the call.')
    apidaze_res_model = fields.Char(related='apidaze_intent_id.res_model', store=True)
    apidaze_res_id = fields.Integer(related='apidaze_intent_id.res_id', store=True)
    apidaze_clock_started = fields.Datetime(
        related='apidaze_intent_id.answered_at', string="Picked up (Connect's clock)",
        help="When Connect told the carrier to ring the other number, after your phone answered. "
             "This is Connect's clock, not the carrier's bill.")
    apidaze_clock_ended = fields.Datetime(
        related='apidaze_intent_id.ended_at', string="Ended (Connect's clock)",
        help="When Connect first saw the call had ended. It can be up to a few minutes after the "
             "call really ended, so the duration is Connect's clock, not the carrier's bill.")
    apidaze_ending = fields.Selection(
        related='apidaze_intent_id.ending', string='How Connect knows it ended',
        help='Whether the carrier confirmed the call is gone, or Connect closed it without an answer.')
    apidaze_untrusted_ending = fields.Char(
        related='apidaze_intent_id.untrusted_ending', string='What the script fetch said (unchecked)',
        help='What a script fetch said about how the call ended. Anyone holding the script address '
             'could send it, so nothing relies on it.')

    def _widget_tool_claim(self):
        """A row with an intent was on that intent's line.

        An intent written before intents recorded their line answers through its
        application, whose tool cannot change once it has intents.
        """
        self.ensure_one()
        intent = self.sudo().apidaze_intent_id
        if not intent:
            return super()._widget_tool_claim()
        return (intent.tool_id or intent.config_id.tool_id).with_env(self.env)
