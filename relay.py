#!/usr/bin/env python3
"""Private, single-chat Telegram-to-Infinitary relay."""
import contextlib
import http.client
import json
import os
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

AXI = '/usr/bin/infinitary-axi'
SIX_DAYS = 6 * 24 * 60 * 60


class TelegramError(Exception):
    def __init__(self, code=0, retry_after=0):
        self.code = code
        self.retry_after = retry_after


class Telegram:
    def __init__(self, token):
        self.url = 'https://api.telegram.org/bot' + token + '/'

    def call(self, method, data):
        request = urllib.request.Request(self.url + method, json.dumps(data).encode(),
                                         {'Content-Type': 'application/json'})
        # An exception that escapes here exits 1, and the unit does not restart that status.
        try:
            with urllib.request.urlopen(request, timeout=40) as response:
                result = json.load(response)
        except urllib.error.HTTPError as exc:
            try:
                with exc:
                    result = json.load(exc)
            except (ValueError, OSError, http.client.HTTPException):
                raise TelegramError(exc.code) from None
        except (OSError, ValueError, http.client.HTTPException):
            raise TelegramError() from None
        if not isinstance(result, dict):
            raise TelegramError()
        if not result.get('ok'):
            parameters = result.get('parameters')
            retry_after = parameters.get('retry_after', 0) if isinstance(parameters, dict) else 0
            raise TelegramError(result.get('error_code', 0), retry_after)
        return result['result']


def database(path):
    db = sqlite3.connect(path)
    db.execute('PRAGMA synchronous=FULL')
    db.execute('CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
    db.execute('CREATE TABLE IF NOT EXISTS attempts (epoch INTEGER NOT NULL, update_id INTEGER NOT NULL, status TEXT NOT NULL, created INTEGER NOT NULL, PRIMARY KEY (epoch, update_id))')
    db.commit()
    return db


def get(db, key, default=None):
    row = db.execute('SELECT value FROM metadata WHERE key=?', (key,)).fetchone()
    return row[0] if row else default


def put(db, key, value):
    db.execute('INSERT OR REPLACE INTO metadata VALUES (?, ?)', (key, str(value)))


def probe():
    try:
        result = subprocess.run([AXI, 'api', 'list', '--reads', '--limit', '1', '--json'],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=15, check=False)
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def accepted(message, user, chat):
    if not isinstance(message, dict) or any(k in message for k in ('photo', 'document', 'video', 'audio', 'voice', 'sticker', 'animation', 'video_note', 'contact', 'location', 'poll', 'forward_origin', 'forward_date')):
        return None
    if any(k in message for k in ('forward_from', 'forward_from_chat', 'forward_sender_name', 'forward_signature')):
        return None
    sender, dest = message.get('from', {}), message.get('chat', {})
    if sender.get('is_bot') is not False or sender.get('id') != user or dest.get('id') != chat or dest.get('type') != 'private':
        return None
    text = message.get('text')
    if not isinstance(text, str) or not text.startswith('/send '):
        return None
    payload = text[6:].strip()
    return payload or None


def dispatch(payload):
    try:
        result = subprocess.run([AXI, 'say', '--json', '--', payload], stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                timeout=60, check=False)
        return 'delivered' if result.returncode == 0 else 'unknown'
    except (OSError, subprocess.TimeoutExpired):
        return 'unknown'


def receipt(telegram, chat, message_id, status):
    text = 'Delivered to Infinitary' if status == 'delivered' else 'Delivery unknown'
    while True:
        try:
            telegram.call('sendMessage', {'chat_id': chat, 'text': text,
                                          'reply_parameters': {'message_id': message_id}})
            return
        except TelegramError as exc:
            if exc.code != 429 or not exc.retry_after:
                return
            time.sleep(exc.retry_after)


def process(db, telegram, update, pairing_file):
    update_id = update['update_id']
    message = update.get('message', {})
    user = get(db, 'user')
    chat = get(db, 'chat')
    if user is None:
        sender, dest = message.get('from', {}), message.get('chat', {})
        text = message.get('text')
        try:
            expected = pairing_file.read_text().strip()
        except OSError:
            expected = ''
        if (expected and isinstance(text, str) and text == expected and
                sender.get('is_bot') is False and isinstance(sender.get('id'), int) and
                dest.get('type') == 'private' and isinstance(dest.get('id'), int) and
                not any(k.startswith('forward_') for k in message) and
                not any(k in message for k in ('photo', 'document', 'video', 'audio', 'voice', 'sticker', 'animation', 'video_note', 'contact', 'location', 'poll'))):
            put(db, 'user', sender['id'])
            put(db, 'chat', dest['id'])
            put(db, 'paired_at', int(time.time()))
            put(db, 'paired_update', update_id)
            db.commit()
            pairing_file.unlink(missing_ok=True)
        return True
    if update_id <= int(get(db, 'paired_update', '-1')) or message.get('date', 0) < int(get(db, 'paired_at', '0')):
        return True
    payload = accepted(message, int(user), int(chat))
    if payload is None:
        return True
    epoch = int(get(db, 'epoch', '0'))
    row = db.execute('SELECT status FROM attempts WHERE epoch=? AND update_id=?', (epoch, update_id)).fetchone()
    if row:
        if row[0] == 'attempting':
            db.execute('UPDATE attempts SET status=? WHERE epoch=? AND update_id=?', ('unknown', epoch, update_id))
            db.commit()
            if 'message_id' in message:
                receipt(telegram, int(chat), message['message_id'], 'unknown')
        return True
    if not probe():
        return False
    db.execute('INSERT INTO attempts VALUES (?, ?, ?, ?)', (epoch, update_id, 'attempting', int(time.time())))
    db.commit()
    status = dispatch(payload)
    db.execute('UPDATE attempts SET status=? WHERE epoch=? AND update_id=?', (status, epoch, update_id))
    db.commit()
    if 'message_id' in message:
        receipt(telegram, int(chat), message['message_id'], status)
    return True


def run():
    credentials = Path(os.environ['CREDENTIALS_DIRECTORY'])
    token = (credentials / 'telegram-token').read_text().strip()
    state = Path(os.environ['STATE_DIRECTORY'])
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with contextlib.closing(database(state / 'relay.sqlite3')) as db:
        return poll(db, Telegram(token), state / 'pairing-code')


def poll(db, telegram, pairing_file):
    if get(db, 'user') is not None:
        pairing_file.unlink(missing_ok=True)
    delay = 1
    while True:
        try:
            if telegram.call('getWebhookInfo', {}).get('url'):
                return 1
            break
        except TelegramError as exc:
            if exc.code == 409:
                return 1
            time.sleep(max(delay, exc.retry_after))
            delay = min(delay * 2, 300)
    delay = 1
    while True:
        last = int(get(db, 'last_update', str(int(time.time()))))
        if int(time.time()) - last >= SIX_DAYS:
            db.execute("DELETE FROM metadata WHERE key IN ('offset', 'paired_update')")
            put(db, 'epoch', int(get(db, 'epoch', '0')) + 1)
            put(db, 'last_update', int(time.time()))
            db.commit()
        args = {'timeout': 30, 'allowed_updates': ['message']}
        offset = get(db, 'offset')
        if offset is not None:
            args['offset'] = int(offset)
        try:
            updates = telegram.call('getUpdates', args)
            delay = 1
            for update in updates:
                if not process(db, telegram, update, pairing_file):
                    time.sleep(10)
                    break
                put(db, 'offset', update['update_id'] + 1)
                put(db, 'last_update', int(time.time()))
                db.commit()
        except TelegramError as exc:
            if exc.code == 409:
                return 1
            time.sleep(max(delay, exc.retry_after))
            delay = min(delay * 2, 300)


if __name__ == '__main__':
    try:
        sys.exit(run())
    except (OSError, sqlite3.Error, KeyError, ValueError, TelegramError):
        sys.exit(1)
