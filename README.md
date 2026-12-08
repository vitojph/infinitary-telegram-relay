# Infinitary Telegram relay

This relay forwards one explicit message at a time from one private Telegram chat to a running Infinitary app. It is a Linux user service for that app, not a standalone server. It does not start Infinitary, and closing the install session does not keep Infinitary running.

The relay uses one dedicated bot, one human Telegram account, and one private chat. Pairing binds that Telegram account and chat, not a phone. Telegram bot chats are not end-to-end encrypted. The repository contains no bot token and no pairing state.

## Requirements

- Linux with Python 3, including SQLite and TLS.
- A systemd user manager that supports `LoadCredential=`.
- A running Infinitary app on the owner's computer, with its command at `/usr/bin/infinitary-axi`.
- Working outbound HTTPS to Telegram.
- One dedicated bot and one poller. Do not attach a webhook or a second poller.

Other operating systems, extra bots, extra chats, replies, attachments, and cards are out of scope.

## Create the bot

1. Open [@BotFather](https://core.telegram.org/bots/tutorial) and send `/newbot`.
2. Keep the token for the hidden prompt only. Do not put it in a shell argument, an environment variable, a file you share, or a log.

## Enable the Infinitary command

In Infinitary, turn on **Settings → Integrations → Infinitary command**. The first time that switch is enabled, Infinitary also enables the Inbox rule. This relay does not use Inbox notes. It sends text with `say`.

Leave the switch as you found it if something else already depends on it.

## Install from an existing SSH session

Install as the Linux user who runs Infinitary. Do not use `sudo`.

Allocate a terminal so the token prompt can hide input:

```sh
ssh -t USER@HOST
```

Stop if either of these fails, and use that user's desktop session instead:

```sh
systemctl --user is-active default.target
/usr/bin/infinitary-axi api list --reads --limit 1 --json
```

The first command must print `active`. The second must exit 0. Then clone this repository and run the helper from that clone:

```sh
python3 setup.py
```

Enter the token at the prompt. The helper stops without writing files or starting the service if it cannot hide that input. It also stops if the owner command is missing or refused, and it refuses to overwrite an existing install.

The helper installs the relay and the user unit, starts the unit, and prints a one-time pairing code. It does not enable lingering. Whether the user service remains active after you log out depends on the host's user-manager policy. Closing SSH does not keep the Infinitary app running.

If setup fails after it has created files, inspect the user service before retrying. A service start may have succeeded even when the helper reported an error. Do not create a second poller, and do not replace a webhook. The relay stops when a webhook or another poller is already active.

## Pair and send

Send the exact one-time code by itself to the bot in a private chat. Pairing is silent: the bot does not reply. The code binds the Telegram account and chat that sent it.

Then send a separate message:

```text
/send Hello from Telegram
```

Success is one fixed receipt in Telegram and one message in Infinitary. `Delivered to Infinitary` means Infinitary accepted the text. It does not mean Infinitary replied. The relay never sends responses, files, cards, or approval controls.

`Delivery unknown` means the outcome is uncertain. The relay does not send that message again. Check Infinitary before you send another one. A missing receipt does not mean the message was not delivered; the receipt itself can be lost. When the owner command is unavailable, Telegram keeps the update, for at most 24 hours, and the relay retries it only while it is still pending there.

Other text, forwarded messages, attachments, other users, and other chats do not reach Infinitary.

## Diagnose

```sh
systemctl --user status infinitary-telegram-relay.service
journalctl --user -u infinitary-telegram-relay.service
```

Do not share tokens, pairing codes, or raw logs.

Check these cases before sending again:

- Infinitary is switched off or not running. The relay cannot deliver until the owner command answers.
- A webhook or another poller is set on the same bot. The relay stops rather than taking over that bot.
- The receipt is missing or says `Delivery unknown`. Look in Infinitary first. An uncertain delivery is not replayed.

## Remove the relay

This removes only the relay. It does not undo a message already delivered, and it does not purge Inbox notes.

1. Disable and stop the user unit:

   ```sh
   systemctl --user disable --now infinitary-telegram-relay.service
   ```

2. Remove only these paths, if they exist:

   - `~/.config/systemd/user/infinitary-telegram-relay.service`
   - `~/.config/infinitary-telegram-relay`
   - `~/.local/share/infinitary-telegram-relay`
   - `~/.local/state/infinitary-telegram-relay`

3. Reload the user manager:

   ```sh
   systemctl --user daemon-reload
   ```

4. Revoke the dedicated token in BotFather.
5. Turn off **Settings → Integrations → Infinitary command** only if you enabled it for this relay and nothing else uses it.

## Checks

From a clone, with no real bot and no live pairing data:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -W error::ResourceWarning -m unittest discover -s tests -v
systemd-analyze --user verify infinitary-telegram-relay.service
```

These checks do not contact Telegram and do not deliver a message to Infinitary.

## License

MIT. See [LICENSE](LICENSE).
