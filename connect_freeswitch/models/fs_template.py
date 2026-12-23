import jinja2
import logging
from odoo import api, fields, models, tools
from odoo.models import Constraint

logger = logging.getLogger(__name__)


class FreeSwitchTemplate(models.Model):
    _name = 'connect.freeswitch.template'
    _description = 'FreeSWITCH XML Template'
    _order = 'key'

    key = fields.Char(required=True, readonly=True, copy=False,
        help='Fixed key FreeSWITCH requests the template by.')
    name = fields.Char(required=True, help='Name the template is listed under.')
    description = fields.Text(readonly=True,
        help='Documents the available Jinja2 context variables for this template')
    section = fields.Selection([
        ('directory', 'Directory'),
        ('dialplan', 'Dialplan'),
        ('configuration', 'Configuration'),
    ], required=True, readonly=True, help='Part of the FreeSWITCH configuration the template renders.')
    content = fields.Text(required=True, help='Template text rendered for FreeSWITCH.')
    default_content = fields.Text(readonly=True,
        help='Template text the module ships, kept to compare and restore.')
    is_customized = fields.Boolean(compute='_compute_is_customized', store=True,
        help='Whether the template differs from the shipped text.')

    _key_uniq = Constraint('UNIQUE(key)', 'Template key must be unique!')

    @api.depends('content', 'default_content')
    def _compute_is_customized(self):
        for rec in self:
            rec.is_customized = (rec.content or '') != (rec.default_content or '')

    def write(self, vals):
        # XML upgrades supply both fields. Update the reset target for all
        # records, but only replace content that still matches its old default.
        # Nothing here may raise: this runs inside the unattended module load.
        if 'default_content' in vals and 'content' in vals:
            customized = self.filtered('is_customized')
            if customized:
                self._warn_kept_customized(customized, vals)
                super(FreeSwitchTemplate, customized).write(
                    {key: value for key, value in vals.items() if key != 'content'})
                self = self - customized
                if not self:
                    return True
        result = super().write(vals)
        if 'content' in vals:
            self.env.registry.clear_cache()
        return result

    def _warn_kept_customized(self, customized, vals):
        """Log when a load keeps a customer's content and stock has moved on."""
        try:
            new_default = vals.get('default_content') or ''
            for rec in customized:
                if (rec.default_content or '') != new_default:
                    logger.warning(
                        "FreeSWITCH template '%s' is customized: kept its content "
                        "while the stock default changed. Review the new default "
                        "and merge by hand, or reset to default.", rec.key)
        except Exception:
            logger.exception("Could not log kept FreeSWITCH template")

    def unlink(self):
        self.env.registry.clear_cache()
        return super().unlink()

    def reset_to_default(self):
        for rec in self:
            rec.content = rec.default_content

    @tools.ormcache('key')
    def _get_template_content(self, key):
        rec = self.sudo().search([('key', '=', key)], limit=1)
        if not rec:
            return None
        return rec.content

    @api.model
    @api.private
    def render(self, key, context):
        """Look up template by key and render with the given context dict."""
        content = self._get_template_content(key)
        if content is None:
            raise ValueError("FreeSWITCH template '{}' not found".format(key))
        env = jinja2.Environment(
            autoescape=True,
            undefined=jinja2.StrictUndefined,
        )
        tmpl = env.from_string(content)
        return tmpl.render(**context)
