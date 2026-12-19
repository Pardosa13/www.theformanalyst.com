"""Best Bets in the background: find and store the picks, and send Telegram reminders.

Runs as its own Railway cron service every 5 minutes, whether or not anyone
is logged on. Each run makes a pass about once a minute for a few minutes.
A pass takes every race whose real (Ladbrokes) jump is 1-30 minutes away,
gets the live Ladbrokes prices and runs the Best Bets rules
(app.live_best_bet_picks). The race's saved picks are set to exactly what
fits now, so a horse that drifts out is taken off and the last pass before
the jump decides what is stored.

Telegram (private chat, plus the premium channel when set), Super Bets and LAY bets only:
- a reminder when the jump is 3-10 minutes away, sent once;
- an "OFF" message, once, when a horse already sent drops out before the jump.

Settings (Railway variables):
    TELEGRAM_BOT_TOKEN       the bot that sends the message
    TELEGRAM_ADMIN_CHAT_ID   who gets it (the same chat as the daily-run alerts)
    TELEGRAM_PREMIUM_CHANNEL_ID  a channel that gets the same messages (optional; the bot must be an admin there)
    BET_ALERT_FROM_MINUTES   earliest reminder before the jump (default 3)
    BET_ALERT_TO_MINUTES     latest reminder before the jump (default 10)

Run:  python bet_alerts.py            # passes for about 3 minutes
      python bet_alerts.py --once     # one pass
      python bet_alerts.py --dry-run  # one pass; print the messages, send and save nothing
"""
import argparse
import logging
import os
import sys
from datetime import datetime, timedelta, timezone

import requests

log = logging.getLogger('bet_alerts')

FROM_MINUTES = 3
TO_MINUTES = 10
WATCH_MINUTES = 30       # races this close to the jump have their picks worked out and stored
LAST_CHECK_MINUTES = 1   # no pass touches a race this close to its jump
RUN_SECONDS = 180        # no new pass this long after the run began (startup takes about a minute; the next run is 5 minutes on)
PASS_GAP_SECONDS = 60
FIRST_HOUR, LAST_HOUR = 9, 23   # Melbourne time; no races outside this


def _send_to(token, chat_id, text):
    """One message to one chat. True when Telegram took it."""
    try:
        response = requests.post(f'https://api.telegram.org/bot{token}/sendMessage',
                                 json={'chat_id': chat_id, 'text': text}, timeout=15)
    except Exception as exc:
        # The exception text can contain the URL, and the URL holds the token.
        log.warning('Telegram send to %s failed: %s', chat_id, type(exc).__name__)
        return False
    if not response.ok:
        try:
            reason = response.json().get('description')
        except ValueError:
            reason = response.status_code
        log.warning('Telegram refused the reminder for %s: %s', chat_id, reason)
    return response.ok


def send_telegram(text):
    """Send to TELEGRAM_ADMIN_CHAT_ID and, when set, TELEGRAM_PREMIUM_CHANNEL_ID.

    True when at least one of them took it, so the reminder counts as sent and
    is not sent again.
    """
    token = os.environ.get('TELEGRAM_BOT_TOKEN')
    chats = [c for c in (os.environ.get('TELEGRAM_ADMIN_CHAT_ID'),
                         os.environ.get('TELEGRAM_PREMIUM_CHANNEL_ID')) if c]
    if not token or token.startswith('${{') or not chats:
        log.warning('Telegram: TELEGRAM_BOT_TOKEN or a chat id not set, reminder not sent')
        return False
    results = [_send_to(token, chat_id, text) for chat_id in chats]
    return any(results)


def alert_kinds(pick):
    """Which reminders a pick gets: 'lay', 'super', or none."""
    import best_bet_rules
    if pick['lay']:
        return ['lay']
    if best_bet_rules.is_super_bet([rule.key for rule in pick['rules']]):
        return ['super']
    return []


def message(kind, meeting, race, pick, now_utc, start):
    """start: the real jump time (aware UTC), from Ladbrokes."""
    from scoring_integrity import MELBOURNE_TZ
    horse, lb = pick['horse'], pick['lb']
    track = meeting.track or (meeting.meeting_name or '').split('_', 1)[-1]
    minutes = max(0, round((start - now_utc).total_seconds() / 60))
    jumps = start.astimezone(MELBOURNE_TZ).strftime('%-I:%M%p').lower()
    price = lb.get('ladbrokes_fixed_win_price')
    head = '⭐ SUPER BET' if kind == 'super' else '\U0001f53b LAY BET (bet against it)'
    distance = str(race.distance or '').strip()
    if distance.isdigit():
        distance += 'm'
    lines = [
        f'{head}: jumps in {minutes} min',
        f'{track} R{race.race_number}' + (f' ({distance})' if distance else '') + f', {jumps} Melb time',
        f'{horse.horse_name}' + (f' (barrier {horse.barrier})' if horse.barrier else '')
        + (f' at ${price:.2f}' if price else ''),
        _rules_text(pick),
    ]
    return '\n'.join(lines)


# The Super Bet that fits all three back rules gets its own wording (19 Dec 2026).
TOP_SUPER_KEYS = frozenset({'agree_ml_2to3', 'agree_ml_all3', 'agree_ml_gap'})
TOP_SUPER_RULES_TEXT = ('Rules: \n\n'
                        'Proven Sweet Spot $2-$3 and Machine Learning Model agrees with PFAI and Analyzer Code. '
                        'And horse is 10-20 ML ranking points rated in 1st.')


ALL3_SUPER_KEYS = frozenset({'agree_ml_2to3', 'agree_ml_all3'})
ALL3_SUPER_RULES_TEXT = ('Rules: \n\n'
                         'Sweet Spot $2-$3 and Machine Learning Model agrees with PFAI and Analyzer Code '
                         '(and it is the favourite). These picks are close to break even so far: '
                         'have the form reviewed by a human before betting.')
LAY_WHY_TEXT = ('Why lay it:\n\n'
                'Favourite the Machine Learning Model does NOT rate as the winner, even though 3 or more '
                'of the other ratings (PFAI, Analyzer Code, time, weight-class) have it on top. '
                'Back this horse to lose on Betfair.')


def _rules_text(pick):
    keys = {rule.key for rule in pick['rules']}
    if pick['lay'] and 'lay_fav_ml_other_3of4' in keys:
        return LAY_WHY_TEXT
    if not pick['lay'] and TOP_SUPER_KEYS <= keys:
        return TOP_SUPER_RULES_TEXT
    if not pick['lay'] and keys == ALL3_SUPER_KEYS:
        return ALL3_SUPER_RULES_TEXT
    return 'Rules: ' + '; '.join(rule.short for rule in pick['rules'])


def off_message(kind, meeting, race, horse, now_utc, start):
    from scoring_integrity import MELBOURNE_TZ
    track = meeting.track or (meeting.meeting_name or '').split('_', 1)[-1]
    minutes = max(0, round((start - now_utc).total_seconds() / 60))
    what = 'Super Bet' if kind == 'super' else 'LAY bet'
    return (f'\u274c OFF: {horse.horse_name} is no longer a {what}\n'
            f'{track} R{race.race_number}, jumps in {minutes} min '
            f'({start.astimezone(MELBOURNE_TZ).strftime("%-I:%M%p").lower()} Melb time)')


def races_to_check(meetings, now_utc, to_minutes):
    """(meeting, race) pairs that could jump within to_minutes, judged on the saved start."""
    from scoring_integrity import SAVED_START_EARLY_BY
    # The saved start can be hours early for interstate tracks, never late.
    latest = now_utc + timedelta(minutes=to_minutes)
    earliest = now_utc - SAVED_START_EARLY_BY
    for meeting in meetings:
        for race in meeting.races:
            if race.start_time_utc is None:
                yield meeting, race
                continue
            saved = race.start_time_utc.replace(tzinfo=timezone.utc)
            if earliest <= saved <= latest:
                yield meeting, race


def ladbrokes_start(race_info):
    """Real jump time (aware UTC) from the Ladbrokes race, or None."""
    from ladbrokes import _parse_ladbrokes_utc
    return _parse_ladbrokes_utc((race_info or {}).get('start_time') or '')


def run_pass(now_utc=None, dry_run=False, from_minutes=FROM_MINUTES, to_minutes=TO_MINUTES,
             watch_minutes=WATCH_MINUTES):
    """One pass. Returns the number of Telegram messages sent (or printed, on a dry run)."""
    import app as appmod
    from ladbrokes import fetch_race_odds, match_race_info
    from models import BetAlertSent, Meeting, db
    from scoring_integrity import MELBOURNE_TZ, correct_start_from_ladbrokes

    now_utc = now_utc or datetime.now(timezone.utc)
    today = now_utc.astimezone(MELBOURNE_TZ).date()
    meetings = Meeting.query.filter(Meeting.date == today).all()
    sent = 0
    remind_lo, remind_hi = now_utc + timedelta(minutes=from_minutes), now_utc + timedelta(minutes=to_minutes)
    watch_lo, watch_hi = now_utc + timedelta(minutes=LAST_CHECK_MINUTES), now_utc + timedelta(minutes=watch_minutes)

    def _send(text, horse_id, kind):
        nonlocal sent
        if dry_run:
            print(text + '\n', flush=True)
            sent += 1
            return
        if send_telegram(text):
            db.session.add(BetAlertSent(horse_id=horse_id, kind=kind))
            db.session.commit()
            sent += 1

    for meeting, race in races_to_check(meetings, now_utc, watch_minutes):
        track = appmod._track_from_meeting(meeting)
        try:
            race_info = match_race_info(track, today.isoformat(), race.race_number)
            start = ladbrokes_start(race_info)
            # Only races whose real (Ladbrokes) jump is 1-30 minutes away.
            # The saved start can be hours early for interstate tracks.
            if start is None or not (watch_lo <= start <= watch_hi):
                continue
            # Save the real jump time, so the pick counts as made before the jump.
            correct_start_from_ladbrokes(race, race_info, now_utc)
            odds = fetch_race_odds(race_info['uuid']) if race_info.get('uuid') else None
        except Exception as exc:
            log.warning('%s R%s: Ladbrokes prices unavailable: %s', track, race.race_number, exc)
            continue
        if not odds:
            log.info('%s R%s: no Ladbrokes market, skipped', track, race.race_number)
            continue
        appmod.drop_stale_best_bet_routes(race)
        picks = appmod.live_best_bet_picks(meeting, race, race_info, odds)
        if dry_run:
            db.session.rollback()
        else:
            db.session.commit()   # the race's stored picks are now exactly these
        log.info('%s R%s: %s pick(s) stored, jumps %s UTC', track, race.race_number, len(picks),
                 start.strftime('%H:%M'))

        on_now = set()
        for pick in picks:
            for kind in alert_kinds(pick):
                horse_id = pick['horse'].id
                on_now.add((horse_id, kind))
                if not (remind_lo <= start <= remind_hi):
                    continue
                if BetAlertSent.query.filter_by(horse_id=horse_id, kind=kind).first():
                    continue
                _send(message(kind, meeting, race, pick, now_utc, start), horse_id, kind)
                log.info('Sent %s reminder: %s R%s %s', kind, track, race.race_number, pick['horse'].horse_name)

        # A horse already sent that is no longer a pick: say so once.
        horses = {h.id: h for h in race.horses}
        for row in BetAlertSent.query.filter(BetAlertSent.horse_id.in_(list(horses)),
                                             BetAlertSent.kind.in_(['super', 'lay'])).all() if horses else []:
            if (row.horse_id, row.kind) in on_now:
                continue
            if BetAlertSent.query.filter_by(horse_id=row.horse_id, kind=row.kind + '_off').first():
                continue
            _send(off_message(row.kind, meeting, race, horses[row.horse_id], now_utc, start),
                  row.horse_id, row.kind + '_off')
            log.info('Sent %s OFF: %s R%s %s', row.kind, track, race.race_number, horses[row.horse_id].horse_name)
    return sent


def main(argv=None):
    import time
    started = time.monotonic()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s', stream=sys.stdout)
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--dry-run', action='store_true', help='One pass: print the messages, send and save nothing.')
    parser.add_argument('--force', action='store_true', help='Run outside racing hours.')
    parser.add_argument('--once', action='store_true', help='One pass, then stop.')
    args = parser.parse_args(argv)

    from scoring_integrity import MELBOURNE_TZ
    now = datetime.now(timezone.utc)
    if not args.force and not (FIRST_HOUR <= now.astimezone(MELBOURNE_TZ).hour <= LAST_HOUR):
        log.info('Outside racing hours: nothing to do')
        return
    from_minutes = int(os.environ.get('BET_ALERT_FROM_MINUTES', FROM_MINUTES))
    to_minutes = int(os.environ.get('BET_ALERT_TO_MINUTES', TO_MINUTES))

    from app import app
    total = 0
    with app.app_context():
        while True:
            pass_began = time.monotonic()
            try:
                total += run_pass(datetime.now(timezone.utc), dry_run=args.dry_run,
                                  from_minutes=from_minutes, to_minutes=to_minutes)
            except Exception:
                log.exception('Pass failed')
                from models import db
                db.session.rollback()
            if args.once or args.dry_run:
                break
            next_pass = pass_began + PASS_GAP_SECONDS
            if next_pass - started > RUN_SECONDS:
                break
            time.sleep(max(0.0, next_pass - time.monotonic()))
    log.info('Telegram messages %s: %s', 'printed' if args.dry_run else 'sent', total)


if __name__ == '__main__':
    main()
