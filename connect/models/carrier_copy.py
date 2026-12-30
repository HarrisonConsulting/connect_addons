import logging
import re
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError

from ..tools.cron import wake_cron
from ..tools.job import job_transaction, run_item, write_result
from .media_fetch import MediaGoneError

logger = logging.getLogger(__name__)

PROVIDER_DELETE_BATCH = 20
# Attempts before a carrier delete stops retrying on its own. The retry action
# starts the count again.
PROVIDER_DELETE_ATTEMPTS = 5
# A failed copy is not tried again before this, however often the cron is woken.
PROVIDER_DELETE_RETRY_WAIT = timedelta(minutes=5)
URL_RE = re.compile(r'https?://(?:[^\s@]*@)?([^/\s?#@]+)[^\s]*')


def redact_urls(text):
    """The text with every URL cut down to its host.

    A carrier media URL can carry a signature or user:pass@ credentials, so an
    error that is logged or stored keeps the host and nothing else.
    """
    return URL_RE.sub(r'\1', text or '')


def verify_attachment(record, field):
    """Raise unless the file stored in this binary field of RECORD reads back intact."""
    attachment = record.env['ir.attachment'].sudo().search([
        ('res_model', '=', record._name),
        ('res_field', '=', field),
        ('res_id', '=', record.id),
    ], limit=1)
    # Read the stored file again, not the bytes this transaction wrote.
    attachment.invalidate_recordset()
    if not attachment or not attachment.checksum:
        raise ValueError('The stored copy has no attachment checksum')
    content = attachment.raw
    if not content:
        raise ValueError('The stored copy reads back empty')
    if attachment._compute_checksum(content) != attachment.checksum:
        raise ValueError('The stored copy does not match its checksum')


class CarrierCopy(models.AbstractModel):
    """A record whose media the carrier holds until our archive copy is verified.

    The copy is pulled into our archive, read back, and only then deleted at
    the carrier. A model names the binary field that holds its archive in
    ``_archive_field`` and the setting that switches the delete on in
    ``_provider_delete_setting``. It supplies ``_ingest_archive_copy`` and
    ``_queue_provider_delete``, and names the cron that works its queue in
    ``_carrier_cron``.
    """
    _name = 'connect.carrier.copy'
    _description = 'Carrier Copy'

    _archive_field = None
    _provider_delete_setting = None
    _carrier_cron = None

    provider_deleted_at = fields.Datetime(
        string='Removed from carrier', readonly=True, copy=False,
        help='When the carrier confirmed its copy is gone. Set only after our '
             'archived copy read back intact.',
    )
    provider_delete_pending = fields.Boolean(
        string='Carrier delete pending', readonly=True, copy=False, index=True,
        help='The carrier copy is deleted once our archived copy is verified.',
    )
    provider_delete_attempts = fields.Integer(
        readonly=True, copy=False,
        help='Failed attempts to archive and delete this copy since the last retry.',
    )
    provider_delete_next_at = fields.Datetime(
        string='Next carrier delete attempt', readonly=True, copy=False,
        help='A failed copy is not tried again before this time.',
    )
    provider_delete_error = fields.Char(
        string='Carrier copy kept', readonly=True, copy=False,
        help='Why the carrier still holds this copy.',
    )

    @api.model
    def _provider_delete_enabled(self, param=None):
        if self.env['ir.config_parameter'].sudo().get_param('database.is_neutralized'):
            return False
        return bool(self.env['connect.settings'].sudo().get_param(
            param or self._provider_delete_setting))

    def _archive_mode(self):
        """Which archive holds our copy: 'attachment', a storage module's key, or None.

        None means the copy is kept at the carrier by choice
        (recording_storage = 'twilio'), so nothing may be deleted there.
        """
        return 'attachment' if self.env['connect.settings']._archives_in_filestore() else None

    def _archive_available(self):
        """True when a copy of this record is held in an archive of ours.

        The attachment answers here. A storage module that keeps the copy
        elsewhere overrides this and answers True for its own copy too.
        """
        self.ensure_one()
        return bool(self.sudo()[self._archive_field])

    def _archive_queueable(self):
        """True when the archive step for this copy can start or has finished."""
        self.ensure_one()
        return self._archive_mode() == 'attachment'

    def _provider_owns_copy(self):
        """True when an installed provider can delete this copy at its carrier.

        Provider modules override this and answer True only for their own
        copies. A carrier without a delete API never answers True.
        """
        self.ensure_one()
        return False

    def _provider_delete_copy(self):
        """Delete the carrier copy and return True once the carrier says it is gone.

        A 404 counts as gone. Any other outcome raises, so an unknown result
        is never recorded as a delete. Provider modules override this.
        """
        self.ensure_one()
        raise UserError(_('No installed provider can delete this copy at its carrier.'))

    def _provider_delete_ready(self):
        """Whether the carrier copy may go now; a False answer defers the delete without counting an attempt."""
        self.ensure_one()
        return True

    def _queue_provider_delete(self):
        raise NotImplementedError

    def _enqueue_carrier_copy(self):
        """Queue these copies for the carrier cron and wake it."""
        self.write({'provider_delete_pending': True, 'provider_delete_error': False})
        wake_cron(self.env, self._carrier_cron)

    def _ingest_archive_copy(self):
        """Pull the carrier bytes into the archive. Returns True when it wrote them."""
        raise NotImplementedError

    def _verify_archive_copy(self):
        """Raise unless our archived copy is stored and reads back intact."""
        self.ensure_one()
        if self._archive_mode() != 'attachment':
            raise UserError(_('No archive of ours holds this copy.'))
        verify_attachment(self, self._archive_field)

    def _delete_at_provider(self):
        """Verify our copy, then delete the carrier copy. Raises on any doubt.

        With the delete switched off, or no provider able to delete the copy,
        the archive step still completes and the carrier copy stays.
        """
        self.ensure_one()
        if self.provider_deleted_at:
            return True
        self._verify_archive_copy()
        if not self._provider_delete_enabled() or not self._provider_owns_copy():
            # Archived and verified; the carrier copy stays by choice or because
            # no provider can delete it.
            write_result(self.env, self._leave_carrier_queue)
            return True
        if not self._provider_delete_copy():
            raise UserError(_('The carrier did not confirm the delete.'))
        write_result(self.env, lambda: self.write({
            'provider_deleted_at': fields.Datetime.now(),
            'provider_delete_pending': False,
            'provider_delete_error': False,
        }))
        return True

    def _leave_carrier_queue(self):
        self.write({'provider_delete_pending': False, 'provider_delete_error': False})

    def _work_carrier_copy(self):
        """Archive this copy, verify it, then delete it at the carrier."""
        try:
            self._ingest_archive_copy()
        except MediaGoneError:
            if not self._removed_at_carrier():
                raise
            write_result(self.env, self._note_removed_at_carrier)
            return
        if not self.exists() or not self.provider_delete_pending:
            return
        if self._provider_delete_ready():
            self._delete_at_provider()
        else:
            write_result(self.env, self._await_provider_delete)

    def _removed_at_carrier(self):
        """Whether the carrier confirms that it removed its copy. Provider modules answer for their own."""
        self.ensure_one()
        return False

    def _note_removed_at_carrier(self):
        """Record that the carrier removed its copy. One we stored meanwhile stays queued and is verified."""
        if self.exists() and not self._archive_available():
            self._leave_archive_queue()

    def _leave_archive_queue(self):
        """Nothing is left to copy: the carrier removed the media before we had it."""
        self._leave_carrier_queue()

    def _await_provider_delete(self):
        """Leave the queue, so the row cannot starve the batch, until its owner queues it again."""
        if not self.exists():
            return
        if self._provider_delete_ready():
            # The copy became ready since it was asked, while still queued.
            wake_cron(self.env, self._carrier_cron)
        else:
            self._leave_carrier_queue()

    def _carrier_copy_kept(self, error):
        reason = redact_urls(str(error) or type(error).__name__)
        logger.warning('Carrier copy kept for %s %s: %s', self._name, self.id, reason)
        if not self.exists() or not self.provider_delete_pending:
            # What took the copy out of the queue meanwhile has the last word.
            return
        attempts = self.provider_delete_attempts + 1
        retry_at = fields.Datetime.now() + PROVIDER_DELETE_RETRY_WAIT
        self.write({
            'provider_delete_next_at': retry_at,
            'provider_delete_attempts': attempts,
            'provider_delete_pending': attempts < PROVIDER_DELETE_ATTEMPTS,
            'provider_delete_error': reason[:250],
        })
        wake_cron(self.env, self._carrier_cron, retry_at)

    @api.model
    def _run_carrier_cron(self, limit=PROVIDER_DELETE_BATCH):
        """Archive, verify, then delete queued copies at their carrier.

        Each step commits before the next starts: the archive is durable
        before it is verified, and the carrier is asked to delete only a copy
        that a committed archive holds. No row is locked during a download, an
        upload or a carrier request.
        """
        if self.env['ir.config_parameter'].sudo().get_param('database.is_neutralized'):
            return
        now = fields.Datetime.now()
        pending = self.search([
            ('provider_delete_pending', '=', True),
            ('provider_deleted_at', '=', False),
            '|', ('provider_delete_next_at', '=', False), ('provider_delete_next_at', '<=', now),
        ], order='provider_delete_attempts, id', limit=limit)
        out_of_time = False
        with job_transaction(self.env):
            for rec in pending:
                run_item(self.env, rec._work_carrier_copy, rec._carrier_copy_kept)
                if not self.env['ir.cron']._commit_progress(1):
                    out_of_time = True
                    break
        if out_of_time or len(pending) == limit:
            wake_cron(self.env, self._carrier_cron, fields.Datetime.now() + timedelta(minutes=1))

    def action_retry_provider_delete(self):
        if not self.env.user.has_group('connect.group_admin'):
            raise AccessError(_('Only Connect administrators can retry a carrier delete.'))
        todo = self.sudo().filtered(lambda rec: not rec.provider_deleted_at)
        todo.write({
            'provider_delete_pending': False,
            'provider_delete_attempts': 0,
            'provider_delete_next_at': False,
            'provider_delete_error': False,
        })
        todo._queue_provider_delete()
        return True
