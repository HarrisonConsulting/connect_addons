# -*- coding: utf-8 -*-
"""connect.work.binding — generic source binding for routed work.

Wave 1 shifts the linkage model away from "email thread" terminology.
The runtime email path still uses ``connect.task.mail_thread_*`` today,
but the durable link row is now framed as a generic work binding so the
same abstraction can later cover any Odoo record-backed work source.

This model currently supports Odoo record bindings via ``fields.Reference``.
Future waves can extend ``binding_type`` to non-Odoo sources without
changing the core task/reservation engine.
"""

from odoo import api, fields, models, tools


class ConnectWorkBinding(models.Model):
    _name = 'connect.work.binding'
    _description = 'Connect Work Binding'
    _table = 'connect_email_thread_link'
    _order = 'create_date desc, id desc'
    _rec_name = 'task_id'

    task_id = fields.Many2one(
        'connect.task', required=True, ondelete='cascade', index=True,
        help='Task this source binding belongs to.',
    )
    binding_type = fields.Selection(
        [('odoo_record', 'Odoo Record')],
        default='odoo_record', required=True, index=True,
        help='Kind of source currently bound to the task.',
    )
    source_ref = fields.Reference(
        selection='_get_bindable_models',
        string='Source Record',
        help='Polymorphic reference to the underlying Odoo record '
             'backing the work item.',
    )
    source_model = fields.Char(
        index=True,
        help='Mirrors source_ref model for indexed lookups.',
    )
    source_res_id = fields.Integer(
        index=True,
        help='Mirrors source_ref record id for indexed lookups.',
    )

    @api.model
    def _normalize_source_vals(self, vals):
        vals = dict(vals)
        source_ref = vals.get('source_ref')
        source_model = vals.get('source_model')
        source_res_id = vals.get('source_res_id')

        if source_ref:
            if isinstance(source_ref, (tuple, list)) and len(source_ref) == 2:
                try:
                    vals['source_model'] = source_ref[0]
                    vals['source_res_id'] = int(source_ref[1])
                except (TypeError, ValueError):
                    return vals
            elif isinstance(source_ref, str) and ',' in source_ref:
                try:
                    model, res_id = source_ref.split(',', 1)
                    vals['source_model'] = model
                    vals['source_res_id'] = int(res_id)
                except (TypeError, ValueError):
                    return vals
        elif source_model and source_res_id:
            try:
                vals['source_ref'] = '%s,%s' % (
                    source_model, int(source_res_id))
            except (TypeError, ValueError):
                return vals
        return vals

    @api.model_create_multi
    def create(self, vals_list):
        vals_list = [self._normalize_source_vals(vals) for vals in vals_list]
        records = super().create(vals_list)
        self.env.registry.clear_cache()
        return records

    def write(self, vals):
        vals = self._normalize_source_vals(vals)
        result = super().write(vals)
        if any(key in vals for key in ('source_model', 'source_ref')):
            self.env.registry.clear_cache()
        return result

    @api.model
    @tools.ormcache()
    def _get_bindable_models(self):
        """Return the concrete models currently referenced by work items."""
        try:
            model_names = set(self.sudo().search([]).mapped('source_model'))
            model_names.update(self.env['connect.task'].sudo().search(
                [('mail_thread_model', '!=', False)]).mapped('mail_thread_model'))
            results = []
            for name in sorted(model_names):
                if not name or name == 'mail.thread':
                    continue
                model_cls = self.env.registry.get(name)
                if not model_cls:
                    continue
                if not getattr(model_cls, '_auto', True):
                    continue
                if getattr(model_cls, '_transient', False):
                    continue
                label = getattr(model_cls, '_description', None) or name
                results.append((name, label))
            return sorted(results, key=lambda item: item[1].lower())
        except Exception:
            return [('res.partner', 'Contact')]
