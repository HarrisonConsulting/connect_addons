# -*- coding: utf-8 -*-
"""connect.queue.schedule + connect.queue.schedule.period — open/close
hours and agent adherence.

Renamed from connect.schedule (which collided with the upstream
connect/models/schedule.py business-hours
model used by callflows). The upstream model seeds a "US Business
Hours" row with neither queue nor agent, which violated our XOR
constraint at DB-level — the constraint silently failed to apply.
The two models are materially different: upstream is callflow
business-hours; ours is queue/agent ACD scheduling.

Two surfaces:

    queue_id IS NOT NULL  → controls open/close. ``connect.queue.is_open()``
                            evaluates against active periods; closed
                            queues refuse new tasks (controllers/webhooks
                            checks task.state on create).
    agent_id IS NOT NULL  → expected-availability windows for adherence
                            reporting (joined with
                            ``connect.agent.activity.log`` at report
                            time).

A schedule MUST target exactly one of {queue, agent}; the
``_check_one_target`` constraint enforces this at the DB level (CHECK
constraint via :class:`models.Constraint`).
"""

import logging
from datetime import datetime

import pytz

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

_logger = logging.getLogger(__name__)


class ConnectQueueSchedule(models.Model):
    _name = 'connect.queue.schedule'
    _description = 'Connect Queue/Agent Schedule'
    _order = 'name, id'

    name = fields.Char(required=True, translate=True)
    queue_id = fields.Many2one(
        'connect.queue', ondelete='cascade', index=True,
        help='Queue this schedule controls (open/close hours). '
             'Mutually exclusive with agent_id.',
    )
    agent_id = fields.Many2one(
        'connect.agent', ondelete='cascade', index=True,
        help='Agent this schedule expects to be Ready during. Mutually '
             'exclusive with queue_id.',
    )
    period_ids = fields.One2many(
        'connect.queue.schedule.period', 'schedule_id',
        string='Periods')
    active = fields.Boolean(default=True)
    timezone = fields.Char(
        default='UTC',
        help='IANA timezone string (e.g. America/New_York). All periods '
             'are interpreted in this zone; DB stores UTC. Explicit at compute time.',
    )

    @api.constrains('timezone')
    def _check_timezone(self):
        """Reject a non-IANA timezone at write time.

        A free-text typo (e.g. "CTC") that reached
        :meth:`ConnectQueueSchedulePeriod.matches` would be silently
        evaluated in UTC, shifting every open/close window and killing
        queue traffic with nothing in the UI to hint why. Validate against
        the canonical IANA set so the bad value can never land.
        """
        for rec in self:
            tz = rec.timezone or 'UTC'
            if tz not in pytz.all_timezones_set:
                raise ValidationError(_(
                    'Schedule "%(n)s": "%(tz)s" is not a valid IANA '
                    'timezone (e.g. UTC, America/New_York).',
                    n=rec.name, tz=tz))

    # XOR: exactly one of (queue_id, agent_id) is set.
    _check_one_target = models.Constraint(
        'CHECK((queue_id IS NOT NULL)::int + '
        '      (agent_id IS NOT NULL)::int = 1)',
        'Schedule must target exactly one of (queue_id, agent_id).')

    @api.constrains('queue_id', 'agent_id')
    def _check_one_target_python(self):
        for rec in self:
            both = bool(rec.queue_id) and bool(rec.agent_id)
            neither = not rec.queue_id and not rec.agent_id
            if both or neither:
                raise ValidationError(_(
                    'Schedule "%(n)s" must target exactly one of '
                    '(queue, agent).', n=rec.name))


class ConnectQueueSchedulePeriod(models.Model):
    _name = 'connect.queue.schedule.period'
    _description = 'Connect Queue Schedule Period'
    _order = 'schedule_id, day_of_week, start_time, id'

    schedule_id = fields.Many2one(
        'connect.queue.schedule', required=True,
        ondelete='cascade', index=True)
    day_of_week = fields.Selection(
        [('0', 'Monday'), ('1', 'Tuesday'), ('2', 'Wednesday'),
         ('3', 'Thursday'), ('4', 'Friday'),
         ('5', 'Saturday'), ('6', 'Sunday')],
        required=True, default='0',
        help='Python weekday(): Monday=0, Sunday=6.',
    )
    start_time = fields.Float(
        required=True, default=9.0,
        help='Hours from midnight (0.0 - 24.0). 9.5 = 09:30. '
             'When start_time > end_time the period is interpreted as '
             '"wraps midnight" — e.g. 22.0 - 2.0 means 10pm to 2am '
             'the following day.',
    )
    end_time = fields.Float(
        required=True, default=17.0,
        help='Hours from midnight (0.0 - 24.0). May be < start_time to '
             'express an overnight (midnight-crossing) period; see '
             'start_time.',
    )
    expected_category = fields.Selection(
        [('available', 'Available'),
         ('unavailable', 'Unavailable'),
         ('any', 'Any')],
        default='available', required=True,
        help='Activity category the agent is expected to occupy during '
             'this period. Used for adherence computation.',
    )

    @api.constrains('start_time', 'end_time')
    def _check_time_ordering(self):
        """Allow start_time > end_time to express an overnight
        (midnight-crossing) period. Sanity checks: bounds in [0, 24]
        and start != end.
        """
        for rec in self:
            if rec.start_time is None or rec.end_time is None:
                continue
            if not (0.0 <= rec.start_time < 24.0):
                raise ValidationError(_(
                    'start_time (%(v)s) must be in [0, 24).',
                    v=rec.start_time))
            if not (0.0 <= rec.end_time <= 24.0):
                raise ValidationError(_(
                    'end_time (%(v)s) must be in [0, 24].',
                    v=rec.end_time))
            if rec.start_time == rec.end_time:
                raise ValidationError(_(
                    'start_time and end_time must differ '
                    '(got %(v)s).', v=rec.start_time))

    def matches(self, when=None):
        """Return True iff `when` falls within this period.

        ``when`` defaults to ``fields.Datetime.now()`` (UTC, naive). Day-
        of-week and hour are evaluated against the SCHEDULE's timezone.
        Precedent for tz-aware day/time evaluation:
          /mnt/odoo/19.0/odoo/addons/resource/models/resource_calendar.py:11
          (pytz.timezone usage in resource.calendar).

        Supports midnight-crossing periods when ``start_time > end_time``
        — e.g. 22.0 - 2.0 means 10pm..2am.
        """
        self.ensure_one()
        if when is None:
            when = fields.Datetime.now()
        tz_name = (self.schedule_id and self.schedule_id.timezone) or 'UTC'
        try:
            tz = pytz.timezone(tz_name)
        except pytz.UnknownTimeZoneError:
            # The _check_timezone constraint prevents this at write time;
            # reaching here means a bad value was injected out-of-band (raw
            # SQL / restore). Do NOT silently fall back to UTC — that
            # shifts the window invisibly. Raise so connect.queue.is_open
            # fails OPEN (its caller treats an is_open error as "open",
            # consistent with the is_open_check_failed philosophy) and an
            # ERROR is logged.
            _logger.error(
                '[schedule] event=schedule_unknown_tz schedule_id=%s tz=%s '
                'reason=fail_open',
                self.schedule_id.id if self.schedule_id else None, tz_name)
            raise
        if when.tzinfo is None:
            when = pytz.utc.localize(when)
        local = when.astimezone(tz)
        if str(local.weekday()) != self.day_of_week:
            # Also consider midnight-crossing periods that span FROM the
            # day before. If today is e.g. Tuesday and a period is
            # configured Monday 22:00..02:00, we should match Tuesday
            # 00:00..02:00 — check the previous-day variant.
            if self.start_time > self.end_time:
                prev_day = (local.weekday() - 1) % 7
                if str(prev_day) == self.day_of_week:
                    hod = (local.hour + local.minute / 60.0
                           + local.second / 3600.0)
                    return hod < self.end_time
            return False
        # Compare on hour-of-day in fractional hours.
        hod = local.hour + local.minute / 60.0 + local.second / 3600.0
        if self.start_time <= self.end_time:
            return self.start_time <= hod < self.end_time
        # Wrap: covers same-day [start, 24) tail. The (0, end) head is
        # handled by the previous-day branch above.
        return hod >= self.start_time
