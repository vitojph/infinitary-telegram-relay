import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('relay', Path(__file__).resolve().parents[1] / 'relay.py')
relay = importlib.util.module_from_spec(spec)
spec.loader.exec_module(relay)


class RelayTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = relay.database(self.root / 'relay.sqlite3')
        self.addCleanup(self.db.close)
        relay.put(self.db, 'user', 123456789)
        relay.put(self.db, 'chat', 123456789)
        relay.put(self.db, 'paired_at', 1700000000)
        self.db.commit()
        self.message = {'message_id': 1, 'date': 1700000001,
                        'from': {'id': 123456789, 'is_bot': False, 'first_name': 'Alex'},
                        'chat': {'id': 123456789, 'type': 'private', 'first_name': 'Alex'},
                        'text': '/send hello --task $(echo test)'}

    def test_approved_explicit_filter(self):
        self.assertEqual(relay.accepted(self.message, 123456789, 123456789), 'hello --task $(echo test)')
        for override in ({'text': 'hello'}, {'text': '/send '}, {'forward_origin': {'type': 'hidden_user'}},
                         {'photo': []}, {'chat': {'id': 3, 'type': 'group'}},
                         {'from': {'id': 2, 'is_bot': False}}):
            with self.subTest(override=override):
                self.assertIsNone(relay.accepted({**self.message, **override}, 123456789, 123456789))

    def test_approved_argv_and_no_replay(self):
        update = {'update_id': 1001, 'message': self.message}
        telegram = unittest.mock.Mock()
        with patch.object(relay, 'probe', return_value=True), patch.object(relay.subprocess, 'run') as run:
            run.return_value.returncode = 0
            self.assertTrue(relay.process(self.db, telegram, update, self.root / 'pair'))
            self.assertTrue(relay.process(self.db, telegram, update, self.root / 'pair'))
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0], ['/usr/bin/infinitary-axi', 'say', '--json', '--', 'hello --task $(echo test)'])
        self.assertEqual(self.db.execute('SELECT status FROM attempts').fetchone(), ('delivered',))
        self.assertEqual(telegram.call.call_args.args[1]['text'], 'Delivered to Infinitary')

    def test_approved_interruption_is_unknown_without_replay(self):
        self.db.execute('INSERT INTO attempts VALUES (?, ?, ?, ?)', (0, 1001, 'attempting', 1700000001))
        self.db.commit()
        telegram = unittest.mock.Mock()
        with patch.object(relay, 'dispatch') as dispatch:
            self.assertTrue(relay.process(self.db, telegram, {'update_id': 1001, 'message': self.message}, self.root / 'pair'))
        dispatch.assert_not_called()
        self.assertEqual(self.db.execute('SELECT status FROM attempts').fetchone(), ('unknown',))
        self.assertEqual(telegram.call.call_args.args[1]['text'], 'Delivery unknown')

    def test_approved_unavailable_probe_leaves_attempt_pending(self):
        with patch.object(relay, 'probe', return_value=False):
            self.assertFalse(relay.process(self.db, unittest.mock.Mock(), {'update_id': 1001, 'message': self.message}, self.root / 'pair'))
        self.assertEqual(self.db.execute('SELECT count(*) FROM attempts').fetchone()[0], 0)


if __name__ == '__main__':
    unittest.main()
