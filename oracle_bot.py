"""TheFormAnalyst Oracle AI: the always-on Telegram worker.

Its own Railway service, start command `python oracle_bot.py`. It answers one
person only, sends a morning brief and a night review, and (stage 2 on)
watches live prices for the ML's top picks without using any Claude credit.
The website does not depend on it.

Railway variables:
    ORACLE_BOT_TOKEN         Oracle's own Telegram bot (from @BotFather), not the alerts bot
    ORACLE_OWNER_ID          the owner's Telegram user id (default: TELEGRAM_ADMIN_CHAT_ID)
    ANTHROPIC_API_KEY        Claude API credit
    DATABASE_URL, SECRET_KEY, PUNTINGFORM_API_KEY   as on the website
    ORACLE_DAILY_LIMIT_USD   most Claude may cost in a day (default 2)
    ORACLE_MODEL             default claude-opus-5-6
    ORACLE_BRIEF_AT, ORACLE_NIGHT_AT   Melbourne times (default 08:00 and 21:45)

Run:  python oracle_bot.py          # until stopped
      python oracle_bot.py --check  # test the settings, send nothing, spend nothing
"""
import argparse
import base64
import logging
import os
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

import requests

log = logging.getLogger('oracle')

POLL_SECONDS = 25
RACING_WATCH_SECONDS = 120
SPORTS_WATCH_SECONDS = 1800
ALERT_FROM_MINUTES, ALERT_TO_MINUTES = 2, 15
JOB_WINDOW = timedelta(hours=3)          # a job missed by more than this waits for tomorrow
MAX_PHOTO_BYTES = 4_000_000

HELLO = """Hi, I'm Oracle. 👋

I watch your ratings, look into things nobody asked me to, and question your picks. I can't see the future. I'll tell you what I know, what I'm guessing and when I got it wrong.

Just talk to me. Or use:
/brief - a check right now
/record - my paper bets and tipster scores
/ideas - betting ideas I'm testing
/suggestions - changes I'd make to your site
/notes - what I remember
/spend - what I've cost
/stage 2 - switch on more of me (1 to 4)
/bank 1000 - your betting bank
/towin 100 - what you like a bet to win
/pause and /resume - quiet mode
/stop - drop what I'm doing"""

STAGE_WORDS = {1: 'chat, site checks, memory and the morning brief',
               2: 'all that, plus news, bet pricing, edge alerts and tipster scores',
               3: 'all that, plus hunting for ideas, testing them and a night review',
               4: "everything, including reading the site's code and suggesting changes"}


class Telegram:
    def __init__(self, token, owner_id):
        self.token, self.owner_id = token, owner_id

    def call(self, method, wait_seconds=20, **params):
        """Telegram's result, or None. The token is never logged."""
        try:
            response = requests.post(f'https://api.telegram.org/bot{self.token}/{method}', json=params,
                                     timeout=wait_seconds)
            body = response.json()
        except Exception as exc:
            log.warning('Telegram %s failed: %s', method, type(exc).__name__)
            return None
        if not body.get('ok'):
            log.warning('Telegram refused %s: %s', method, body.get('description'))
            return None
        return body['result']

    def send(self, text):
        """Plain text to the owner, split to Telegram's size limit. True when all of it went."""
        text = text.strip()
        ok = bool(text)
        while text:
            cut = len(text) if len(text) <= 4000 else max(text.rfind('\n', 0, 4000), 0) or 4000
            ok = bool(self.call('sendMessage', chat_id=self.owner_id, text=text[:cut],
                                link_preview_options={'is_disabled': True})) and ok
            text = text[cut:].strip()
        return ok

    def photo(self, file_id):
        """A photo as base64 jpeg, or None."""
        info = self.call('getFile', file_id=file_id)
        if not info or info.get('file_size', 0) > MAX_PHOTO_BYTES:
            return None
        try:
            response = requests.get(f"https://api.telegram.org/file/bot{self.token}/{info['file_path']}", timeout=30)
            response.raise_for_status()
        except Exception as exc:
            log.warning('Telegram photo failed: %s', type(exc).__name__)
            return None
        return base64.b64encode(response.content).decode() if response.content[:2] == b'\xff\xd8' else None


def money(value):
    return f'${value:,.2f}'


class Oracle:
    def __init__(self, app, telegram, client):
        self.app, self.telegram, self.client = app, telegram, client
        self.wake, self.stop_job, self.closing = threading.Event(), threading.Event(), threading.Event()
        self.jobs = []                        # 'brief' or 'night', waiting to run
        self.next_racing = self.next_sports = 0.0

    # ── Messages coming in ──────────────────────────────────────────────────

    def take(self, update):
        """Handle one Telegram update. Anyone but the owner is ignored."""
        from sqlalchemy.exc import IntegrityError
        from models import OracleMessage, db
        message = update.get('message') or {}
        sender, chat = (message.get('from') or {}).get('id'), message.get('chat') or {}
        if not message:
            return
        if sender != self.telegram.owner_id or chat.get('type') != 'private':
            log.warning('Ignored a message from Telegram id %s', sender)
            return
        words = (message.get('text') or message.get('caption') or '').strip()
        photos = [p for p in message.get('photo') or [] if p.get('file_size', 0) <= MAX_PHOTO_BYTES]
        if words.startswith('/') and not photos:
            self.telegram.send(self.command(words))
            return
        if not words and not photos:
            self.telegram.send("I can read text and photos. I can't listen to voice notes or open files yet.")
            return
        try:
            db.session.add(OracleMessage(update_id=update['update_id'], role='user', text=words[:8000], status='new',
                                         photo_id=photos[-1]['file_id'] if photos else None))
            db.session.commit()
        except IntegrityError:                # Telegram sent it twice
            db.session.rollback()
            return
        self.wake.set()

    def command(self, words):
        """The free commands: no Claude call."""
        import oracle_store as store
        name, _, rest = words.partition(' ')
        name, rest = name[1:].split('@')[0].lower(), rest.strip().replace('$', '').replace(',', '')
        if name in ('start', 'help'):
            return HELLO
        if name == 'brief':
            self.queue('brief')
            return 'On it. Give me a few minutes.'
        if name == 'record':
            store.settle_picks()
            return store.record_text()
        if name == 'ideas':
            return store.ideas_text()
        if name in ('notes', 'suggestions'):
            rows = store.notes('memory' if name == 'notes' else 'proposal', limit=15)
            return '\n\n'.join(f'#{n.id} {n.title}\n{n.body}' for n in rows) or 'Nothing yet.'
        if name == 'spend':
            s = store.spend_summary()
            return (f"Today: {money(s['today'])} of {money(s['limit'])} US\nThis month: {money(s['month'])} US\n"
                    'My own count. The Claude Console has the exact bill.')
        if name == 'stage':
            if rest in ('1', '2', '3', '4'):
                store.set_state('stage', rest)
            return f'Stage {store.stage()} is on: {STAGE_WORDS[store.stage()]}.\nSend /stage 1, 2, 3 or 4 to change it.'
        if name in ('bank', 'towin'):
            try:
                amount = float(rest)
                assert 1 <= amount <= 10_000_000
            except (ValueError, AssertionError):
                return f'Send a dollar amount, like /{name} {1000 if name == "bank" else 100}'
            store.set_state('bankroll' if name == 'bank' else 'to_win', amount)
            return f"Got it: {'your bank is' if name == 'bank' else 'bets sized to win'} {money(amount)}."
        if name in ('pause', 'resume'):
            store.set_state('paused', '1' if name == 'pause' else '0')
            return ("Quiet mode on. No briefs or alerts, but I'll still answer you." if name == 'pause' else "I'm back.")
        if name == 'stop':
            self.jobs.clear()
            self.stop_job.set()
            return "Dropping what I'm doing."
        return "I don't know that one. Try /help"

    # ── Thinking (its own thread, so commands and price alerts never wait) ──

    def queue(self, job):
        if job not in self.jobs:
            self.jobs.append(job)
        self.wake.set()

    def worker(self):
        while not self.closing.is_set():
            self.wake.wait(5)
            self.wake.clear()
            try:
                with self.app.app_context():
                    while self.work_once():
                        pass
            except Exception:
                log.exception('Oracle worker pass failed')
                time.sleep(5)

    def work_once(self):
        """Answer the oldest waiting message, else do the next job. False when idle."""
        from models import OracleMessage, db
        row = OracleMessage.query.filter_by(status='new').order_by(OracleMessage.id).first()
        if row is None:
            if not self.jobs:
                return False
            self.do_job(self.jobs.pop(0))
            return True
        import oracle_store as store
        row.status = 'working'
        db.session.commit()
        row_id, words, photo_id = row.id, row.text, row.photo_id
        self.telegram.call('sendChatAction', chat_id=self.telegram.owner_id, action='typing')
        photo = self.telegram.photo(photo_id) if photo_id else None
        if photo_id and not photo:
            words += '\n(The photo could not be opened. Say so.)'
        answer = self.ask('chat', words or 'What do you make of this photo?',
                          history=store.recent_chat(before_id=row_id), photo=photo)
        db.session.get(OracleMessage, row_id).status = 'done' if answer else 'failed'
        if answer:
            db.session.add(OracleMessage(role='assistant', text=answer, status='done'))
        db.session.commit()
        return True

    def do_job(self, job):
        import oracle_brain
        import oracle_store as store
        import oracle_tools
        from models import OracleMessage, db
        if job == 'night':
            store.settle_picks()
            oracle_tools.check_all_ideas()
        answer = self.ask(job, oracle_brain.BRIEF if job == 'brief' else oracle_brain.NIGHT,
                          quiet=job == 'night')
        if answer:
            db.session.add(OracleMessage(role='assistant', text=answer, status='done'))
            db.session.commit()

    def ask(self, purpose, prompt, quiet=False, **extra):
        """Think and send the answer. Returns it, or None when there was none to keep."""
        import anthropic
        import oracle_brain
        import oracle_store as store
        from models import User
        self.stop_job.clear()
        problem = None
        try:
            owner = User.query.filter_by(is_admin=True).order_by(User.id).first()
            answer = oracle_brain.think(self.client, owner, purpose, prompt, stop=self.stop_job, **extra)
        except oracle_brain.OutOfBudget as exc:
            problem = (f"I've hit today's spending limit ({money(store.daily_limit())} US). Back after midnight. "
                       'Commands like /record still work.' if str(exc) == 'today' else
                       'That needed more digging than one question is allowed. Try a smaller piece of it.')
        except anthropic.AuthenticationError:
            problem = 'My Claude key was refused. It needs checking on Railway.'
        except anthropic.RateLimitError:
            problem = 'Claude is busy right now. Try me again in a minute.'
        except anthropic.APIStatusError as exc:
            log.error('Claude error %s: %s', exc.status_code, exc.message)
            problem = ('My Claude credit has run out. It needs a top-up in the Claude Console.'
                       if 'credit balance' in str(exc.message).lower() else 'Claude had a problem. Try me again soon.')
        except anthropic.APIConnectionError:
            problem = "I couldn't reach Claude. Try me again soon."
        except Exception:
            log.exception('Oracle could not finish %s', purpose)
            problem = 'Something went wrong on my side. It is in the logs.'
        if problem:
            self.telegram.send(problem)
            return None
        if quiet and answer.strip().strip('.').upper() == 'NOTHING':
            return None
        self.telegram.send({'brief': '☀️ Morning brief\n\n', 'night': '🌙 Night review\n\n'}.get(purpose, '') + answer)
        return answer

    # ── Things it does by itself ────────────────────────────────────────────

    def tick(self, now_utc=None):
        """Start due jobs and look for edges. Called between Telegram polls."""
        import oracle_store as store
        from scoring_integrity import MELBOURNE_TZ
        now_utc = now_utc or datetime.now(timezone.utc)
        if store.paused():
            return
        local = now_utc.astimezone(MELBOURNE_TZ)
        due = [('brief', os.environ.get('ORACLE_BRIEF_AT', '08:00'))]
        if store.stage() >= 3:
            due.append(('night', os.environ.get('ORACLE_NIGHT_AT', '21:45')))
        for job, at in due:
            hour, minute = (int(x) for x in at.split(':'))
            start = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if start <= local < start + JOB_WINDOW and store.claim(f'{job}:{local.date()}'):
                self.queue(job)
        if store.stage() < 2:
            return
        clock = time.monotonic()
        if clock >= self.next_racing and 9 <= local.hour <= 23:
            self.next_racing = clock + RACING_WATCH_SECONDS
            self.racing_alerts(now_utc)
        if clock >= self.next_sports:
            self.next_sports = clock + SPORTS_WATCH_SECONDS
            store.settle_picks()
            self.sports_alerts()

    def racing_alerts(self, now_utc):
        """The ML's top pick at a big enough price, 2-15 minutes before the real jump. Each horse once."""
        import bet_alerts
        import oracle_tools
        from app import _track_from_meeting
        from ladbrokes import match_race_info
        from models import Meeting
        from scoring_integrity import MELBOURNE_TZ
        today = now_utc.astimezone(MELBOURNE_TZ).date()
        starts = {}
        for meeting, race in bet_alerts.races_to_check(Meeting.query.filter(Meeting.date == today).all(), now_utc,
                                                       ALERT_TO_MINUTES):
            try:       # the saved start can be hours early for Perth, so Ladbrokes decides
                start = bet_alerts.ladbrokes_start(match_race_info(
                    _track_from_meeting(meeting), today.isoformat(), race.race_number))
            except Exception as exc:
                log.warning('Start time lookup failed: %s', type(exc).__name__)
                continue
            if start and now_utc + timedelta(minutes=ALERT_FROM_MINUTES) <= start \
                    <= now_utc + timedelta(minutes=ALERT_TO_MINUTES):
                starts[race.id] = start
        if not starts:
            return
        for edge in oracle_tools.racing_edges(today, set(starts)):
            minutes = round((starts[edge['race_id']] - now_utc).total_seconds() / 60)
            self.edge_alert([edge], f'jumps in {minutes} min')

    def sports_alerts(self):
        import oracle_tools
        from models import db
        for fn in (oracle_tools.ufc_edges, oracle_tools.afl_edges):
            try:
                edges = fn()
            except Exception as exc:
                db.session.rollback()
                log.info('%s: nothing to read (%s)', fn.__name__, type(exc).__name__)
                continue
            self.edge_alert(sorted(edges, key=lambda e: -e['edge_pct']))

    def edge_alert(self, edges, when=None):
        """Store each new bet on paper, then send the first five in one message."""
        import oracle_store as store
        new = []
        for e in edges:
            if e['verdict'] != 'bet':
                continue
            where = f"horse{e['horse_id']}" if e.get('horse_id') else f"{e['sport'].lower()}{e['ref_id']}:{e['selection']}"
            if store.add_pick(pick_key=f'oracle:{where}'[:200], tipster='Oracle', sport=e['sport'], event=e['event'][:200],
                              event_date=e['event_date'], selection=e['selection'][:200], odds=e['odds'],
                              bookmaker=e['bookmaker'], chance=e['chance'], horse_id=e.get('horse_id'),
                              ref_id=e.get('ref_id'), source='Edge watch'):
                new.append(e)
        if not new:
            return
        parts = [f"📈 Price looks big ({new[0]['sport']}, on paper)"]
        for e in new[:5]:
            parts.append(f"{e['selection']} at ${e['odds']:.2f} ({e['bookmaker']}, seen {e['price_seen']})\n"
                         f"{e['event']}" + (f', {when}' if when else f", {e['event_date']:%a %d %b}") + '\n'
                         f"Site's chance {e['chance_pct']}%, fair odds ${e['fair_odds']:.2f}\n"
                         f"Skip it under ${e['lowest_odds_to_take']:.2f}\n{store.stake_lines(e)}")
        if len(new) > 5:
            parts.append(f'And {len(new) - 5} more. Ask me for them.')
        parts.append('Unproven. Check the price before you bet.')
        self.telegram.send('\n\n'.join(parts))

    # ── Main loop ───────────────────────────────────────────────────────────

    def recover(self):
        """A message cut off by a restart is not retried by itself, so it can't be paid for twice."""
        from models import OracleMessage, db
        if OracleMessage.query.filter_by(status='working').update({'status': 'failed'}):
            self.telegram.send('I restarted halfway through your last message. Send it again?')
        db.session.commit()

    def run(self):
        thread = threading.Thread(target=self.worker, name='oracle-think', daemon=True)
        with self.app.app_context():
            self.recover()
        thread.start()
        offset = None
        while not self.closing.is_set():
            updates = self.telegram.call('getUpdates', wait_seconds=POLL_SECONDS + 10, timeout=POLL_SECONDS, limit=20,
                                         allowed_updates=['message'], **({'offset': offset} if offset else {}))
            if updates is None:
                time.sleep(5)              # includes the old copy still running during a deploy
            with self.app.app_context():
                from models import db
                for update in updates or []:
                    try:
                        self.take(update)
                    except Exception:
                        db.session.rollback()
                        log.exception('Could not take a message')
                    offset = update['update_id'] + 1
                try:
                    self.tick()
                except Exception:
                    db.session.rollback()
                    log.exception('Oracle tick failed')


def owner_id():
    raw = (os.environ.get('ORACLE_OWNER_ID') or os.environ.get('TELEGRAM_ADMIN_CHAT_ID') or '').strip()
    return int(raw) if raw.isdigit() else None      # a group's id is negative, and Oracle is private


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--check', action='store_true', help='Test the settings. Sends and spends nothing.')
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s', stream=sys.stdout)
    logging.getLogger('httpx').setLevel(logging.WARNING)

    token, owner = os.environ.get('ORACLE_BOT_TOKEN'), owner_id()
    missing = [name for name, value in (('ORACLE_BOT_TOKEN', token), ('ORACLE_OWNER_ID', owner),
                                        ('ANTHROPIC_API_KEY', os.environ.get('ANTHROPIC_API_KEY')),
                                        ('DATABASE_URL', os.environ.get('DATABASE_URL'))) if not value]
    if missing:
        log.error('Oracle cannot start. Missing or wrong: %s', ', '.join(missing))
        return 1
    if token == os.environ.get('TELEGRAM_BOT_TOKEN'):
        log.error('Oracle needs its own bot: ORACLE_BOT_TOKEN is the alerts bot')
        return 1

    import anthropic
    import oracle_tools
    from app import app
    telegram = Telegram(token, owner)
    me = telegram.call('getMe')
    if not me:
        log.error('Telegram did not accept ORACLE_BOT_TOKEN')
        return 1
    with app.app_context():
        reader = oracle_tools.setup_reader(app.config['SQLALCHEMY_DATABASE_URI'])
    log.info('Oracle ready as @%s, read-only database login: %s', me.get('username'), 'yes' if reader else 'NO')
    if args.check:
        return 0
    telegram.call('setMyCommands', commands=[{'command': c, 'description': d} for c, d in (
        ('brief', 'A check right now'), ('record', 'Paper bets and tipster scores'), ('ideas', 'Ideas being tested'),
        ('suggestions', 'Changes suggested for the site'), ('notes', 'What Oracle remembers'), ('spend', 'What Oracle costs'),
        ('stage', 'Switch on more (1 to 4)'), ('pause', 'Quiet mode'), ('resume', 'End quiet mode'), ('stop', 'Drop the current job'),
        ('help', 'All commands'))])
    Oracle(app, telegram, anthropic.Anthropic(timeout=300.0)).run()
    return 0


if __name__ == '__main__':
    sys.exit(main())
