# -*- coding: utf-8 -*-
import logging

from odoo import api, fields, models
from odoo.exceptions import ValidationError

logger = logging.getLogger(__name__)


class ConnectExtenMixin(models.AbstractModel):
    """A dialable number that reaches one destination.

    A provider model declares `dst`, the Reference listing the destinations
    it can reach (computed by `_get_dst`, written by `_set_dst`), plus the
    hooks `_user_exten_field()` and `_render_unconfigured()`. It overrides
    `_render_dst()` when a destination renders through a provider-specific
    entry point.
    """
    _name = 'connect.exten.mixin'
    _description = 'Connect Extension'

    name = fields.Char(compute='_get_name', copy=False,
        help='Extension label built from its number and destination.')
    number = fields.Char('Extension Number', required=True, copy=False,
        help='Number dialled to reach this extension.')
    model = fields.Char('AppModel', help='Technical model the extension points at.')
    model_friendly = fields.Char('Model', compute='_get_model_friendly', store=True, copy=False,
        help='Kind of destination the extension points at.')
    res_id = fields.Integer(help='Id of the record the extension points at.')
    dst_name = fields.Char(compute='_get_dst', help='Name of the destination.')
    dialplan = fields.Text('Dialplan', compute='_get_dialplan', readonly=True,
        help='Dial plan the extension renders for its carrier.')

    @api.model
    def _user_exten_field(self):
        """Name of this provider's extension field on connect.user."""
        raise NotImplementedError

    def _render_unconfigured(self):
        """Carrier markup spoken when the extension has no destination."""
        raise NotImplementedError

    def _render_dst(self, request, params):
        self.ensure_one()
        return self.dst.render(request=request, params=params)

    @api.model
    def _dst_exten_field(self, dst):
        """Name of the back-link field on the destination record."""
        if dst._name == 'connect.user':
            return self._user_exten_field()
        return 'exten' if 'exten' in dst._fields else None

    def _link_dst(self, dst, exten):
        if not dst:
            return
        field_name = self._dst_exten_field(dst)
        if field_name:
            dst[field_name] = exten

    def _get_name(self):
        for rec in self:
            try:
                rec.name = "{} <{}>".format(rec.number, rec.dst.name) if rec.dst else rec.number
            except Exception:
                logger.exception('Exten name error:')
                rec.name = 'See Odoo Error Log'

    @api.depends('model')
    def _get_model_friendly(self):
        for rec in self:
            try:
                rec.model_friendly = dict(self._fields['dst'].selection).get(rec.model)
            except Exception:
                logger.exception('Exten Model friendly error:')
                rec.model_friendly = ''

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            self._check_number_available(vals.get('number'))
        res = super().create(vals_list)
        for record in res:
            if record.dst:
                self._link_dst(record.dst, record)
        return res

    def write(self, vals):
        # Capture where each extension points before the write, so a
        # destination it is moved away from can be told about it.
        moving = ('model' in vals) or ('res_id' in vals)
        previous = [(rec, rec._stored_dst()) for rec in self] if moving else []
        res = super().write(vals)
        for rec, dst in previous:
            if dst and dst != rec._stored_dst():
                self._link_dst(dst, False)
        for rec in self:
            if rec.dst:
                self._link_dst(rec.dst, rec)
        return res

    def _stored_dst(self):
        """The destination this extension points at, read from the columns.

        Not from the `dst` Reference: it is computed and unstored, and
        recomputes to None partway through _set_dst's write, exactly when
        write() has to unlink the destination being left behind.
        """
        self.ensure_one()
        if not self.model or not self.res_id or self.model not in self.env:
            return None
        return self.env[self.model].browse(self.res_id).exists()

    @api.model
    def _repair_dst_links(self):
        """Point each destination back at the extension that reaches it.

        Idempotent: a destination whose back-link already points at an
        extension that reaches it is left alone.
        """
        for rec in self.search([('model', '!=', False), ('res_id', '!=', 0)]):
            dst = rec._stored_dst()
            if not dst:
                continue
            field_name = self._dst_exten_field(dst)
            if not field_name:
                continue
            current = dst[field_name]
            if current == rec or (current and current._stored_dst() == dst):
                continue
            dst[field_name] = rec

    @api.model
    def _check_number_available(self, number):
        """Refuse a number another extension already carries.

        The UNIQUE constraint says the same thing, but only at flush time
        and only about a column. Raising here names the extension that is
        in the way.
        """
        if not number:
            return
        taken = self.search([('number', '=', number)], limit=1)
        if not taken:
            return
        if taken.dst:
            raise ValidationError(self.env._(
                'Extension %s already exists and points to %s. Pick another number, or edit that extension.',
                number, taken.dst.display_name))
        raise ValidationError(self.env._(
            'Extension %s already exists, with no destination set. Open it and set its destination instead of creating a second extension with the same number.',
            number))

    @api.constrains('model', 'res_id')
    def _check_destination_available(self):
        """One destination, one extension."""
        for rec in self:
            if not rec.model or not rec.res_id:
                continue
            other = self.search([
                ('model', '=', rec.model),
                ('res_id', '=', rec.res_id),
                ('id', '!=', rec.id),
            ], limit=1)
            if other:
                raise ValidationError(self.env._(
                    "%s is already reached on extension %s. Clear that extension's destination first, or change its number, instead of adding a second one.",
                    rec.dst.display_name if rec.dst else rec.model, other.number))

    def unlink(self):
        for rec in self:
            if rec.dst:
                self._link_dst(rec.dst, False)
        return super().unlink()

    def copy_data(self, default=None):
        default = dict(default or {})
        data_list = super().copy_data(default)
        extensions = self.search([('model', '=', data_list[0]['model'])])
        last_number = extensions[-1].number
        new_number = int(last_number) + 1
        data_list[0]['number'] = str(new_number)
        # The copy is a spare number, not a second way to reach the same
        # place: a destination has exactly one extension.
        data_list[0]['model'] = False
        data_list[0]['res_id'] = False
        return data_list

    def _get_dst(self):
        for rec in self:
            if rec.model and rec.model in self.env:
                try:
                    rec.dst = '%s,%s' % (rec.model, rec.res_id or 0)
                    rec.dst_name = self.env[rec.model]._description
                except ValueError as e:
                    logger.error('Exten dst error: %s', e)
                    rec.dst = None
                    rec.dst_name = None
            else:
                rec.dst = None
                rec.dst_name = None

    def _set_dst(self):
        for rec in self:
            # Capture the destination before writing model/res_id: reading
            # rec.dst again after the write can recompute to None.
            dst = rec.dst
            if dst:
                rec.write({'model': dst._name, 'res_id': dst.id})
                self._link_dst(dst, rec)
            else:
                rec.write({'model': False, 'res_id': False})

    @api.model
    def create_extension(self, rec, dst_model, current_exten=None):
        exten = current_exten
        if exten is None:
            exten = rec.exten if 'exten' in rec._fields else False
        return {
            'type': 'ir.actions.act_window',
            'res_model': self._name,
            'view_mode': 'form',
            'res_id': exten.id if exten else False,
            'target': 'new' if not exten else 'current',
            'context': {
                'default_dst': '{},{}'.format(dst_model, rec.id)
            }
        }

    def _get_dialplan(self):
        for rec in self:
            try:
                result = rec._render_dst({}, {})
                rec.dialplan = str(result) if result else ''
            except Exception as e:
                logger.warning('Cannot render exten: %s', e)
                rec.dialplan = 'Render error (normal case with dynamic values)'

    @api.private
    def render(self, request=None, params=None):
        self.ensure_one()
        if not self.dst:
            return self._render_unconfigured()
        # Copy before adding keys, so neither a shared default nor the
        # caller's dict carries ExtenID/ExtenNumber into the next call.
        params = dict(params or {})
        params['ExtenID'] = self.id
        params['ExtenNumber'] = self.number
        return self._render_dst(dict(request or {}), params)
