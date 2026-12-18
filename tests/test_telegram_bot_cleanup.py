import telegram_bot_cleanup as tbc


class FakeResponse:
    def __init__(self, body):
        self._body = body

    def json(self):
        return self._body


class FakeSession:
    """Plays a bot whose English about text and intro were set by someone else."""

    def __init__(self):
        self.calls = []
        self.state = {
            ('short', 'en'): 'BEST CASINO MINI-APP https://t.me/Xstakerobot',
            ('desc', 'en'): 'BEST CASINO MINI-APP https://t.me/Xstakerobot',
            ('short', None): 'old',
            ('desc', None): 'old',
        }
        self.webhook = 'https://bad.example/hook'

    def post(self, url, json=None, timeout=None):
        method = url.rsplit('/', 1)[1]
        params = json or {}
        lang = params.get('language_code')
        self.calls.append((method, params))
        result = True
        if method == 'getMe':
            result = {'username': 'TheFormAnalystBot'}
        elif method == 'getWebhookInfo':
            result = {'url': self.webhook}
        elif method == 'deleteWebhook':
            self.webhook = ''
        elif method == 'getChatMenuButton':
            result = {'type': 'web_app', 'text': 'Play', 'web_app': {'url': 'https://bad.example'}}
        elif method == 'getMyName':
            result = {'name': ''}
        elif method == 'getMyCommands':
            result = []
        elif method == 'getMyShortDescription':
            result = {'short_description': self.state.get(('short', lang), '')}
        elif method == 'getMyDescription':
            result = {'description': self.state.get(('desc', lang), '')}
        elif method == 'setMyShortDescription':
            self.state[('short', lang)] = params['short_description']
        elif method == 'setMyDescription':
            self.state[('desc', lang)] = params['description']
        return FakeResponse({'ok': True, 'result': result})


def test_clears_language_text_webhook_and_menu():
    session = FakeSession()
    found = tbc.clean(tbc.Bot('123:abc', session), pause=0)
    assert any('[en] about' in f for f in found)
    assert any('[en] intro' in f for f in found)
    assert any('webhook' in f for f in found)
    assert any('menu button' in f for f in found)
    assert session.state[('short', 'en')] == ''
    assert session.state[('desc', 'en')] == ''
    assert session.state[('short', None)] == tbc.ABOUT_TEXT
    assert session.state[('desc', None)] == tbc.INTRO_TEXT
    assert session.webhook == ''
    assert ('setChatMenuButton', {'menu_button': {'type': 'default'}}) in session.calls


def test_dry_run_changes_nothing():
    session = FakeSession()
    found = tbc.clean(tbc.Bot('123:abc', session), dry_run=True, pause=0)
    assert found
    assert not [c for c in session.calls if c[0].startswith(('set', 'delete'))]
