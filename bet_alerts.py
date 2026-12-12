"""Telegram reminders for Super Bets and LAY bets, just before the jump.

Run every 5 minutes as its own Railway cron service. Each pass looks at races
due to jump in the next few minutes, gets the live Ladbrokes prices, runs the
same Best Bets rules as the page (app.live_best_bet_picks) and sends a private
Telegram message for each Super Bet and each LAY bet. A pick is sent once
(table bet_alerts_sent). Like opening the page, a pass records the picks it
finds, so the Best Bets record stays complete.

Settings (Railway variables):
    TELEGRAM_BOT_TOKEN       the bot that sends the message
    TELEGRAM_ADMIN_CHAT_ID   who gets it (the same chat as the daily-run alerts)
    BET_ALERT_FROM_MINUTES   earliest reminder before the jump (default 3)
    BET_ALERT_TO_MINUTES     latest reminder before the jump (default 10)

Run:  python bet_alerts.py            # one pass
      python bet_alerts.py --dry-run  # print the messages, send and record nothing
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
FIRST_HOUR, LAST_HOUR = 9, 23   # Melbourne time; no races outside this


def send_telegram(text):
    """Private message to TELEGRAM_ADMIN_CHAT_ID. True when Telegram took it."""
    token, chat_id = os.environ.get('TELEGRAM_BOT_TOKEN'), os.environ.get('TELEGRAM_ADMIN_CHAT_ID')
    if not token or token.startswith('${{') or not chat_id:
        log.warning('Telegram: TELEGRAM_BOT_TOKEN or TELEGRAM_ADMIN_CHAT_ID not set, reminder not sent')
        return False
    try:
        response = requests.post(f'https://api.telegram.org/bot{token}/sendMessage',
                                 json={'chat_id': chat_id, 'text': text}, timeout=15)
    except Exception as exc:
        # The exception text can contain the URL, and the URL holds the token.
        log.warning('Telegram send failed: %s', type(exc).__name__)
        return False
    if not response.ok:
        try:
            reason = response.json().get('description')
        except ValueError:
            reason = response.status_code
        log.warning('Telegram refused the reminder: %s', reason)
    return response.ok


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
        'Rules: ' + '; '.join(rule.short for rule in pick['rules']),
    ]
    return '\n'.join(lines)


# The saved start time comes from the PuntingForm file read as Melbourne time,
# so a Perth race's saved start is up to 3 hours early (Queensland 1 hour,
# Adelaide 30 minutes). It is never late. Races saved as starting up to this
# long ago may still be to run; Ladbrokes gives the real jump time.
SAVED_START_EARLY_BY = timedelta(hours=3, minutes=30)


def races_to_check(meetings, now_utc, to_minutes):
    """(meeting, race) pairs that could jump within to_minutes, judged on the saved start."""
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


def run_pass(now_utc=None, dry_run=False, from_minutes=FROM_MINUTES, to_minutes=TO_MINUTES):
    """One pass. Returns the number of reminders sent (or printed, on a dry run)."""
    import app as appmod
    from ladbrokes import fetch_race_odds, match_race_info
    from models import BetAlertSent, Meeting, db
    from scoring_integrity import MELBOURNE_TZ

    now_utc = now_utc or datetime.now(timezone.utc)
    today = now_utc.astimezone(MELBOURNE_TZ).date()
    meetings = Meeting.query.filter(Meeting.date == today).all()
    sent = 0
    lo, hi = now_utc + timedelta(minutes=from_minutes), now_utc + timedelta(minutes=to_minutes)
    for meeting, race in races_to_check(meetings, now_utc, to_minutes):
        track = appmod._track_from_meeting(meeting)
        try:
            race_info = match_race_info(track, today.isoformat(), race.race_number)
            start = ladbrokes_start(race_info)
            # Only races whose real (Ladbrokes) jump time is in the window.
            # The saved start can be hours early for interstate tracks.
            if start is None or not (lo <= start <= hi):
                continue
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
            db.session.commit()   # record the picks, as opening the page does
        for pick in picks:
            for kind in alert_kinds(pick):
                horse_id = pick['horse'].id
                if BetAlertSent.query.filter_by(horse_id=horse_id, kind=kind).first():
                    continue
                text = message(kind, meeting, race, pick, now_utc, start)
                if dry_run:
                    print(text + '\n', flush=True)
                    sent += 1
                    continue
                if send_telegram(text):
                    db.session.add(BetAlertSent(horse_id=horse_id, kind=kind))
                    db.session.commit()
                    sent += 1
                    log.info('Sent %s reminder: %s R%s %s', kind, track, race.race_number, pick['horse'].horse_name)
    return sent


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s', stream=sys.stdout)
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--dry-run', action='store_true', help='Print the reminders; send and record nothing.')
    parser.add_argument('--force', action='store_true', help='Run outside racing hours.')
    args = parser.parse_args(argv)

    from scoring_integrity import MELBOURNE_TZ
    now = datetime.now(timezone.utc)
    if not args.force and not (FIRST_HOUR <= now.astimezone(MELBOURNE_TZ).hour <= LAST_HOUR):
        log.info('Outside racing hours: nothing to do')
        return
    from_minutes = int(os.environ.get('BET_ALERT_FROM_MINUTES', FROM_MINUTES))
    to_minutes = int(os.environ.get('BET_ALERT_TO_MINUTES', TO_MINUTES))

    from app import app
    with app.app_context():
        sent = run_pass(now, dry_run=args.dry_run, from_minutes=from_minutes, to_minutes=to_minutes)
    log.info('Reminders %s: %s', 'printed' if args.dry_run else 'sent', sent)


if __name__ == '__main__':
    main()
