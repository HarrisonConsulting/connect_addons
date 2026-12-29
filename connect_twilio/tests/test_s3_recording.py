# -*- coding: utf-8 -*-
from datetime import datetime, timedelta
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch

from odoo.addons.connect.compat import binary_value
from odoo.addons.connect_twilio.controllers import s3_media
from odoo.tests import HttpCase, tagged
from odoo.tests.common import TransactionCase


class _FakeS3Client:
    """Stand-in for the boto3 client, so the read path is testable offline."""

    def __init__(self):
        self.presigned_calls = []
        self.downloaded = []

    def generate_presigned_url(self, operation, Params=None, ExpiresIn=None):
        self.presigned_calls.append((operation, Params, ExpiresIn))
        return "https://signed.example.com/{}".format(Params["Key"])

    def download_fileobj(self, bucket, key, fileobj):
        self.downloaded.append((bucket, key))
        fileobj.write(b"s3-audio")


@tagged("post_install", "-at_install")
class TestS3Recording(TransactionCase):

    S3_URL = (
        "https://oduist-connect-testbucket.s3.eu-central-1.amazonaws.com"
        "/recordings/AC1/RE1.mp3"
    )

    def setUp(self):
        super().setUp()
        self.settings = self.env["connect.settings"].sudo().search([], limit=1)
        if not self.settings:
            self.settings = self.env["connect.settings"].sudo().with_context(
                no_constrains=True
            ).create({})
        self.settings.write({
            "s3_recordings_enabled": True,
            "aws_s3_bucket_prefix": "oduist-connect-",
            "aws_s3_bucket": "testbucket",
            "aws_region": "eu-central-1",
            "aws_s3_prefix": "recordings",
            "s3_retention_days": 0,
            "proxy_recordings": False,
        })
        self.fake_s3 = _FakeS3Client()
        self.patch(
            type(self.env["connect.settings"]),
            "_get_s3_client",
            lambda records: self.fake_s3,
        )

    def test_proxy_returns_audio_with_download_filename(self):
        self.fake_s3.get_object = lambda **kwargs: {"Body": BytesIO(b"s3-audio")}
        with patch.object(s3_media.http, "request", SimpleNamespace(env=self.env)):
            response = s3_media.ConnectS3Controller()._serve_media(self.S3_URL, 'recording-1')
        self.assertEqual(response.data, b"s3-audio")
        self.assertIn("RE1.mp3", response.headers["Content-Disposition"])

    def test_expired_when_past_retention(self):
        self.settings.write({"s3_retention_days": 30})
        rec = self.env["connect.recording"].create({
            "media_url": self.S3_URL,
            "start_time": datetime.now() - timedelta(days=40),
        })
        self.assertTrue(rec.recording_expired)

    def test_not_expired_within_retention(self):
        self.settings.write({"s3_retention_days": 30})
        rec = self.env["connect.recording"].create({
            "media_url": self.S3_URL,
            "start_time": datetime.now() - timedelta(days=1),
        })
        self.assertFalse(rec.recording_expired)

    def test_expired_widget_says_so(self):
        self.settings.write({"s3_retention_days": 30})
        rec = self.env["connect.recording"].create({
            "media_url": self.S3_URL,
            "start_time": datetime.now() - timedelta(days=40),
        })
        self.assertIn("Recording expired", rec.recording_widget)
        self.assertNotIn("<i>", rec.recording_widget)

    def test_media_src_is_presigned_for_s3(self):
        rec = self.env["connect.recording"].create({"media_url": self.S3_URL})
        src = rec._get_media_src(False)
        self.assertEqual(src, "https://signed.example.com/recordings/AC1/RE1.mp3")
        operation, params, expires = self.fake_s3.presigned_calls[0]
        self.assertEqual(operation, "get_object")
        self.assertEqual(params["Bucket"], "oduist-connect-testbucket")
        self.assertEqual(params["Key"], "recordings/AC1/RE1.mp3")
        self.assertEqual(expires, 3600)

    def test_media_src_falls_through_for_twilio_url(self):
        twilio_url = "https://api.twilio.com/2010-04-01/Accounts/AC1/Recordings/RE1"
        rec = self.env["connect.recording"].create({"media_url": twilio_url})
        self.assertEqual(rec._get_media_src(False), twilio_url)
        self.assertFalse(self.fake_s3.presigned_calls)

    def test_media_src_respects_proxy_setting(self):
        rec = self.env["connect.recording"].create({"media_url": self.S3_URL})
        self.assertEqual(
            rec._get_media_src(True), "/connect/recording/{}".format(rec.id)
        )
        self.assertFalse(self.fake_s3.presigned_calls)

    def test_media_src_falls_through_when_disabled(self):
        self.settings.write({"s3_recordings_enabled": False})
        rec = self.env["connect.recording"].create({"media_url": self.S3_URL})
        self.assertEqual(rec._get_media_src(False), self.S3_URL)
        self.assertFalse(self.fake_s3.presigned_calls)

    def test_fetch_media_downloads_from_s3(self):
        from tempfile import NamedTemporaryFile
        rec = self.env["connect.recording"].create({"media_url": self.S3_URL})
        with NamedTemporaryFile() as temp_file:
            rec._fetch_media_to(temp_file)
            temp_file.flush()
            temp_file.seek(0)
            self.assertEqual(temp_file.read(), b"s3-audio")
        self.assertEqual(
            self.fake_s3.downloaded,
            [("oduist-connect-testbucket", "recordings/AC1/RE1.mp3")],
        )

    def test_twilio_recording_never_expires_from_s3_retention(self):
        self.settings.write({"s3_retention_days": 30})
        twilio_url = "https://api.twilio.com/2010-04-01/Accounts/AC1/Recordings/RE1"
        rec = self.env["connect.recording"].create({
            "media_url": twilio_url,
            "start_time": datetime.now() - timedelta(days=40),
        })
        # Old, but hosted at Twilio: no S3 lifecycle rule ever applied to it.
        self.assertFalse(rec.recording_expired)
        self.assertIn("<audio", rec.recording_widget)

    def test_s3_recording_not_expired_when_s3_disabled(self):
        self.settings.write({"s3_retention_days": 30, "s3_recordings_enabled": False})
        rec = self.env["connect.recording"].create({
            "media_url": self.S3_URL,
            "start_time": datetime.now() - timedelta(days=40),
        })
        self.assertFalse(rec.recording_expired)

    def test_attachment_recording_never_goes_to_s3(self):
        from tempfile import NamedTemporaryFile
        self.settings.write({"s3_retention_days": 30})
        rec = self.env["connect.recording"].create({
            "media_url": self.S3_URL,
            "recording_attachment": binary_value(b"local-audio"),
            "recording_filename": "RE1.wav",
            "start_time": datetime.now() - timedelta(days=40),
        })
        # The attachment wins over an S3-shaped media_url, on every path.
        self.assertEqual(rec._get_media_src(False), rec.get_attachment_media_url())
        with NamedTemporaryFile() as temp_file:
            rec._fetch_media_to(temp_file)
            temp_file.flush()
            temp_file.seek(0)
            self.assertEqual(temp_file.read(), b"local-audio")
        self.assertFalse(rec.recording_expired)
        self.assertFalse(self.fake_s3.presigned_calls)
        self.assertFalse(self.fake_s3.downloaded)

    def _silence(self, media_url):
        import base64
        import io
        import wave
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as writer:
            writer.setnchannels(1)
            writer.setsampwidth(2)
            writer.setframerate(8000)
            writer.writeframes(b"\x7f\x7f" * 8000)
        recording_model = type(self.env["connect.recording"])
        with patch.object(recording_model, "_redaction_spans", autospec=True,
                          return_value=[(0, 500)]):
            rec = self.env["connect.recording"].with_context(
                skip_transcription=True).create({
                    "media_url": media_url,
                    "status": "completed",
                    "recording_attachment": base64.b64encode(buffer.getvalue()),
                })
            rec._redact_stored_audio()
        return rec

    def test_a_recording_whose_object_is_in_our_bucket_is_never_silenced(self):
        rec = self._silence(self.S3_URL)
        self.assertEqual(rec.redaction_state, "failed")
        self.assertEqual(rec.redaction_note, "A kept copy was not overwritten yet")

    def test_a_provider_hosted_recording_is_silenced_from_its_attachment(self):
        rec = self._silence("https://api.twilio.com/2010-04-01/Accounts/AC1/Recordings/RE1")
        self.assertEqual(rec.redaction_state, "silenced")


@tagged("post_install", "-at_install")
class TestS3MediaRoute(HttpCase):

    def test_provider_media_is_proxied_when_s3_recordings_are_off(self):
        """The S3 controller passes the media name through to the core proxy."""
        settings = self.env["connect.settings"].sudo().search([], limit=1)
        if not settings:
            settings = self.env["connect.settings"].sudo().with_context(
                no_constrains=True).create({})
        settings.write({"s3_recordings_enabled": False})
        owner = self.env["res.users"].create({
            "name": "Owner", "login": "s3_route_owner", "password": "s3_route_owner",
            "group_ids": [(6, 0, [self.env.ref("base.group_user").id,
                                  self.env.ref("connect.group_user").id])]})
        recording = self.env["connect.recording"].with_context(
            skip_transcription=True).create({
                "caller_user": owner.id,
                "media_url": "https://api.twilio.com/2010-04-01/Recordings/RE1.mp3",
            })
        self.authenticate("s3_route_owner", "s3_route_owner")
        with patch("odoo.addons.connect.controllers.main.fetch_trusted_media",
                   return_value=(b"ID3audio", "audio/mpeg")):
            response = self.url_open("/connect/recording/%d" % recording.id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"ID3audio")
