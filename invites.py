"""Sign-up links: the admin enters an email, the person gets a link, they pick
their own username and password.

How it works
- `create_invite` makes a random secret, stores only its SHA-256 hash, and
  returns the secret. The link is /signup/<secret>.
- `find_open_invite` looks a secret up and returns the invite only if it is
  not used, not cancelled and not past its expiry.
- `send_invite_email` sends the link through Resend's web API
  (https://resend.com). Railway blocks plain SMTP on its cheaper plans, so a
  web API is used instead. It needs two Railway variables:
    RESEND_API_KEY      the API key from Resend
    INVITE_FROM_EMAIL   the sender, e.g. "The Form Analyst <invites@theformanalyst.com>"
                        (the domain must be verified in Resend)
  With either missing, nothing is sent and the admin page shows the link so it
  can be copied and sent by hand.
"""
import hashlib
import logging
import os
import secrets
from datetime import datetime, timedelta
from html import escape

import requests

from models import db, Invite

logger = logging.getLogger(__name__)

INVITE_LIFETIME = timedelta(days=7)
RESEND_URL = 'https://api.resend.com/emails'


def hash_token(token):
    return hashlib.sha256((token or '').encode()).hexdigest()


def create_invite(email, created_by_id=None, now=None):
    """Store a new invite for `email`. Returns (invite, secret)."""
    now = now or datetime.utcnow()
    token = secrets.token_urlsafe(32)
    invite = Invite(
        email=email,
        token_hash=hash_token(token),
        created_by_id=created_by_id,
        created_at=now,
        expires_at=now + INVITE_LIFETIME,
    )
    db.session.add(invite)
    db.session.commit()
    return invite, token


def find_open_invite(token, now=None):
    """The invite for this secret if it can still be used, else None."""
    if not token or len(token) > 200:
        return None
    now = now or datetime.utcnow()
    invite = Invite.query.filter_by(token_hash=hash_token(token)).first()
    if not invite or invite.used_at or invite.revoked_at or invite.expires_at <= now:
        return None
    return invite


def open_invites(now=None):
    """Invites not yet used, cancelled or expired, newest first."""
    now = now or datetime.utcnow()
    return (Invite.query
            .filter(Invite.used_at.is_(None), Invite.revoked_at.is_(None),
                    Invite.expires_at > now)
            .order_by(Invite.created_at.desc())
            .all())


def email_configured():
    return bool(os.environ.get('RESEND_API_KEY') and os.environ.get('INVITE_FROM_EMAIL'))


def send_invite_email(to_email, link):
    """Email the sign-up link. Returns True if Resend accepted it."""
    api_key = os.environ.get('RESEND_API_KEY')
    sender = os.environ.get('INVITE_FROM_EMAIL')
    if not api_key or not sender:
        return False
    days = INVITE_LIFETIME.days
    text = (
        "You've been invited to The Form Analyst.\n\n"
        f"Open this link to pick your username and password:\n{link}\n\n"
        f"The link works once and runs out in {days} days.\n"
        "If you weren't expecting this, ignore this email."
    )
    safe_link = escape(link, quote=True)
    html = (
        "<p>You've been invited to <strong>The Form Analyst</strong>.</p>"
        f'<p><a href="{safe_link}">Set up your account</a></p>'
        f"<p>Or paste this into your browser:<br>{safe_link}</p>"
        f"<p>The link works once and runs out in {days} days. "
        "If you weren't expecting this, ignore this email.</p>"
    )
    try:
        resp = requests.post(
            RESEND_URL,
            headers={'Authorization': f'Bearer {api_key}'},
            json={
                'from': sender,
                'to': [to_email],
                'subject': "Your invite to The Form Analyst",
                'text': text,
                'html': html,
            },
            timeout=10,
        )
    except requests.RequestException as exc:
        logger.warning("Invite email failed: %s", exc)
        return False
    if resp.status_code >= 300:
        logger.warning("Invite email refused: %s %s", resp.status_code, resp.text[:200])
        return False
    return True
