"""Sign-up links: admin invites an email, the person picks username and password."""
from conftest import session_id_for
import re
import uuid
from datetime import datetime, timedelta

import pytest

import app as appmod
import invites
from models import db, User, Invite


@pytest.fixture(autouse=True)
def _tables_exist():
    with appmod.app.app_context():
        db.create_all()
    yield


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.delenv('RESEND_API_KEY', raising=False)
    monkeypatch.delenv('INVITE_FROM_EMAIL', raising=False)
    appmod.app.config['TESTING'] = True
    appmod.limiter.enabled = False
    with appmod.app.test_client() as c:
        yield c
    appmod.limiter.enabled = True


def _make_user(is_admin=False):
    with appmod.app.app_context():
        name = f"inv-{uuid.uuid4().hex[:10]}"
        user = User(username=name, email=f"{name}@example.com", is_admin=is_admin)
        user.set_password('pw-' + name)
        db.session.add(user)
        db.session.commit()
        return user.id


def _login(client, user_id):
    with client.session_transaction() as sess:
        sess['_user_id'] = session_id_for(user_id)
        sess['_fresh'] = True


def _new_email():
    return f"new-{uuid.uuid4().hex[:10]}@example.com"


def _invite_link(client, email):
    resp = client.post('/admin', data={'action': 'invite_user', 'email': email},
                       follow_redirects=True)
    match = re.search(r'/signup/([A-Za-z0-9_-]+)', resp.get_data(as_text=True))
    assert match, "admin page should show the link when email is not set up"
    return match.group(1)


def test_only_admins_can_invite(client):
    _login(client, _make_user(is_admin=False))
    email = _new_email()
    client.post('/admin', data={'action': 'invite_user', 'email': email})
    with appmod.app.app_context():
        assert Invite.query.filter_by(email=email).count() == 0


def test_invite_then_signup_creates_account(client):
    _login(client, _make_user(is_admin=True))
    email = _new_email()
    token = _invite_link(client, email)

    with appmod.app.app_context():
        invite = Invite.query.filter_by(email=email).one()
        assert invite.token_hash == invites.hash_token(token)
        assert token not in (invite.token_hash or '')

    client.get('/logout')
    assert client.get(f'/signup/{token}').status_code == 200

    name = f"fresh-{uuid.uuid4().hex[:8]}"
    resp = client.post(f'/signup/{token}', data={
        'username': name, 'password': 'long-enough-pw', 'confirm_password': 'long-enough-pw',
    })
    assert resp.status_code == 302

    with appmod.app.app_context():
        user = User.query.filter_by(username=name).one()
        assert user.email == email
        assert not user.is_admin
        assert user.check_password('long-enough-pw')
        assert Invite.query.filter_by(email=email).one().used_by_id == user.id

    # The link works once.
    client.get('/logout')
    assert client.get(f'/signup/{token}').status_code == 404


def test_signup_rejects_mismatched_passwords(client):
    _login(client, _make_user(is_admin=True))
    token = _invite_link(client, _new_email())
    client.get('/logout')
    name = f"fresh-{uuid.uuid4().hex[:8]}"
    resp = client.post(f'/signup/{token}', data={
        'username': name, 'password': 'long-enough-pw', 'confirm_password': 'different-pw-1',
    })
    assert resp.status_code == 200
    with appmod.app.app_context():
        assert User.query.filter_by(username=name).count() == 0


def test_expired_and_cancelled_links_do_not_work(client):
    with appmod.app.app_context():
        _, expired = invites.create_invite(_new_email(),
                                           now=datetime.utcnow() - timedelta(days=8))
        invite, cancelled = invites.create_invite(_new_email())
        invite.revoked_at = datetime.utcnow()
        db.session.commit()
    assert client.get(f'/signup/{expired}').status_code == 404
    assert client.get(f'/signup/{cancelled}').status_code == 404
    assert client.get('/signup/not-a-real-token').status_code == 404


def test_cannot_invite_existing_email(client):
    admin_id = _make_user(is_admin=True)
    _login(client, admin_id)
    with appmod.app.app_context():
        email = db.session.get(User, admin_id).email
    client.post('/admin', data={'action': 'invite_user', 'email': email})
    with appmod.app.app_context():
        assert Invite.query.filter_by(email=email).count() == 0


def test_email_is_sent_when_configured(client, monkeypatch):
    monkeypatch.setenv('RESEND_API_KEY', 'test-key')
    monkeypatch.setenv('INVITE_FROM_EMAIL', 'Test <invites@example.com>')
    sent = {}

    class _Resp:
        status_code = 200
        text = ''

    def fake_post(url, headers=None, json=None, timeout=None):
        sent['url'] = url
        sent['json'] = json
        return _Resp()

    monkeypatch.setattr(invites.requests, 'post', fake_post)
    _login(client, _make_user(is_admin=True))
    email = _new_email()
    resp = client.post('/admin', data={'action': 'invite_user', 'email': email},
                       follow_redirects=True)
    assert sent['url'] == invites.RESEND_URL
    assert sent['json']['to'] == [email]
    assert '/signup/' in sent['json']['text']
    # The link is not shown on the page when it was emailed.
    assert '/signup/' not in resp.get_data(as_text=True)
    with appmod.app.app_context():
        assert Invite.query.filter_by(email=email).one().email_sent


def _make_member():
    with appmod.app.app_context():
        name = f"mem-{uuid.uuid4().hex[:10]}"
        user = User(username=name, email=f"{name}@example.com", member_only=True)
        user.set_password('pw-' + name)
        db.session.add(user)
        db.session.commit()
        return user.id


def test_signup_makes_a_member(client):
    _login(client, _make_user(is_admin=True))
    email = _new_email()
    token = _invite_link(client, email)
    client.get('/logout')
    name = f"fresh-{uuid.uuid4().hex[:8]}"
    client.post(f'/signup/{token}', data={
        'username': name, 'password': 'long-enough-pw', 'confirm_password': 'long-enough-pw',
    })
    with appmod.app.app_context():
        assert User.query.filter_by(username=name).one().member_only


@pytest.mark.parametrize('path', ['/dashboard', '/admin', '/best-bets', '/bet-tracker',
                                  '/data', '/ml-data', '/results', '/backtest'])
def test_member_cannot_open_other_pages(client, path):
    _login(client, _make_member())
    resp = client.get(path)
    assert resp.status_code == 302
    assert resp.headers['Location'].endswith('/history')


def test_member_can_open_their_pages(client):
    _login(client, _make_member())
    assert client.get('/history').status_code == 200
    assert client.get('/ml-meetings').status_code == 200


def test_member_cannot_change_anything(client):
    _login(client, _make_member())
    assert client.post('/api/afl/refresh').status_code == 403
    assert client.post('/api/horse/1/toggle-scratch').status_code == 403
    assert client.get('/export-all-data').status_code in (302, 403)


def test_member_rules():
    assert appmod.member_may_open('afl_hub', '/afl', 'GET')
    assert appmod.member_may_open('mma.mma_hub', '/mma', 'GET')
    assert appmod.member_may_open('x', '/api/afl/fixtures', 'GET')
    assert not appmod.member_may_open('x', '/api/afl/refresh', 'POST')
    assert not appmod.member_may_open('best_bets', '/best-bets', 'GET')
    assert appmod.member_may_open('chat', '/api/chat', 'POST')
    assert appmod.member_may_open('api_ladbrokes_next_to_go', '/api/ladbrokes/next-to-go', 'GET')
    assert not appmod.member_may_open('api_best_bets', '/api/best-bets', 'GET')
