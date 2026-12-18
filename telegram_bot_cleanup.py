"""One-off: undo what an attacker set on the Telegram bot while they held its token.

The bot's token leaked in December 2026 and someone put a casino link on the
bot's profile. The token was revoked, but the text stayed. Telegram lets a bot
hold a separate name, about text and intro for each language, and shows the
one for the reader's language first, so clearing the default text in the app
left the attacker's English text in place.

This script, run with the new TELEGRAM_BOT_TOKEN:
  - clears every per-language name, about text, intro and command list
  - sets the default about text and intro to ours
  - removes any webhook (the site never uses one, so a webhook would send
    messages people write to the bot to someone else's server)
  - resets the chat menu button, in case it was pointed at a mini app

It never prints the token.

    python telegram_bot_cleanup.py            # make the changes
    python telegram_bot_cleanup.py --dry-run  # only report what it finds
"""
import argparse
import os
import sys
import time

import requests

ABOUT_TEXT = 'Premium Best Bets From The Form Analyst.'
INTRO_TEXT = 'Premium Best Bets From The Form Analyst.'

# Every two-letter language code Telegram accepts (ISO 639-1).
LANGUAGE_CODES = (
    'aa ab ae af ak am an ar as av ay az ba be bg bh bi bm bn bo br bs ca ce ch '
    'co cr cs cu cv cy da de dv dz ee el en eo es et eu fa ff fi fj fo fr fy ga '
    'gd gl gn gu gv ha he hi ho hr ht hu hy hz ia id ie ig ii ik io is it iu ja '
    'jv ka kg ki kj kk kl km kn ko kr ks ku kv kw ky la lb lg li ln lo lt lu lv '
    'mg mh mi mk ml mn mr ms mt my na nb nd ne ng nl nn no nr nv ny oc oj om or '
    'os pa pi pl ps pt qu rm rn ro ru rw sa sc sd se sg si sk sl sm sn so sq sr '
    'ss st su sv sw ta te tg th ti tk tl tn to tr ts tt tw ty ug uk ur uz ve vi '
    'vo wa wo xh yi yo za zh zu'
).split()


class Bot:
    def __init__(self, token, session=None):
        self._base = f'https://api.telegram.org/bot{token}/'
        self._session = session or requests.Session()

    def call(self, method, **params):
        """Call one Bot API method. Waits and retries when Telegram says slow down."""
        for _ in range(5):
            response = self._session.post(self._base + method, json=params, timeout=20)
            body = response.json()
            if body.get('ok'):
                return body.get('result')
            retry = (body.get('parameters') or {}).get('retry_after')
            if body.get('error_code') == 429 and retry:
                time.sleep(int(retry) + 1)
                continue
            raise RuntimeError(f"{method} failed: {body.get('error_code')} {body.get('description')}")
        raise RuntimeError(f'{method} failed: still rate limited')


def clean(bot, dry_run=False, pause=0.05):
    """Find and undo the changes. Returns a list of what was found."""
    found = []

    me = bot.call('getMe')
    print(f"Bot: @{me.get('username')}")

    hook = bot.call('getWebhookInfo') or {}
    if hook.get('url'):
        found.append(f"webhook set to {hook['url']}")
        if not dry_run:
            bot.call('deleteWebhook', drop_pending_updates=True)

    menu = bot.call('getChatMenuButton') or {}
    if menu.get('type') not in (None, 'default', 'commands'):
        found.append(f"menu button: {menu}")
        if not dry_run:
            bot.call('setChatMenuButton', menu_button={'type': 'default'})

    for lang in LANGUAGE_CODES:
        name = (bot.call('getMyName', language_code=lang) or {}).get('name')
        about = (bot.call('getMyShortDescription', language_code=lang) or {}).get('short_description')
        intro = (bot.call('getMyDescription', language_code=lang) or {}).get('description')
        commands = bot.call('getMyCommands', language_code=lang) or []
        if name:
            found.append(f'[{lang}] name: {name}')
            if not dry_run:
                bot.call('setMyName', language_code=lang, name='')
        if about:
            found.append(f'[{lang}] about: {about}')
            if not dry_run:
                bot.call('setMyShortDescription', language_code=lang, short_description='')
        if intro:
            found.append(f'[{lang}] intro: {intro}')
            if not dry_run:
                bot.call('setMyDescription', language_code=lang, description='')
        if commands:
            found.append(f'[{lang}] commands: {commands}')
            if not dry_run:
                bot.call('deleteMyCommands', language_code=lang)
        time.sleep(pause)

    commands = bot.call('getMyCommands') or []
    if commands:
        found.append(f'[default] commands: {commands}')
        if not dry_run:
            bot.call('deleteMyCommands')

    about = (bot.call('getMyShortDescription') or {}).get('short_description')
    intro = (bot.call('getMyDescription') or {}).get('description')
    print(f'Default about was: {about!r}')
    print(f'Default intro was: {intro!r}')
    if not dry_run:
        if about != ABOUT_TEXT:
            bot.call('setMyShortDescription', short_description=ABOUT_TEXT)
        if intro != INTRO_TEXT:
            bot.call('setMyDescription', description=INTRO_TEXT)

    return found


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--dry-run', action='store_true', help='report only, change nothing')
    args = parser.parse_args()

    token = os.environ.get('TELEGRAM_BOT_TOKEN')
    if not token:
        print('TELEGRAM_BOT_TOKEN is not set')
        return 1

    try:
        found = clean(Bot(token), dry_run=args.dry_run)
    except Exception as exc:  # never let the token reach the logs
        print(f'Telegram cleanup stopped: {str(exc).replace(token, "<token>")}')
        return 1

    verb = 'Found (not changed, dry run)' if args.dry_run else 'Found and cleared'
    print(f'{verb}: {len(found)}')
    for line in found:
        print(f'  {line}')
    if not args.dry_run:
        print(f'Default about and intro set to: {ABOUT_TEXT!r}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
