# -*- coding: utf-8 -*-

import base64
from types import SimpleNamespace
from unittest.mock import patch
from xml.etree import ElementTree

from werkzeug.exceptions import NotFound

from odoo.exceptions import AccessError
from odoo.tests import TransactionCase, tagged

from odoo.addons.connect_grandstream.controllers import screensaver
from odoo.addons.connect_grandstream.controllers.screensaver import (
    ALLOWLIST_PARAM,
    GrandstreamScreensaver,
)

TINY_JPEG = base64.b64decode(
    '/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0a'
    'HBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/wAALCAABAAEBAREA/8QAHwAAAQUBAQEB'
    'AQEAAAAAAAAAAAECAwQFBgcICQoL/9oACAABAAA/APv/2Q=='
)
HOST = 'grp2670.example.test:8069'


@tagged('post_install', '-at_install')
class TestGrandstreamScreensaver(TransactionCase):

    def _playlist(self):
        endpoint = self.env['connect.endpoint'].create({
            'name': 'GRP2670',
            'vendor': 'grandstream',
        })
        attachment = self.env['ir.attachment'].create({
            'name': 'slide.jpg',
            'datas': base64.b64encode(TINY_JPEG),
            'mimetype': 'image/jpeg',
            'type': 'binary',
        })
        slide = self.env['connect.grandstream.slide'].create({
            'endpoint_id': endpoint.id,
            'sequence': 1,
            'attachment_id': attachment.id,
        })
        return endpoint, slide

    def _dispatch(self, method_name, record_id, remote_addr, host=HOST):
        public = self.env(user=self.env.ref('base.public_user'))
        fake = SimpleNamespace(
            env=public,
            httprequest=SimpleNamespace(
                remote_addr=remote_addr,
                scheme='http',
                headers={'Host': host},
            ),
        )
        controller = GrandstreamScreensaver()
        with patch.object(screensaver, 'request', fake):
            return getattr(controller, method_name)(record_id)

    def _capture(self, method_name, record_id, remote_addr, host=HOST):
        with self.assertRaises(NotFound) as caught:
            self._dispatch(method_name, record_id, remote_addr, host)
        return caught.exception

    def test_slide_needs_a_file_the_user_can_read(self):
        _endpoint, slide = self._playlist()
        user = self.env['res.users'].create({
            'name': 'Slide Editor',
            'login': 'grandstream_slide_editor',
            'group_ids': [(6, 0, [
                self.env.ref('base.group_user').id,
                self.env.ref('connect.group_user').id,
            ])],
        })
        hidden = self.env['ir.attachment'].create({
            'name': 'private.jpg',
            'datas': base64.b64encode(TINY_JPEG),
            'mimetype': 'image/jpeg',
            'type': 'binary',
        })
        with self.assertRaises(AccessError):
            slide.with_user(user).write({'attachment_id': hidden.id})

    def test_empty_allowlist_does_not_serve(self):
        endpoint, slide = self._playlist()
        icp = self.env['ir.config_parameter'].sudo()
        slide_model = type(self.env['connect.grandstream.slide'])
        for raw in (None, '', '   '):
            if raw is None:
                icp.search([('key', '=', ALLOWLIST_PARAM)]).unlink()
            else:
                icp.set_param(ALLOWLIST_PARAM, raw)
            with patch.object(
                slide_model, 'search', side_effect=AssertionError('slide search'),
            ):
                denied = self._capture('screensaver', endpoint.id, '203.0.113.10')
                denied_image = self._capture('slide', slide.id, '203.0.113.10')
            missing = self._capture('screensaver', endpoint.id + 100000, '203.0.113.10')
            self.assertEqual(denied.description, missing.description)
            self.assertEqual(denied.description, denied_image.description)

    def test_listed_source_serves_jpeg_on_request_host(self):
        endpoint, slide = self._playlist()
        icp = self.env['ir.config_parameter'].sudo()
        icp.set_param('web.base.url', 'https://odoo.internal.example')
        icp.set_param(ALLOWLIST_PARAM, '198.51.100.8, 203.0.113.10')
        blocked = self._capture('screensaver', endpoint.id, '198.51.100.9')
        missing = self._capture('screensaver', endpoint.id + 100000, '203.0.113.10')
        self.assertEqual(blocked.description, missing.description)
        blocked_image = self._capture('slide', slide.id, '198.51.100.9')
        self.assertEqual(blocked.description, blocked_image.description)

        playlist = self._dispatch('screensaver', endpoint.id, '203.0.113.10')
        body = playlist.get_data()
        self.assertEqual(playlist.status_code, 200)
        self.assertEqual(playlist.mimetype, 'application/xml')
        self.assertIn('no-store', playlist.headers.get('Cache-Control', ''))
        self.assertNotIn(b'odoo.internal.example', body)
        self.assertNotIn(b'web.base.url', body)
        self.assertNotIn(b'access_token', body)
        root = ElementTree.fromstring(body)
        self.assertEqual(root.tag, 'screensaver')
        images = list(root)
        self.assertEqual([element.tag for element in images], ['image'])
        path = images[0].attrib['path']
        self.assertEqual(
            path,
            'http://%s/connect/grandstream/slide/%s' % (HOST, slide.id),
        )
        self.assertNotIn('?', path)

        image = self._dispatch('slide', slide.id, '203.0.113.10')
        self.assertEqual(image.status_code, 200)
        self.assertEqual(image.mimetype, 'image/jpeg')
        self.assertEqual(image.get_data(), TINY_JPEG)
        self.assertIn('no-store', image.headers.get('Cache-Control', ''))
