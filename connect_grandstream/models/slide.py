# -*- coding: utf-8 -*-

from odoo import api, fields, models
from odoo.exceptions import ValidationError

IMAGE_MIMETYPES = ('image/jpeg', 'image/png')
MAX_IMAGE_BYTES = 512000


class GrandstreamSlide(models.Model):
    _name = 'connect.grandstream.slide'
    _description = 'Grandstream Screensaver Slide'
    _order = 'sequence, id'

    endpoint_id = fields.Many2one(
        'connect.endpoint',
        string='Desk phone',
        required=True,
        ondelete='cascade',
        help='Grandstream desk phone that shows this image.',
    )
    sequence = fields.Integer(
        default=10,
        help='Place of this image in the playlist. Lower numbers come first.',
    )
    attachment_id = fields.Many2one(
        'ir.attachment',
        string='Image',
        required=True,
        ondelete='restrict',
        help=(
            'JPEG or PNG file of at most 512000 bytes. '
            'The guide cap is 720 by 480; the file is stored and served as uploaded.'
        ),
    )
    vendor = fields.Selection(
        related='endpoint_id.vendor',
        store=True,
        help='Vendor of the desk phone. Screensaver images belong on Grandstream.',
    )
    mimetype = fields.Char(
        related='attachment_id.mimetype',
        store=True,
        help='MIME type of the image. JPEG or PNG only.',
    )
    file_size = fields.Integer(
        related='attachment_id.file_size',
        store=True,
        help='Size of the image in bytes. At most 512000.',
    )

    _vendor_grandstream = models.Constraint(
        "CHECK(vendor = 'grandstream')",
        'Screensaver images belong on a Grandstream endpoint.',
    )
    _mimetype_image = models.Constraint(
        "CHECK(mimetype IN ('image/jpeg', 'image/png'))",
        'Screensaver images must be JPEG or PNG.',
    )
    _file_size_cap = models.Constraint(
        'CHECK(file_size <= 512000)',
        'Screensaver images must be at most 512000 bytes.',
    )

    @api.constrains('endpoint_id')
    def _check_grandstream_endpoint(self):
        for slide in self:
            if slide.endpoint_id.vendor != 'grandstream':
                raise ValidationError(
                    "Screensaver images belong on a Grandstream endpoint."
                )

    @api.constrains('attachment_id')
    def _check_attachment_image(self):
        for slide in self:
            attachment = slide.attachment_id
            # The playlist route reads the file with elevated rights, so the
            # person choosing it must be allowed to read it.
            attachment.sudo(False).check_access('read')
            if attachment.mimetype not in IMAGE_MIMETYPES:
                raise ValidationError("Screensaver images must be JPEG or PNG.")
            if (attachment.file_size or 0) > MAX_IMAGE_BYTES:
                raise ValidationError(
                    "Screensaver images must be at most 512000 bytes."
                )
