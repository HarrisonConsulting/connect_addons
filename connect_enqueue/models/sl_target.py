# -*- coding: utf-8 -*-
"""connect.sl.target — per-queue Service Level target.

A target declares: "answer N% of tasks within X (seconds|minutes|hours)".
The :class:`connect.sl.alert` cron compares 15-min rolling attainment
against ``alert_pct``; when attainment dips below the alert threshold an
alert row is opened, and cleared automatically when attainment recovers.

Multiple targets per queue are supported — one per task_channel
(voice/chat/sms/email) and an 'all' aggregate.
"""

import logging

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

_logger = logging.getLogger(__name__)


class ConnectSlTarget(models.Model):
    _name = 'connect.sl.target'
    _description = 'Service Level Target'
    _rec_name = 'name'
    _order = 'queue_id, task_channel, id'

    name = fields.Char(
        compute='_compute_name',
        store=True,
        index=True,
        readonly=True,
    )
    queue_id = fields.Many2one(
        'connect.queue', required=True, ondelete='cascade', index=True,
        help='Queue this SL target applies to.',
    )
    task_channel = fields.Selection(
        [('voice', 'Voice'),
         ('chat', 'Web Chat'),
         ('sms', 'SMS'),
         ('email', 'Email'),
         ('all', 'All Channels')],
        default='voice', required=True, index=True,
        help='Channel taxonomy. `all` denotes a queue-wide aggregate '
             'target. The SL view groups attainment by (queue, channel) '
             'so multiple targets per queue coexist.',
    )
    answered_within = fields.Integer(
        default=20, required=True,
        help='Answer-window threshold expressed in `unit`. Tasks whose '
             'time-to-assign is <= this value count toward attainment.',
    )
    unit = fields.Selection(
        [('seconds', 'Seconds'),
         ('minutes', 'Minutes'),
         ('hours', 'Hours')],
        default='seconds', required=True,
        help='Time unit for `answered_within`. The SL view multiplies '
             'this against the configured value at compute time.',
    )
    target_pct = fields.Float(
        default=80.0, required=True,
        help='Target attainment percentage (e.g. 80 = "80% answered '
             'within `answered_within`").',
    )
    alert_pct = fields.Float(
        default=70.0,
        help='Open an alert when rolling attainment drops below this '
             'percentage. Must be <= target_pct.',
    )
    enabled = fields.Boolean(
        default=True,
        help='When False the SL view excludes this target row from '
              'attainment computation; alerts will not fire.',
    )
    notes = fields.Text()

    @api.depends(
        'queue_id.display_name', 'task_channel', 'answered_within',
        'unit', 'target_pct',
    )
    def _compute_name(self):
        channel_labels = dict(
            self._fields['task_channel']._description_selection(self.env)
        )
        unit_labels = dict(
            self._fields['unit']._description_selection(self.env)
        )
        for rec in self:
            queue_name = rec.queue_id.display_name or _('Queue')
            channel_label = channel_labels.get(rec.task_channel, rec.task_channel or _('Channel'))
            unit_label = unit_labels.get(rec.unit, rec.unit or _('Unit')).lower()
            threshold = rec.answered_within or 0
            target_pct = (
                int(rec.target_pct)
                if rec.target_pct is not False and float(rec.target_pct).is_integer()
                else rec.target_pct
            )
            rec.name = _(
                '%(queue)s · %(channel)s · %(threshold)s %(unit)s · %(target)s%%',
                queue=queue_name,
                channel=channel_label,
                threshold=threshold,
                unit=unit_label,
                target=target_pct,
            )

    @api.constrains('answered_within')
    def _check_answered_within_positive(self):
        for rec in self:
            if rec.answered_within is not None and rec.answered_within <= 0:
                raise ValidationError(_(
                    'SL target answered_within must be positive '
                    '(got %(v)s).', v=rec.answered_within))

    @api.constrains('target_pct', 'alert_pct')
    def _check_pct_bounds(self):
        for rec in self:
            if not (0.0 <= rec.target_pct <= 100.0):
                raise ValidationError(_(
                    'SL target_pct must be between 0 and 100.'))
            if not (0.0 <= rec.alert_pct <= 100.0):
                raise ValidationError(_(
                    'SL alert_pct must be between 0 and 100.'))
            if rec.alert_pct > rec.target_pct:
                raise ValidationError(_(
                    'SL alert_pct (%(a)s) must be <= target_pct (%(t)s).',
                    a=rec.alert_pct, t=rec.target_pct))

    def write(self, vals):
        """Validators must refire on dependent-field changes. `unit`
        changes alter effective threshold meaning, so we invalidate the
        constrained field to retrigger @api.constrains.
        """
        res = super().write(vals)
        if 'unit' in vals:
            # Re-run constraints by invalidating cached value.
            self.invalidate_recordset(['answered_within'])
        return res
