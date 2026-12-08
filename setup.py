#!/usr/bin/env python3
"""Owner-session installation and activation for the private relay."""
import getpass
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import warnings


def main():
    home = Path.home()
    source = Path(__file__).resolve().parent
    config = home / '.config/infinitary-telegram-relay'
    data = home / '.local/share/infinitary-telegram-relay'
    state = home / '.local/state/infinitary-telegram-relay'
    unit = home / '.config/systemd/user/infinitary-telegram-relay.service'
    try:
        probe = subprocess.run(['/usr/bin/infinitary-axi', 'api', 'list', '--reads', '--limit', '1', '--json'],
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired):
        print('Owner command probe unavailable; no files were changed.', file=sys.stderr)
        return 1
    if probe.returncode:
        print('Owner command probe refused; no files were changed.', file=sys.stderr)
        return 1
    if any(path.exists() for path in (config, data, state, unit)):
        print('Relay files already exist; stop rather than overwrite them.', file=sys.stderr)
        return 1
    # GetPassWarning is raised before the echo fallback reads. Treat it as fatal
    # so a token is never typed into a visible prompt or written to disk.
    with warnings.catch_warnings():
        warnings.simplefilter('error', getpass.GetPassWarning)
        try:
            token = getpass.getpass('Dedicated Telegram bot token: ').strip()
        except getpass.GetPassWarning:
            print('Token input cannot be hidden; no files were changed.', file=sys.stderr)
            return 1
    if not token or '\n' in token:
        print('A token is required.', file=sys.stderr)
        return 1
    os.umask(0o077)
    for path in (config, data, state, unit.parent):
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    (config / 'token').write_text(token)
    shutil.copyfile(source / 'relay.py', data / 'relay.py')
    shutil.copyfile(source / 'infinitary-telegram-relay.service', unit)
    code = secrets.token_urlsafe(24)
    (state / 'pairing-code').write_text(code)
    try:
        subprocess.run(['systemctl', '--user', 'daemon-reload'], check=True)
        subprocess.run(['systemctl', '--user', 'enable', '--now', 'infinitary-telegram-relay.service'], check=True)
    except (OSError, subprocess.CalledProcessError):
        print('Setup stopped; inspect the relay service and remove its files before retrying.', file=sys.stderr)
        return 1
    print('Send this one-time code to the dedicated bot in a private chat:')
    print(code)
    return 0


if __name__ == '__main__':
    sys.exit(main())
