from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError


class ProvisioningFinding(models.Model):
    _name = 'connect.provisioning.finding'
    _description = 'Compliance finding'
    _order = 'severity, rule_code, id'
    _rec_name = 'rule_code'

    _rule_record_unique = models.UniqueIndex(
        '(rule_code, res_model, res_id)',
        'A rule keeps one finding for each record.')

    rule_code = fields.Char(required=True, index=True, readonly=True, help='The code of the rule that produced this finding.')
    severity = fields.Selection(
        [('block', 'Block'), ('warn', 'Warn')], required=True, readonly=True,
        help='A block refuses the request until it is fixed. A warning needs a manager to accept it with a reason.')
    applies_to = fields.Char(readonly=True, help='The kind of record the rule checks.')
    res_model = fields.Char(required=True, readonly=True, index=True, help='The model of the checked record.')
    res_id = fields.Many2oneReference(
        model_field='res_model', required=True, readonly=True, index=True, help='The checked record.')
    record_name = fields.Char(compute='_compute_record_name', help='The name of the checked record.')
    company_id = fields.Many2one(
        'res.company', readonly=True, index=True, help='The company of the checked record.')
    message = fields.Text(readonly=True, help='What fails, in plain words.')
    source = fields.Char(readonly=True, help='Where the rule comes from.')
    state = fields.Selection(
        [('open', 'Open'), ('accepted', 'Accepted'), ('resolved', 'Resolved')],
        default='open', required=True, readonly=True, index=True,
        help='Open findings need action. Accepted warnings carry a manager\'s reason. Resolved findings pass now.')
    accepted_by = fields.Many2one('res.users', readonly=True, help='The manager who accepted this warning.')
    accepted_reason = fields.Text(readonly=True, help='Why the warning is accepted.')
    evaluated_at = fields.Datetime(readonly=True, help='When the rule last ran on this record.')

    @api.depends('res_model', 'res_id')
    def _compute_record_name(self):
        for finding in self:
            record = finding.env[finding.res_model].sudo().browse(finding.res_id).exists() \
                if finding.res_model in finding.env else None
            finding.record_name = record.display_name if record else ''

    @api.model
    def _sync(self, rule, record, messages, now):
        """Create or update the finding of one rule on one record."""
        existing = self.search([
            ('rule_code', '=', rule.code), ('res_model', '=', record._name), ('res_id', '=', record.id)])
        if not messages:
            if existing and existing.state != 'resolved':
                existing.write({'state': 'resolved', 'evaluated_at': now})
            return existing
        message = '\n'.join(messages)
        vals = {
            'severity': rule.severity, 'applies_to': rule.applies_to, 'message': message,
            'source': rule.source, 'evaluated_at': now,
            'company_id': record.company_id.id,
        }
        if not existing:
            return self.create(dict(vals, rule_code=rule.code, res_model=record._name, res_id=record.id))
        if existing.state == 'accepted' and existing.message == message:
            existing.write({'evaluated_at': now})
        else:
            existing.write(dict(vals, state='open', accepted_by=False, accepted_reason=False))
        return existing

    def _accept(self, reason):
        if not self.env.su and not self.env.user.has_group('connect_provisioning.group_provisioning_manager'):
            raise AccessError(_('Only a provisioning manager can accept a warning.'))
        if not (reason or '').strip():
            raise UserError(_('Give a reason for accepting the warning.'))
        for finding in self:
            if finding.severity != 'warn':
                raise UserError(_('%s is a block and cannot be accepted. Fix what it names.', finding.rule_code))
            if finding.state == 'resolved':
                raise UserError(_('%s already passes.', finding.rule_code))
        self.sudo().write({
            'state': 'accepted', 'accepted_by': self.env.user.id, 'accepted_reason': reason.strip()})

    def _reset_acceptance(self):
        """Return accepted warnings to open after an input they judged changed."""
        accepted = self.filtered(lambda f: f.state == 'accepted')
        accepted.sudo().write({'state': 'open', 'accepted_by': False, 'accepted_reason': False})

    def action_accept(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Accept warning'),
            'res_model': 'connect.provisioning.finding.accept.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {'default_finding_id': self.id},
        }

    def action_open_record(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'res_model': self.res_model,
            'res_id': self.res_id,
            'view_mode': 'form',
            'target': 'current',
        }
