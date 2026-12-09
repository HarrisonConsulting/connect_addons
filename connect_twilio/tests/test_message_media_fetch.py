# -*- coding: utf-8 -*-
"""Carrier media is fetched hop by hop over https from trusted hosts only. No HTTP leaves the test."""
from unittest.mock import MagicMock, patch
from urllib.parse import urlparse

import requests

from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged

from odoo.addons.connect.models.media_fetch import fetch_trusted_media, safe_content_type

PNG = b'\x89PNG\r\n\x1a\nfetch-image'
FIRST = 'https://api.twilio.com/2010-04-01/Accounts/AC1/Messages/MM1/Media/ME1'
GET = 'odoo.addons.connect.models.media_fetch.requests.get'


def _response(status=200, headers=None, chunks=(PNG,)):
    response = MagicMock(status_code=status, headers=dict(headers or {}))
    response.__enter__.return_value = response
    response.iter_content.return_value = list(chunks)
    return response


@tagged('post_install', '-at_install')
class TestMessageMediaFetch(TransactionCase):

    def setUp(self):
        super().setUp()
        icp = self.env['ir.config_parameter'].sudo()
        icp.set_param('connect_twilio.account_sid', 'ACfetch')
        icp.set_param('connect_twilio.auth_token', 'token')
        self.settings = self.env['connect.settings'].sudo()

    def test_credentials_stay_with_the_first_host_across_a_redirect(self):
        hops = [
            _response(302, {'Location': 'https://media.twilio.com/ME1'}),
            _response(302, {'Location': 'https://media.twilio.com/ME1b'}),
            _response(200, {'Content-Type': 'image/png', 'Content-Length': str(len(PNG))}),
        ]
        with patch(GET, side_effect=hops) as get:
            content, content_type = fetch_trusted_media(self.settings, FIRST)
        self.assertEqual((content, content_type), (PNG, 'image/png'))
        auths = [call.kwargs['auth'] for call in get.call_args_list]
        self.assertEqual(auths, [('ACfetch', 'token'), None, None])
        for call in get.call_args_list:
            self.assertFalse(call.kwargs['allow_redirects'])

    def test_a_redirect_to_an_untrusted_host_is_refused_before_a_request(self):
        with patch(GET, side_effect=[_response(302, {'Location': 'https://evil.test/x'})]) as get:
            with self.assertRaises(UserError):
                fetch_trusted_media(self.settings, FIRST)
        self.assertEqual(get.call_count, 1)

    def test_a_redirect_to_plain_http_is_refused(self):
        with patch(GET, side_effect=[_response(302, {'Location': 'http://media.twilio.com/x'})]):
            with self.assertRaises(UserError):
                fetch_trusted_media(self.settings, FIRST)

    def test_a_redirect_loop_stops(self):
        loop = [_response(302, {'Location': FIRST}) for _hop in range(10)]
        with patch(GET, side_effect=loop):
            with self.assertRaisesRegex(ValueError, 'too many times'):
                fetch_trusted_media(self.settings, FIRST)

    def test_a_short_body_fails_the_size_check(self):
        short = _response(200, {'Content-Type': 'image/png', 'Content-Length': '999'})
        with patch(GET, return_value=short):
            with self.assertRaisesRegex(ValueError, 'announced'):
                fetch_trusted_media(self.settings, FIRST)

    def test_errors_name_a_host_and_a_status_only(self):
        signed = FIRST + '?X-Amz-Signature=secret'
        with patch(GET, return_value=_response(403)):
            with self.assertRaises(ValueError) as caught:
                fetch_trusted_media(self.settings, signed)
        self.assertEqual(str(caught.exception), 'Carrier host api.twilio.com answered HTTP 403')

    def test_only_safe_announced_types_are_kept(self):
        self.assertEqual(safe_content_type('Image/PNG; charset=x'), 'image/png')
        self.assertEqual(safe_content_type('audio/mpeg'), 'audio/mpeg')
        self.assertEqual(safe_content_type('application/pdf'), 'application/pdf')
        for unsafe in ('text/html', 'image/svg+xml', 'audio/x/y', '', None):
            self.assertEqual(safe_content_type(unsafe), 'application/octet-stream', unsafe)

    def test_the_real_redirect_hosts_are_trusted_and_get_no_credentials(self):
        secured = 'https://mms.twiliocdn.com/AC1/ME1'
        unsecured = 'https://s3-external-1.amazonaws.com/media.twiliocdn.com/AC1/ME1'
        for url in (secured, unsecured):
            self.assertTrue(self.settings._is_trusted_media_url(url), url)
            self.assertIsNone(self.settings._get_media_auth(url), url)

    def test_look_alike_and_foreign_buckets_are_not_trusted(self):
        for url in (
                'https://s3-external-1.amazonaws.com/other-bucket/ME1',
                'https://twiliocdn.com.evil.test/ME1',
                'https://eviltwiliocdn.com/ME1',
                'http://mms.twiliocdn.com/ME1',
                'https://user:pw@mms.twiliocdn.com/ME1'):
            self.assertFalse(self.settings._is_trusted_media_url(url), url)

    def test_dot_segments_never_pass_the_trust_check(self):
        base = 'https://s3-external-1.amazonaws.com/media.twiliocdn.com/'
        for url in (
                base + '../evil-bucket/x',
                base + '%2e%2e/evil-bucket/x',
                base + '%2E%2E/evil-bucket/x',
                base + '.%2e/evil-bucket/x',
                base + '%252e%252e/evil-bucket/x',
                base + './x',
                base + 'AC1/../../evil-bucket/x',
                'https://mms.twiliocdn.com/AC1/../x',
                'https://api.twilio.com/2010-04-01/%2e%2e/x'):
            self.assertFalse(self.settings._is_trusted_media_url(url), url)

    def test_a_trusted_url_is_fetched_from_the_path_that_was_checked(self):
        url = 'https://s3-external-1.amazonaws.com/media.twiliocdn.com/AC1/ME1?sig=x'
        self.assertTrue(self.settings._is_trusted_media_url(url))
        sent = requests.Request('GET', url).prepare().url
        self.assertEqual(urlparse(sent).path, urlparse(url).path)
        self.assertTrue(self.settings._is_trusted_media_url(sent))
        sneaky = 'https://s3-external-1.amazonaws.com/media.twiliocdn.com/../evil-bucket/x'
        self.assertEqual(urlparse(requests.Request('GET', sneaky).prepare().url).path, '/evil-bucket/x')
        self.assertFalse(self.settings._is_trusted_media_url(sneaky))

    def test_a_redirect_with_dot_segments_is_refused_before_any_fetch(self):
        hops = [
            _response(302, {'Location': 'https://s3-external-1.amazonaws.com/media.twiliocdn.com/../evil/x'}),
        ]
        with patch(GET, side_effect=hops) as get:
            with self.assertRaises(UserError):
                fetch_trusted_media(self.settings, FIRST)
        self.assertEqual(get.call_count, 1)

    def test_twilio_media_redirect_to_its_cdn_is_followed_without_credentials(self):
        hops = [
            _response(302, {'Location': 'https://mms.twiliocdn.com/AC1/ME1'}),
            _response(302, {
                'Location': 'https://s3-external-1.amazonaws.com/media.twiliocdn.com/AC1/ME1?sig=x'}),
            _response(200, {'Content-Type': 'image/png', 'Content-Length': str(len(PNG))}),
        ]
        with patch(GET, side_effect=hops) as get:
            content, content_type = fetch_trusted_media(self.settings, FIRST)
        self.assertEqual((content, content_type), (PNG, 'image/png'))
        self.assertEqual(
            [call.kwargs['auth'] for call in get.call_args_list], [('ACfetch', 'token'), None, None])

    def test_twilio_can_delete_message_media(self):
        self.assertTrue(self.settings._provider_can_delete_media())
