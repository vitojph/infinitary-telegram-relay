import contextlib
import errno
import http.client
import importlib.util
import io
import os
import subprocess
import tempfile
import traceback
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import URLError

ROOT = Path(__file__).resolve().parents[1]

def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

relay = load('relay')
setup = load('setup')


class SafetyTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = relay.database(self.root / 'relay.sqlite3')
        self.addCleanup(lambda: self.db.close())
        self.message = {'message_id': 51, 'date': 1700000001,
                        'from': {'id': 123456789, 'is_bot': False, 'first_name': 'Alex'},
                        'chat': {'id': 123456789, 'type': 'private'}, 'text': 'pair-code'}

    def test_approved_pairing_requires_exact_private_human_code_once(self):
        code = self.root / 'pairing-code'
        code.write_text('pair-code')
        telegram = Mock()
        for update_id, changes in enumerate(({'text': 'wrong'}, {'forward_origin': {'type': 'user'}},
                                             {'chat': {'id': -100, 'type': 'group'}},
                                             {'from': {'id': 22, 'is_bot': True}}, {'photo': []}), 1):
            relay.process(self.db, telegram, {'update_id': update_id, 'message': {**self.message, **changes}}, code)
            self.assertIsNone(relay.get(self.db, 'user'))
        with patch.object(relay.time, 'time', return_value=1700000000):
            relay.process(self.db, telegram, {'update_id': 10, 'message': self.message}, code)
        self.assertEqual(relay.get(self.db, 'user'), '123456789')
        self.assertEqual(relay.get(self.db, 'chat'), '123456789')
        self.assertFalse(code.exists())
        with patch.object(relay, 'dispatch') as dispatch:
            relay.process(self.db, telegram, {'update_id': 9, 'message': {**self.message, 'text': '/send old'}}, code)
        dispatch.assert_not_called()
        telegram.call.assert_not_called()

    def test_approved_restart_never_replays_durable_attempt(self):
        relay.put(self.db, 'user', 123456789)
        relay.put(self.db, 'chat', 123456789)
        relay.put(self.db, 'paired_at', 1700000000)
        relay.put(self.db, 'paired_update', 10)
        self.db.execute('INSERT INTO attempts VALUES (0, 11, ?, ?)', ('attempting', 1700000001))
        self.db.commit()
        self.db.close()
        self.db = relay.database(self.root / 'relay.sqlite3')
        telegram = Mock()
        update = {'update_id': 11, 'message': {**self.message, 'text': '/send hello'}}
        with patch.object(relay, 'dispatch') as dispatch:
            self.assertTrue(relay.process(self.db, telegram, update, self.root / 'pairing-code'))
            self.db.close()
            self.db = relay.database(self.root / 'relay.sqlite3')
            self.assertTrue(relay.process(self.db, telegram, update, self.root / 'pairing-code'))
        dispatch.assert_not_called()
        self.assertEqual(self.db.execute('SELECT status FROM attempts').fetchone()[0], 'unknown')
        self.assertEqual(telegram.call.call_count, 1)
        self.assertEqual(telegram.call.call_args.args[1]['text'], 'Delivery unknown')

    def test_approved_poll_conflict_stops_and_webhook_never_overridden(self):
        creds = self.root / 'credentials'
        creds.mkdir()
        (creds / 'telegram-token').write_text('123456:example-token')
        env = {'CREDENTIALS_DIRECTORY': str(creds), 'STATE_DIRECTORY': str(self.root)}
        for webhook, side_effect, expected_methods in (({'url': 'https://example.org/hook'}, None, ['getWebhookInfo']),
                                                        ({'url': ''}, relay.TelegramError(409), ['getWebhookInfo', 'getUpdates'])):
            client = Mock()
            client.call.side_effect = [webhook] if side_effect is None else [webhook, side_effect]
            with patch.dict(os.environ, env), patch.object(relay, 'Telegram', return_value=client):
                self.assertEqual(relay.run(), 1)
            self.assertEqual([call.args[0] for call in client.call.call_args_list], expected_methods)
            if side_effect:
                self.assertEqual(client.call.call_args_list[1].args[1], {'timeout': 30, 'allowed_updates': ['message']})

    def test_approved_backoff_and_retry_after(self):
        creds = self.root / 'credentials'
        creds.mkdir()
        (creds / 'telegram-token').write_text('123456:example-token')
        client = Mock()
        client.call.side_effect = [relay.TelegramError(), relay.TelegramError(429, 17), {'url': ''},
                                   relay.TelegramError(), relay.TelegramError(429, 9), relay.TelegramError(409)]
        env = {'CREDENTIALS_DIRECTORY': str(creds), 'STATE_DIRECTORY': str(self.root)}
        with patch.dict(os.environ, env), patch.object(relay, 'Telegram', return_value=client), patch.object(relay.time, 'sleep') as sleep:
            self.assertEqual(relay.run(), 1)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 17, 1, 9])

    def test_approved_six_day_idle_drops_old_offset(self):
        relay.put(self.db, 'offset', 12345)
        relay.put(self.db, 'last_update', 1700000000)
        relay.put(self.db, 'paired_update', 12000)
        self.db.commit()
        creds = self.root / 'credentials'
        creds.mkdir()
        (creds / 'telegram-token').write_text('123456:example-token')
        client = Mock()
        client.call.side_effect = [{'url': ''}, relay.TelegramError(409)]
        with patch.dict(os.environ, {'CREDENTIALS_DIRECTORY': str(creds), 'STATE_DIRECTORY': str(self.root)}), \
             patch.object(relay, 'Telegram', return_value=client), patch.object(relay.time, 'time', return_value=1700000000 + relay.SIX_DAYS):
            self.assertEqual(relay.run(), 1)
        self.assertNotIn('offset', client.call.call_args_list[1].args[1])
        self.assertIsNone(relay.get(self.db, 'paired_update'))
        self.assertEqual(relay.get(self.db, 'epoch'), '1')

    def test_approved_token_not_exposed_by_transport_error(self):
        token = '123456:example-token'
        url = 'https://api.telegram.org/bot' + token + '/getUpdates'
        client = relay.Telegram(token)
        body = io.BytesIO(b'not-json')
        errors = (
            URLError(url),
            urllib.error.HTTPError(url, 502, token, http.client.HTTPMessage(), body),
            http.client.BadStatusLine(token),
        )
        for error in errors:
            with self.subTest(error=type(error).__name__):
                with patch.object(relay.urllib.request, 'urlopen', side_effect=error):
                    with self.assertRaises(relay.TelegramError) as failure:
                        client.call('getUpdates', {'timeout': 30})
                self.assertIsNone(failure.exception.__cause__)
                self.assertTrue(failure.exception.__suppress_context__)
                rendered = ''.join(traceback.format_exception(failure.exception))
                self.assertNotIn(token, rendered)
                self.assertNotIn(token, str(failure.exception))
        self.assertTrue(body.closed)

    def test_approved_malformed_response_is_telegram_error(self):
        class Body:
            def __init__(self, payload):
                self.payload = payload

            def __enter__(self):
                return io.BytesIO(self.payload)

            def __exit__(self, *args):
                return False

        client = relay.Telegram('123456:example-token')
        for payload in (b'[]', b'{"ok": false, "parameters": []}'):
            with self.subTest(payload=payload):
                with patch.object(relay.urllib.request, 'urlopen', return_value=Body(payload)):
                    with self.assertRaises(relay.TelegramError):
                        client.call('getUpdates', {'timeout': 30})

    def test_approved_receipt_honors_retry_after_without_repeating_dispatch(self):
        telegram = Mock()
        telegram.call.side_effect = [relay.TelegramError(429, 13), True]
        with patch.object(relay.time, 'sleep') as sleep:
            relay.receipt(telegram, 123456789, 51, 'delivered')
        sleep.assert_called_once_with(13)
        self.assertEqual(telegram.call.call_count, 2)
        self.assertEqual(telegram.call.call_args.args[1]['text'], 'Delivered to Infinitary')

    def test_approved_setup_writes_private_credential_without_printing_it(self):
        old_umask = os.umask(0o022)
        self.addCleanup(os.umask, old_umask)
        token = '123456:example-token'
        output = io.StringIO()
        with patch.object(setup.Path, 'home', return_value=self.root), \
             patch.object(setup.subprocess, 'run', return_value=Mock(returncode=0)) as run, \
             patch.object(setup.getpass, 'getpass', return_value=token), \
             patch.object(setup.secrets, 'token_urlsafe', return_value='single-use-code'), \
             contextlib.redirect_stdout(output):
            self.assertEqual(setup.main(), 0)
        credential = self.root / '.config/infinitary-telegram-relay/token'
        self.assertEqual(credential.read_text(), token)
        self.assertEqual(credential.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(token, output.getvalue())
        self.assertIn('single-use-code', output.getvalue())
        self.assertEqual((self.root / '.local/state/infinitary-telegram-relay/pairing-code').stat().st_mode & 0o777, 0o600)
        self.assertEqual([c.args[0][0] for c in run.call_args_list], ['/usr/bin/infinitary-axi', 'systemctl', 'systemctl'])
        self.assertNotIn(token, repr(run.call_args_list))

    def test_approved_setup_failure_does_not_retry_service_start(self):
        old_umask = os.umask(0o077)
        self.addCleanup(os.umask, old_umask)
        output = io.StringIO()
        with patch.object(setup.Path, 'home', return_value=self.root), \
             patch.object(setup.getpass, 'getpass', return_value='123456:example-token'), \
             patch.object(setup.subprocess, 'run', side_effect=[Mock(returncode=0), Mock(returncode=0),
                         subprocess.CalledProcessError(1, 'systemctl')]) as run, \
             contextlib.redirect_stderr(output), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(setup.main(), 1)
        self.assertEqual(run.call_count, 3)
        self.assertIn('inspect the relay service', output.getvalue())
        self.assertNotIn('123456:example-token', output.getvalue())

    def test_approved_setup_refusal_leaves_no_relay_files(self):
        result = Mock(returncode=1)
        output = io.StringIO()
        with patch.object(setup.Path, 'home', return_value=self.root), patch.object(setup.subprocess, 'run', return_value=result) as run, \
             patch.object(setup.getpass, 'getpass') as prompt, contextlib.redirect_stderr(output):
            self.assertEqual(setup.main(), 1)
        prompt.assert_not_called()
        self.assertEqual(run.call_count, 1)
        self.assertFalse((self.root / '.config/infinitary-telegram-relay').exists())
        self.assertIn('refused', output.getvalue())

    def test_approved_probe_timeout_leaves_no_relay_files(self):
        output = io.StringIO()
        with patch.object(setup.Path, 'home', return_value=self.root), \
             patch.object(setup.subprocess, 'run', side_effect=subprocess.TimeoutExpired('axi', 15)) as run, \
             patch.object(setup.getpass, 'getpass') as prompt, \
             contextlib.redirect_stderr(output):
            self.assertEqual(setup.main(), 1)
        prompt.assert_not_called()
        self.assertIs(run.call_args.kwargs['stdin'], subprocess.DEVNULL)
        self.assertEqual(run.call_args.kwargs['timeout'], 15)
        self.assertFalse((self.root / '.config/infinitary-telegram-relay').exists())
        self.assertIn('unavailable', output.getvalue())

    def test_approved_echo_fallback_refused_before_token_read(self):
        token = b'123456:example-token\n'
        read_fd, write_fd = os.pipe()
        os.write(write_fd, token)
        os.close(write_fd)
        pipe = os.fdopen(read_fd)
        self.addCleanup(pipe.close)
        real_open = os.open

        def open_no_tty(path, flags, *args, **kwargs):
            if path == '/dev/tty':
                raise OSError(errno.ENXIO, 'No such device or address')
            return real_open(path, flags, *args, **kwargs)

        output = io.StringIO()
        with patch.object(setup.Path, 'home', return_value=self.root), \
             patch.object(setup.subprocess, 'run', return_value=Mock(returncode=0)) as run, \
             patch.object(os, 'open', side_effect=open_no_tty), \
             patch.object(setup.sys, 'stdin', pipe), \
             contextlib.redirect_stderr(output):
            self.assertEqual(setup.main(), 1)
        self.assertEqual(pipe.read(), '123456:example-token\n')
        self.assertFalse((self.root / '.config/infinitary-telegram-relay').exists())
        self.assertFalse((self.root / '.config/systemd/user/infinitary-telegram-relay.service').exists())
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0][0], '/usr/bin/infinitary-axi')
        self.assertNotIn('123456:example-token', output.getvalue())
        self.assertIn('cannot be hidden', output.getvalue())


if __name__ == '__main__':
    unittest.main()
