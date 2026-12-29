"""Every JavaScript import in this repository names a file, in modules installed here or not."""
import tempfile
from pathlib import Path

import odoo.addons
from odoo.tests import BaseCase, tagged

from .js_imports import broken_imports


@tagged('post_install', '-at_install')
class TestJsImports(BaseCase):

    def test_every_import_names_a_file(self):
        repository = Path(__file__).resolve().parents[2]
        self.assertTrue((repository / 'connect_freeswitch' / '__manifest__.py').is_file())
        self.assertEqual(broken_imports(repository, others=odoo.addons.__path__), [])

    def test_an_import_without_a_file_is_found(self):
        with tempfile.TemporaryDirectory() as root:
            source = Path(root) / 'phone' / 'static' / 'src' / 'phone.js'
            source.parent.mkdir(parents=True)
            (Path(root) / 'phone' / '__manifest__.py').write_text('{}')
            (source.parent / 'dial.js').write_text('export const dial = 1;\n')
            source.write_text(
                'import { dial } from "./dial";\n// import { old } from "./old";\n'
                'import {\n    Brand,\n} from "@phone/brand/brand";\nimport { Component } from "@odoo/owl";\n')
            self.assertEqual(broken_imports(Path(root)), [('phone/static/src/phone.js', '@phone/brand/brand')])
