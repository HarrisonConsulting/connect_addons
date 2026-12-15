import importlib.util
import os

from odoo.modules.module import get_module_path
from odoo.tests import tagged
from odoo.tests.common import TransactionCase
from odoo.tools import convert

DATA_FILE = 'data/fs_templates.xml'
XMLID = 'connect_freeswitch.fs_template_directory_user'
OTHER_XMLID = 'connect_freeswitch.fs_template_dialplan_inbound_did'
LOGGER = 'odoo.addons.connect_freeswitch.models.fs_template'
IMD_LOGGER = 'odoo.addons.connect_freeswitch.models.ir_model_data'


@tagged('post_install', '-at_install', 'connect_freeswitch_template')
class TemplateDurabilityCase(TransactionCase):

    def _load(self, mode):
        convert.convert_file(
            self.env, 'connect_freeswitch', DATA_FILE, {}, mode=mode)
        self.env.invalidate_all()

    def _tmpl(self, xmlid=XMLID):
        return self.env.ref(xmlid)

    def _stock(self):
        """The stock default as shipped by the data file."""
        tmpl = self._tmpl()
        self._load('update')
        return tmpl.default_content

    def test_customized_survives_update(self):
        stock = self._stock()
        tmpl = self._tmpl()
        tmpl.write({'content': 'my text'})
        self.assertTrue(tmpl.is_customized)
        # Stock moved on since the customization.
        tmpl.write({'default_content': 'old stock'})
        with self.assertLogs(LOGGER, level='WARNING'):
            self._load('update')
        self.assertEqual(tmpl.content, 'my text')
        self.assertEqual(tmpl.default_content, stock)
        self.assertTrue(tmpl.is_customized)

    def test_customized_survives_init(self):
        stock = self._stock()
        tmpl = self._tmpl()
        tmpl.write({'content': 'my text'})
        tmpl.write({'default_content': 'old stock'})
        with self.assertLogs(LOGGER, level='WARNING'):
            self._load('init')
        self.assertEqual(tmpl.content, 'my text')
        self.assertEqual(tmpl.default_content, stock)

    def test_uncustomized_follows_stock(self):
        stock = self._stock()
        tmpl = self._tmpl()
        tmpl.write({'content': 'old stock', 'default_content': 'old stock'})
        self.assertFalse(tmpl.is_customized)
        self._load('update')
        self.assertEqual(tmpl.content, stock)
        self.assertEqual(tmpl.default_content, stock)

    def test_kept_content_logs_warning(self):
        self._stock()
        tmpl = self._tmpl()
        tmpl.write({'content': 'my text'})
        tmpl.write({'default_content': 'old stock'})
        with self.assertLogs(LOGGER, level='WARNING') as logs:
            self._load('update')
        self.assertTrue(any(tmpl.key in line for line in logs.output))
        self.assertEqual(tmpl.content, 'my text')

    def test_unchanged_stock_logs_no_warning(self):
        self._stock()
        tmpl = self._tmpl()
        tmpl.write({'content': 'my text'})
        with self.assertNoLogs(LOGGER, level='WARNING'):
            self._load('update')
        self.assertEqual(tmpl.content, 'my text')

    def test_end_of_update_delete_keeps_customized(self):
        Template = self.env['connect.freeswitch.template']
        Imd = self.env['ir.model.data']
        custom = Template.create({
            'key': 'zz_custom', 'name': 'Custom', 'section': 'directory',
            'content': 'mine', 'default_content': 'stock'})
        plain = Template.create({
            'key': 'zz_plain', 'name': 'Plain', 'section': 'directory',
            'content': 'stock', 'default_content': 'stock'})
        imds = {}
        for rec in (custom, plain):
            imds[rec.key] = Imd.create({
                'module': 'connect_freeswitch', 'name': 'tmpl_' + rec.key,
                'model': rec._name, 'res_id': rec.id, 'noupdate': False})
        self.assertTrue(custom.is_customized)
        self.assertFalse(plain.is_customized)
        # Everything else in the module counts as loaded, never an empty set.
        others = Imd.search([('module', '=', 'connect_freeswitch'),
                             ('id', 'not in', [i.id for i in imds.values()])])
        self.assertTrue(others)
        self.registry.loaded_xmlids.update(
            '%s.%s' % (i.module, i.name) for i in others)
        with self.assertLogs(IMD_LOGGER, level='WARNING') as logs:
            Imd._process_end(['connect_freeswitch'])
        self.assertTrue(any('zz_custom' in line for line in logs.output))
        self.assertTrue(custom.exists())
        self.assertTrue(imds['zz_custom'].exists())
        self.assertTrue(imds['zz_custom'].noupdate)
        self.assertFalse(plain.exists())

    def test_premigration_idempotent(self):
        path = os.path.join(
            get_module_path('connect_freeswitch'),
            'migrations', '19.0.2.1.12', 'pre-migration.py')
        spec = importlib.util.spec_from_file_location('fs_premig', path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        imd = self.env['ir.model.data'].search([
            ('module', '=', 'connect_freeswitch'),
            ('model', '=', 'connect.freeswitch.template')])
        self.assertTrue(imd)
        imd.write({'noupdate': True})
        self.env.flush_all()
        for _i in range(2):
            mod.migrate(self.env.cr, '19.0.2.1.11')
            imd.invalidate_recordset()
            self.assertFalse(any(imd.mapped('noupdate')))

    def test_data_file_content_equals_default(self):
        path = os.path.join(get_module_path('connect_freeswitch'), DATA_FILE)
        with open(path, encoding='utf-8') as fh:
            raw = fh.read()
        from lxml import etree
        root = etree.fromstring(raw.encode('utf-8'))
        records = root.xpath("//record[@model='connect.freeswitch.template']")
        self.assertTrue(records)
        for rec in records:
            vals = {f.get('name'): f.text or '' for f in rec.findall('field')}
            self.assertIn('content', vals, rec.get('id'))
            self.assertIn('default_content', vals, rec.get('id'))
            self.assertEqual(vals['content'], vals['default_content'], rec.get('id'))
