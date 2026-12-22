# -*- coding: utf-8 -*-
"""connect.work.provider — generic provider contract for routed work."""

from odoo import _, models


class ConnectWorkProvider(models.AbstractModel):
    _name = 'connect.work.provider'
    _description = 'Work Provider (abstract base)'

    def _get_console_uid(self):
        return self.env.context.get('work_console_uid')

    def get_provider_key(self):
        """Return the provider's stable identifier."""
        parts = (self._name or '').split('.')
        return parts[-1] if len(parts) >= 4 else False

    def _find_work_binding(self, task):
        return self.env['connect.work.binding'].sudo().search(
            [('task_id', '=', task.id)], limit=1)

    def get_source_record(self, task):
        """Resolve the underlying Odoo record backing the work item."""
        task.ensure_one()
        binding = self._find_work_binding(task)
        model_name = False
        res_id = False
        if binding and binding.binding_type == 'odoo_record':
            model_name = binding.source_model
            res_id = binding.source_res_id
        elif task.mail_thread_model and task.mail_thread_res_id:
            model_name = task.mail_thread_model
            res_id = task.mail_thread_res_id
        if not (model_name and res_id):
            return False
        Model = self.env.get(model_name)
        if Model is None or not getattr(Model, '_auto', True):
            return False
        return Model.browse(int(res_id)).exists()

    def get_accessible_source_record(self, task):
        """Resolve the source record under the console user's access rules."""
        task.ensure_one()
        binding = self._find_work_binding(task)
        model_name = False
        res_id = False
        if binding and binding.binding_type == 'odoo_record':
            model_name = binding.source_model
            res_id = binding.source_res_id
        elif task.mail_thread_model and task.mail_thread_res_id:
            model_name = task.mail_thread_model
            res_id = task.mail_thread_res_id
        if not (model_name and res_id):
            return False
        Model = self.env.get(model_name)
        if Model is None or not getattr(Model, '_auto', True):
            return False
        uid = self._get_console_uid()
        try:
            if uid:
                return Model.with_user(uid).browse(int(res_id)).exists()
            return Model.browse(int(res_id)).exists()
        except Exception:
            return False

    def get_provider_label(self, task=None):
        labels = {
            'voice': _('Voice'),
            'chat': _('Chat'),
            'sms': _('SMS'),
            'email': _('Email'),
        }
        return labels.get(self.get_provider_key(), _('Work'))

    def get_state_label(self, reservation):
        reservation.ensure_one()
        return dict(reservation._fields['state'].selection).get(
            reservation.state, reservation.state)

    def _get_source_model_label(self, record):
        if not record:
            return False
        description = getattr(record, '_description', None)
        return description or record._name

    def _make_action(self, name, label, variant='primary'):
        return {
            'name': name,
            'label': label,
            'variant': variant,
        }

    def get_open_target(self, task):
        record = self.get_accessible_source_record(task)
        if not record:
            return False
        return {
            'type': 'odoo_record',
            'res_model': record._name,
            'res_id': record.id,
            'display_name': record.display_name,
        }

    def get_console_title(self, task, reservation=None):
        record = self.get_accessible_source_record(task)
        if record:
            return record.display_name
        if task.caller_number:
            return task.caller_number
        if task.caller_sid:
            return task.caller_sid
        return 'Task #%s' % task.id

    def get_console_subtitle(self, task, reservation=None):
        record = self.get_accessible_source_record(task)
        if record:
            return self._get_source_model_label(record)
        return self.get_provider_label(task)

    def get_supported_actions(self, task, reservation=None):
        return []

    def perform_action(self, task, action):
        task.ensure_one()
        reservation = task.current_reservation_id
        if not reservation or reservation.state == 'closed':
            return {'success': True, 'noop': True}
        if action == 'accept':
            if reservation.state != 'offered':
                return {'success': True, 'noop': True}
            self.accept(reservation)
            return {'success': True}
        if action in ('complete', 'resolve', 'complete_routing'):
            self.close(reservation, 'completed')
            return {'success': True}
        return {'success': False, 'error': 'unsupported_action'}

    def serialize_work_item(self, reservation):
        reservation.ensure_one()
        task = reservation.task_id
        open_target = self.get_open_target(task)
        return {
            'reservation_id': reservation.id,
            'task_id': task.id,
            'provider_key': self.get_provider_key() or task.task_channel,
            'channel': task.task_channel,
            'channel_label': self.get_provider_label(task),
            'state': reservation.state,
            'state_label': self.get_state_label(reservation),
            'outcome': reservation.outcome,
            'title': self.get_console_title(task, reservation),
            'subtitle': self.get_console_subtitle(task, reservation),
            'caller_number': task.caller_number or '',
            # Mark UTC on the wire ('Z') — these are naive-UTC datetimes and
            # work_console.js parses them with new Date(), which treats a
            # bare isoformat as local time (same skew as the activity
            # countdown bug).
            'last_activity_at': (
                task.last_activity_at.isoformat() + 'Z'
                if task.last_activity_at else None),
            'offered_at': (
                reservation.offered_at.isoformat() + 'Z'
                if reservation.offered_at else None),
            'open_target': open_target,
            'actions': self.get_supported_actions(task, reservation),
            'source_model': (
                open_target['res_model'] if open_target else False),
            'source_res_id': (
                open_target['res_id'] if open_target else False),
            'binding_type': 'odoo_record' if open_target else False,
        }

    def summarize_work_items(self, items):
        counts = {}
        for item in items:
            key = (item.get('channel_label')
                   or item.get('channel')
                   or item.get('provider_key')
                   or _('Work'))
            counts[key] = counts.get(key, 0) + 1
        return counts
