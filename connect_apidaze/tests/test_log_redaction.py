"""Odoo's own log lines carry no bearer, query or number of the script route, and no credential.

Every bearer, session id, nonce, number, key and secret here is invented.
"""
import logging
import time
from unittest.mock import patch
from urllib.parse import urlencode

from odoo.tests import BaseCase, HttpCase, TransactionCase, tagged

from ..tools import log_redaction
from ..tools.log_redaction import LOGGERS, REDACTED, SENSITIVE, Redact, redact
from ..tools.parameters import parameter_key
from ..tools.policy import xml

BEARER = 'b' * 43
SESSION = '11111111-1111-4111-8111-111111111111'
NONCE = 'n' * 43
GATE = 'g' * 43
CALLER = '12025550142'
QUERY = urlencode({'session_id': SESSION, 'destination_number': NONCE, 'gate': GATE,
                   'caller_id_number': CALLER, 'dialed_digits': '427'})
PATH = '/connect_apidaze/xml/7/%s?%s' % (BEARER, QUERY)
PRIVATE = (BEARER, SESSION, NONCE, GATE, CALLER, '427', 'session_id', 'caller_id_number')


def filters_of(name):
    return [item for item in logging.getLogger(name).filters if isinstance(item, Redact)]


@tagged('post_install', '-at_install')
class TestRedact(BaseCase):
    def test_a_request_line_keeps_the_route_and_the_id_and_nothing_else(self):
        line = '127.0.0.1 - - [12/Nov/2026 19:00:00] "GET %s HTTP/1.1" 200 - 3 0.004 0.010' % PATH
        shown = redact(line)
        for private in PRIVATE:
            self.assertNotIn(private, shown)
        self.assertIn('"GET /connect_apidaze/xml/7/%s HTTP/1.1" 200 - 3' % REDACTED, shown)
        self.assertTrue(shown.startswith('127.0.0.1 - - [12/Nov/2026 19:00:00]'))

    def test_every_shape_of_the_route_is_hidden(self):
        for path, expected in (
                ('/connect_apidaze/xml/7/%s' % BEARER, '/connect_apidaze/xml/7/<redacted>'),
                ('/connect_apidaze/xml/7/%s?%s' % (BEARER, QUERY), '/connect_apidaze/xml/7/<redacted>'),
                ('/connect_apidaze/xml/7?%s' % QUERY, '/connect_apidaze/xml/7/<redacted>'),
                ('/connect_apidaze/xml/7', '/connect_apidaze/xml/7/<redacted>'),
                # A bearer in the id's place, or an encoded slash, is still a bearer.
                ('/connect_apidaze/xml/%s' % BEARER, '/connect_apidaze/xml/<redacted>/<redacted>'),
                ('/connect_apidaze/xml/7%%2F%s?%s' % (BEARER, QUERY), '/connect_apidaze/xml/<redacted>/<redacted>'),
                ('/connect_apidaze/xml/abc/%s' % BEARER, '/connect_apidaze/xml/<redacted>/<redacted>')):
            with self.subTest(path=path):
                self.assertEqual(redact('GET ' + path + ' HTTP/1.1'), 'GET ' + expected + ' HTTP/1.1')

    def test_it_is_idempotent_and_leaves_other_text_alone(self):
        once = redact('GET %s HTTP/1.1' % PATH)
        self.assertEqual(redact(once), once)
        for other in ('GET /web/login?db=x HTTP/1.1', 'GET /connect_apidaze/other/7/abc', '', 'xml/7/abc'):
            self.assertEqual(redact(other), other)
        for not_text in (None, 7, b'/connect_apidaze/xml/7/abc', ['/connect_apidaze/xml/7/abc']):
            self.assertIs(redact(not_text), not_text)

    def test_two_paths_in_one_line_are_both_hidden(self):
        shown = redact('%s and %s' % (PATH, PATH.replace('/7/', '/8/')))
        for private in PRIVATE:
            self.assertNotIn(private, shown)
        self.assertEqual(shown.count(REDACTED), 2)
        self.assertIn('/connect_apidaze/xml/8/', shown)


@tagged('post_install', '-at_install')
class TestFilter(BaseCase):
    def record(self, msg, args=()):
        return logging.LogRecord('werkzeug', logging.INFO, __file__, 1, msg, args, None)

    def test_a_message_and_its_text_arguments_are_rewritten(self):
        record = self.record('GET %s from %s', (PATH, '127.0.0.1'))
        self.assertTrue(Redact().filter(record))
        text = record.getMessage()
        for private in PRIVATE:
            self.assertNotIn(private, text)
        self.assertEqual(text, 'GET /connect_apidaze/xml/7/<redacted> from 127.0.0.1')
        self.assertEqual(record.args[1], '127.0.0.1')

    def test_a_path_in_the_message_itself_and_in_a_mapping_argument(self):
        record = self.record('GET %s' % PATH.replace('%', '%%'))
        Redact().filter(record)
        self.assertNotIn(BEARER, record.getMessage())
        mapped = self.record('GET %(path)s', ({'path': PATH},))
        Redact().filter(mapped)
        self.assertNotIn(BEARER, mapped.getMessage())
        self.assertEqual(mapped.getMessage(), 'GET /connect_apidaze/xml/7/<redacted>')

    def test_an_argument_that_is_not_text_is_caught_in_the_finished_line(self):
        class Request:
            def __str__(self):
                return 'GET ' + PATH

        record = self.record('request %s', (Request(),))
        Redact().filter(record)
        for private in PRIVATE:
            self.assertNotIn(private, record.getMessage())
        self.assertIn('/connect_apidaze/xml/7/<redacted>', record.getMessage())

    def test_it_never_drops_a_record_and_leaves_others_alone(self):
        for msg, args in (('plain %s', ('x',)), ('no args', ()), ('bad %s %s', ('one',))):
            record = self.record(msg, args)
            self.assertTrue(Redact().filter(record))
            self.assertEqual((record.msg, record.args), (msg, args))
        record = self.record(PATH.replace('%', '%%') + ' bad %s %s', ('one',))
        self.assertTrue(Redact().filter(record))
        self.assertNotIn(BEARER, str(record.msg))

    def test_install_puts_one_filter_on_each_logger_however_often_it_runs(self):
        self.assertEqual(LOGGERS, ('werkzeug', 'odoo.http', 'odoo.sql_db', 'urllib3.connection',
                                   'urllib3.connectionpool', 'requests.packages.urllib3.connectionpool'))
        for _ in range(3):
            log_redaction.install()
        for name in LOGGERS:
            self.assertEqual(len(filters_of(name)), 1, name)

    def test_install_adds_one_when_none_is_there(self):
        for name in LOGGERS:
            logger = logging.getLogger(name)
            kept = list(logger.filters)
            self.addCleanup(setattr, logger, 'filters', kept)
            logger.filters = [item for item in kept if not isinstance(item, Redact)]
            self.assertEqual(filters_of(name), [])
        log_redaction.install()
        log_redaction.install()
        for name in LOGGERS:
            self.assertEqual(len(filters_of(name)), 1, name)

    def test_importing_the_models_installs_it(self):
        from .. import models
        self.assertTrue(models.log_redaction is log_redaction)
        for name in LOGGERS:
            self.assertEqual(len(filters_of(name)), 1, name)

    def test_lines_emitted_through_the_loggers_are_redacted(self):
        for name in LOGGERS:
            with self.subTest(logger=name), self.assertLogs(name, logging.INFO) as captured:
                logging.getLogger(name).info('127.0.0.1 "GET %s HTTP/1.1" 200 -', PATH)
                logging.getLogger(name).info('GET ' + PATH.replace('%', '%%'))
            self.assertEqual(len(captured.output), 2)
            for line in captured.output:
                for private in PRIVATE:
                    self.assertNotIn(private, line)
                self.assertIn('/connect_apidaze/xml/7/<redacted>', line)

    def test_a_phone_service_request_is_blanked_whole_with_its_exception(self):
        for msg, args in (('GET %s', ('https://host/app-fixture/calls?api_secret=SECRET',)),
                          ('GET https://host/app-fixture/calls?api_secret=SECRET', ()),
                          ('Starting new HTTPS connection', ())):
            record = self.record(msg, args)
            record.exc_info = (Exception, Exception('https://host/app-fixture?api_secret=SECRET'), None)
            self.assertTrue(Redact().filter(record))
            shown = logging.Formatter().format(record)
            for private in ('SECRET', 'app-fixture'):
                self.assertNotIn(private, shown)
            self.assertEqual(shown, SENSITIVE)
            self.assertIsNone(record.exc_info)

    def test_a_credential_parameter_or_a_parameter_write_is_blanked_whole(self):
        for line in ("SELECT value FROM ir_config_parameter WHERE key = 'connect.apidaze.%s.api_key'" % SESSION,
                     "INSERT INTO \"ir_config_parameter\" (\"key\", \"value\") VALUES ('connect.apidaze.x.secret', 'S3')",
                     'UPDATE "ir_config_parameter" SET "value" = \'S3\' WHERE id IN (5)',
                     "update ir_config_parameter set value = 'S3'"):
            with self.subTest(line=line):
                record = self.record('[0.1 ms] query: %s', (line,))
                Redact().filter(record)
                self.assertEqual(record.getMessage(), SENSITIVE)
        for line in ('SELECT value FROM ir_config_parameter WHERE key = %s', "SELECT 'connect.apidaze.x.label'"):
            record = self.record('[0.1 ms] query: %s', (line,))
            Redact().filter(record)
            self.assertEqual(record.getMessage(), '[0.1 ms] query: ' + line)

    def test_a_phone_service_address_in_a_header_warning_is_blanked(self):
        # The warning urllib3 2 writes when an answer's headers do not parse names the whole address.
        name = 'urllib3.connection'
        with self.assertLogs(name, logging.WARNING) as captured:
            logging.getLogger(name).warning('Failed to parse headers (url=%s): %s',
                                            'https://host/app-fixture/calls?api_secret=SECRET', 'bad header')
        self.assertEqual(captured.output, ['WARNING:%s:%s' % (name, SENSITIVE)])

    def test_a_line_that_cannot_be_built_is_judged_on_its_arguments_too(self):
        # A handler prints the message and the arguments apart when the line cannot be built.
        record = self.record('query: %s %s', ('https://host/app-fixture/calls?api_secret=SECRET',))
        self.assertTrue(Redact().filter(record))
        self.assertEqual(logging.Formatter().format(record), SENSITIVE)

    def test_an_exception_naming_the_route_is_rewritten_and_kept(self):
        record = self.record('script failed')
        record.exc_info = (ValueError, ValueError('GET ' + PATH), None)
        Redact().filter(record)
        shown = logging.Formatter().format(record)
        for private in PRIVATE:
            self.assertNotIn(private, shown)
        self.assertIn('ValueError: GET /connect_apidaze/xml/7/<redacted>', shown)
        self.assertTrue(shown.startswith('script failed'))


@tagged('post_install', '-at_install')
class TestCredentialQueries(TransactionCase):
    """Saving a credential through the parameters, with the database logger at DEBUG."""

    def saved_lines(self, value):
        name = parameter_key('22222222-2222-4222-8222-222222222222', 'secret')
        parameters = self.env['ir.config_parameter'].sudo()
        with self.assertLogs('odoo.sql_db', logging.DEBUG) as captured:
            parameters.set_param(name, value)
            self.env.flush_all()
            parameters.set_param(name, value + '-changed')
            self.env.flush_all()
        self.assertTrue([line for line in captured.output if 'ir_config_parameter' in line or SENSITIVE in line],
                        'no query on the parameters was logged, so this proved nothing')
        return captured.output

    def test_a_saved_secret_never_reaches_the_database_log(self):
        lines = self.saved_lines('synthetic-logged-secret')
        for line in lines:
            self.assertNotIn('synthetic-logged-secret', line)
        self.assertGreaterEqual(len([line for line in lines if SENSITIVE in line]), 2, lines)

    def test_the_database_log_names_the_secret_when_no_filter_stands_in_the_way(self):
        # The control: it shows that the capture sees the queries, so the test above can fail.
        logger = logging.getLogger('odoo.sql_db')
        self.addCleanup(setattr, logger, 'filters', list(logger.filters))
        logger.filters = [item for item in logger.filters if not isinstance(item, Redact)]
        lines = self.saved_lines('synthetic-logged-secret')
        self.assertTrue([line for line in lines if 'synthetic-logged-secret-changed' in line], lines)
        self.assertTrue([line for line in lines if "'synthetic-logged-secret'" in line], lines)


@tagged('post_install', '-at_install')
class TestRequestLine(HttpCase):
    """The lines werkzeug itself writes for a real request to the route.

    Odoo renames level 25 to INFO, so a level is always given as logging.INFO: the name 'INFO' would
    make assertLogs wait for level 25 and capture none of werkzeug's lines.
    """

    def without(self, kind):
        """Take every filter of KIND off the loggers until the test ends."""
        for name in LOGGERS:
            logger = logging.getLogger(name)
            self.addCleanup(setattr, logger, 'filters', list(logger.filters))
            logger.filters = [item for item in logger.filters if not isinstance(item, kind)]

    def request_lines(self, logger_name):
        """What LOGGER_NAME wrote while one real request went to the route.

        No carrier is asked and no row is read: the model's callback is answered with a hangup.
        """
        model = type(self.env['connect.apidaze.intent'])
        with self.assertLogs(logger_name, logging.INFO) as captured, patch.object(model, '_callback', return_value=xml()):
            response = self.url_open('/connect_apidaze/xml/7/%s?%s' % (BEARER, QUERY))
            deadline = time.monotonic() + 5.0
            while not any('connect_apidaze' in line for line in list(captured.output)):
                self.assertLess(time.monotonic(), deadline, 'the request was not logged at all, so this proved nothing')
                time.sleep(0.05)
        self.assertEqual(response.status_code, 200)
        return captured.output

    def test_a_real_request_is_logged_by_werkzeug_without_its_secrets(self):
        lines = self.request_lines('werkzeug')
        for line in lines:
            for private in PRIVATE:
                self.assertNotIn(private, line)
        self.assertTrue([line for line in lines if '"GET /connect_apidaze/xml/7/%s HTTP/1.1"' % REDACTED in line], lines)

    def test_werkzeug_names_the_bearer_when_no_filter_stands_in_the_way(self):
        # The control: it shows that the capture sees the request line, so the test above can fail.
        self.without(Redact)
        lines = self.request_lines('werkzeug')
        self.assertTrue([line for line in lines if BEARER in line], lines)
