"""Run real Flask routes from master/current in disposable /tmp copies.

Run: .venv/bin/python -B -m unittest discover -s tests -p 'test_*.py' -v
No working-tree application is imported. Credentials, cookies, enrollment values,
and response bodies are intentionally excluded from diagnostics.
"""
import functools
import datetime
import html
import importlib.util
import io
import os
from pathlib import Path
from types import SimpleNamespace
import secrets
import subprocess
import sys
import tempfile
import time
import unittest
from html.parser import HTMLParser
from unittest.mock import patch
from urllib.parse import urlsplit

from PIL import Image
import pyotp

ROOT = Path(__file__).resolve().parents[1]
VOID = {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link',
        'meta', 'param', 'source', 'track', 'wbr'}


def master_file(name):
    return subprocess.check_output(['git', 'show', f'master:{name}'], cwd=ROOT)


class Screen(HTMLParser):
    def __init__(self, body):
        super().__init__()
        self.forms, self.inputs, self.links, self.images, self.flashes = [], [], [], [], []
        self.labels = []
        self.stack, self.ids, self.references, self.scripts = [], [], [], []
        self.current_flash = None
        self.skip_label = None
        self.feed(body)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        classes = a.get('class', '').split()
        if tag == 'form':
            self.forms.append((a.get('method', 'get').lower(), a.get('action', '')))
        if tag == 'input':
            keys = ('name', 'id', 'placeholder', 'minlength', 'maxlength', 'pattern', 'inputmode', 'autocomplete')
            self.inputs.append((tuple((k, a.get(k)) for k in keys), a.get('type', 'text'),
                                'required' in a, 'autofocus' in a))
        if tag == 'a' and not a.get('href', '').startswith('#'):
            self.links.append(a.get('href'))
        if tag == 'label':
            self.labels.append(a.get('for'))
            self.references.append(a.get('for'))
        if tag == 'img':
            self.images.append(a)
        if tag == 'script':
            self.scripts.append(a)
        if 'id' in a:
            self.ids.append(a['id'])
        for key in ('aria-labelledby', 'aria-describedby'):
            self.references.extend(a.get(key, '').split())
        if 'alert' in classes or 'ed-flash' in classes:
            prefix = 'alert-' if 'alert' in classes else 'ed-flash-'
            category = next(c[len(prefix):] for c in classes if c.startswith(prefix))
            self.current_flash = [len(self.stack) + 1, category, []]
        if 'ed-flash-label' in classes:
            self.skip_label = len(self.stack) + 1
        if tag not in VOID:
            self.stack.append(tag)

    def handle_endtag(self, tag):
        if self.current_flash and len(self.stack) == self.current_flash[0]:
            _, category, pieces = self.current_flash
            self.flashes.append((category, ' '.join(''.join(pieces).split())))
            self.current_flash = None
        if self.skip_label == len(self.stack):
            self.skip_label = None
        if self.stack:
            self.stack.pop()

    def handle_data(self, data):
        if self.current_flash and self.skip_label is None:
            self.current_flash[2].append(data)


class Fixture:
    def __init__(self, module, case):
        self.m = module
        self.m.DATABASE = self.m.BASE_DIR / 'databases' / f'{case}.sqlite'
        self.m.init_db()
        self.client = self.m.app.test_client()
        self.email = 'qa-account@example.invalid'
        self.password = secrets.token_urlsafe(18)
        self.trace = []

    def send(self, path, method='GET', data=None, client=None, **kwargs):
        client = client or self.client
        response = client.open(path, method=method, data=data, **kwargs)
        response.get_data()  # Buffer and close static file streams before returning.
        screen = Screen(response.get_data(as_text=True)) if response.mimetype == 'text/html' else None
        if screen:
            assert len(screen.ids) == len(set(screen.ids)), 'Duplicate frontend IDs'
            assert set(screen.references) <= set(screen.ids), 'Broken label or ARIA association'
        with client.session_transaction() as state:
            flags = tuple(k in state for k in ('user_id', 'pending_user_id', 'temp_totp_secret'))
            queued = tuple(tuple(item) for item in state.get('_flashes', []))
        safe_path = '/static/qr/<fixture>' if path.startswith('/static/qr/') else path
        self.trace.append((safe_path, method, response.status_code,
                           urlsplit(response.headers.get('Location', '')).path,
                           flags, queued, screen.forms if screen else [],
                           screen.inputs if screen else [], screen.labels if screen else [], screen.links if screen else [],
                           screen.flashes if screen else [], len(screen.images) if screen else 0))
        response.close()
        return response

    def register(self, email=None):
        return self.send('/register', 'POST', {'email': email or self.email,
                         'password': self.password, 'confirm_password': self.password})

    def login(self, client=None, password=None):
        return self.send('/', 'POST', {'email': self.email,
                         'password': self.password if password is None else password}, client=client)

    def user(self):
        return self.m.get_user_by_email(self.email)

    def state(self, **values):
        with self.client.session_transaction() as state:
            state.update(values)

    def account_state(self, enabled, secret=None):
        with self.m.get_db() as conn:
            conn.execute('UPDATE users SET two_factor_enabled=?, totp_secret=? WHERE id=?',
                         (enabled, secret, self.user()['id']))

    def enroll(self):
        self.register()
        self.login()
        response = self.send('/setup')
        assert response.status_code == 200, 'Disposable setup did not render'
        with self.client.session_transaction() as state:
            secret = state['temp_totp_secret']
        response = self.send('/setup', 'POST', {'token': pyotp.TOTP(secret).now()})
        assert response.status_code == 302, 'Disposable enrollment did not complete'
        return secret

    def seed_enabled(self, secret=None):
        self.register()
        secret = secret or pyotp.random_base32()
        self.account_state(True, secret)
        return secret

    def wrong_code(self, secret):
        now = time.time()
        accepted = {pyotp.TOTP(secret).at(now + delta * 30) for delta in (-1, 0, 1)}
        for number in range(100):
            candidate = f'{number:06d}'
            if candidate not in accepted:
                return candidate
        raise RuntimeError('Unable to create an invalid synthetic code')

    def count_users(self):
        with self.m.get_db() as conn:
            return conn.execute('SELECT COUNT(*) FROM users').fetchone()[0]


def both_versions(method):
    @functools.wraps(method)
    def run(self):
        traces = []
        for version, module in self.modules.items():
            with self.subTest(version=version):
                fixture = Fixture(module, self._testMethodName)
                method(self, fixture)
                traces.append(fixture.trace)
        if len(traces) == 2:
            self.assertTrue(traces[0] == traces[1], 'Master/redesign HTTP or form contract divergence')
    return run


class AuthenticationRegression(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory(prefix='2fa-regression-', dir='/tmp')
        cls.modules = {}
        cls.module_names = []
        # CRLF in the working tree is not an authentication source change.
        if master_file('app.py').decode().replace('\r\n', '\n') != (ROOT / 'app.py').read_text():
            cls.temporary.cleanup()
            raise RuntimeError('Backend differs from master; review before claiming frontend equivalence')
        paths = ['app.py', 'static/app.css'] + [str(p.relative_to(ROOT)) for p in (ROOT / 'templates').glob('*.html')]
        for version in ('master', 'redesign'):
            directory = Path(cls.temporary.name) / version
            for name in paths:
                target = directory / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(master_file(name) if version == 'master' else (ROOT / name).read_bytes())
            if version == 'redesign':
                (directory / 'static/login-motion.js').write_bytes((ROOT / 'static/login-motion.js').read_bytes())
            module_name = f'_qa_{version}_isolated'
            spec = importlib.util.spec_from_file_location(module_name, directory / 'app.py')
            module = importlib.util.module_from_spec(spec)
            sys.modules[module_name] = module
            cls.module_names.append(module_name)
            with patch.dict(os.environ, {'DATABASE_PATH': str(directory / 'bootstrap.sqlite'),
                            'SECRET_KEY': secrets.token_hex(32), 'SESSION_COOKIE_SECURE': 'false'}):
                spec.loader.exec_module(module)
            module.app.config.update(TESTING=True, PROPAGATE_EXCEPTIONS=False)
            module.app.logger.disabled = True
            cls.modules[version] = module

    @classmethod
    def tearDownClass(cls):
        for name in cls.module_names:
            sys.modules.pop(name, None)
        cls.temporary.cleanup()

    def redirected(self, response, path):
        self.assertTrue(response.status_code == 302 and urlsplit(response.location).path == path,
                        'Unexpected redirect outcome')

    @both_versions
    def test_anonymous_guards(self, f):
        for path in ('/setup', '/verify', '/dashboard'):
            self.redirected(f.send(path), '/')
        self.assertTrue(f.send('/').status_code == 200)
        self.assertTrue(f.send('/register').status_code == 200)

    @both_versions
    def test_registration_normalization_and_flash_consumption(self, f):
        self.redirected(f.register('  QA-ACCOUNT@EXAMPLE.INVALID  '), '/')
        self.assertTrue(f.count_users() == 1 and f.user()['email'] == f.email)
        self.assertTrue(f.m.password_matches(f.user()['password_hash'], f.password))
        with f.client.session_transaction() as state:
            self.assertTrue('user_id' not in state)
        first, second = Screen(f.send('/').get_data(as_text=True)), Screen(f.send('/').get_data(as_text=True))
        self.assertTrue(len(first.flashes) == 1 and first.flashes[0][0] == 'success' and not second.flashes)

    @both_versions
    def test_registration_password_and_required_validation(self, f):
        cases = [('', f.password, f.password), (f.email, 'x', 'x'),
                 (f.email, '', ''), (f.email, f.password, f.password + 'x')]
        for email, password, confirm in cases:
            response = f.send('/register', 'POST', {'email': email, 'password': password, 'confirm_password': confirm})
            self.assertTrue(response.status_code == 200 and f.count_users() == 0)
            self.assertTrue(Screen(response.get_data(as_text=True)).flashes[0][0] == 'error')

    @both_versions
    def test_duplicate_registration(self, f):
        f.register()
        f.send('/')  # Consume the registration-success redirect feedback first.
        response = f.register(f.email.upper())
        self.assertTrue(response.status_code == 200 and f.count_users() == 1)
        self.assertTrue(Screen(response.get_data(as_text=True)).flashes[0][0] == 'error')

    @both_versions
    def test_correct_and_incorrect_passwords(self, f):
        f.register()
        for data in ({'email': f.email, 'password': f.password + 'x'},
                     {'email': 'missing@example.invalid', 'password': f.password}):
            response = f.send('/', 'POST', data)
            self.assertTrue(response.status_code == 200)
            with f.client.session_transaction() as state:
                self.assertTrue('user_id' not in state and 'pending_user_id' not in state)
        self.redirected(f.login(), '/dashboard')
        self.assertTrue(f.send('/dashboard').status_code == 200)

    @both_versions
    def test_enrollment_qr_retry_and_cleanup(self, f):
        f.register(); f.login()
        first = f.send('/setup')
        image_path = Screen(first.get_data(as_text=True)).images[0]['src']
        with f.client.session_transaction() as state:
            secret = state['temp_totp_secret']
        repeated = f.send('/setup')
        self.assertTrue(Screen(repeated.get_data(as_text=True)).images[0]['src'] == image_path)
        raster = f.send(image_path)
        self.assertTrue(raster.status_code == 200 and raster.mimetype == 'image/png')
        with Image.open(io.BytesIO(raster.data)) as image:
            rgb = image.convert('RGB')
            self.assertTrue(image.width == image.height and image.width > 0)
            self.assertTrue(all(rgb.getpixel(point) == (255, 255, 255) for point in
                                [(0, 0), (image.width - 1, 0), (0, image.height - 1)]))
        self.assertTrue(f.send('/setup', 'POST', {'token': f.wrong_code(secret)}).status_code == 200)
        with f.client.session_transaction() as state:
            self.assertTrue(state['temp_totp_secret'] == secret)
        self.assertTrue(not f.user()['two_factor_enabled'])
        self.redirected(f.send('/setup', 'POST', {'token': pyotp.TOTP(secret).now()}), '/dashboard')
        self.assertTrue(f.user()['two_factor_enabled'] and f.user()['totp_secret'] == secret)
        with f.client.session_transaction() as state:
            self.assertTrue('temp_totp_secret' not in state)
        self.assertTrue(f.send(image_path).status_code == 404)
        self.redirected(f.send('/setup'), '/dashboard')

    @both_versions
    def test_pending_verification_invalid_and_valid_totp(self, f):
        secret = f.seed_enabled()
        self.redirected(f.login(), '/verify')
        self.redirected(f.send('/dashboard'), '/')
        self.redirected(f.send('/setup'), '/')
        response = f.send('/verify')
        self.assertTrue(response.status_code == 200 and not Screen(response.get_data(as_text=True)).images)
        self.assertTrue(f.send('/verify', 'POST', {'token': f.wrong_code(secret)}).status_code == 200)
        with f.client.session_transaction() as state:
            self.assertTrue('pending_user_id' in state and 'user_id' not in state)
        self.redirected(f.send('/verify', 'POST', {'token': pyotp.TOTP(secret).now()}), '/dashboard')
        with f.client.session_transaction() as state:
            self.assertTrue('pending_user_id' not in state and 'user_id' in state)

    @staticmethod
    def leading_zero_fixture():
        for _ in range(1000):
            secret = pyotp.random_base32()
            token = pyotp.TOTP(secret).now()
            if token.startswith('0'):
                return secret, token
        raise RuntimeError('Synthetic leading-zero fixture unavailable')

    @both_versions
    def test_leading_zero_setup(self, f):
        f.register(); f.login()
        secret, token = self.leading_zero_fixture()
        f.state(temp_totp_secret=secret)
        f.send('/setup')
        self.redirected(f.send('/setup', 'POST', {'token': token}), '/dashboard')

    @both_versions
    def test_leading_zero_verification(self, f):
        secret, token = self.leading_zero_fixture()
        f.seed_enabled(secret); f.login()
        self.redirected(f.send('/verify', 'POST', {'token': token}), '/dashboard')

    @both_versions
    def test_totp_window_and_expired_code(self, f):
        fixed = (1_700_000_000 // 30) * 30 + 15
        for _ in range(100):
            secret = pyotp.random_base32()
            codes = {offset: pyotp.TOTP(secret).at(fixed + offset * 30)
                     for offset in (-2, -1, 0, 1, 2)}
            if len(set(codes.values())) == 5:
                break
        else:
            self.fail('Distinct synthetic clock-window fixtures unavailable')

        class FrozenDateTime(datetime.datetime):
            @classmethod
            def now(cls, tz=None):
                return cls.fromtimestamp(fixed, tz)

        # Control only the library clock in this isolated test, not the verifier.
        with patch.object(pyotp.totp, 'datetime', SimpleNamespace(datetime=FrozenDateTime)):
            for offset in (-1, 0, 1):
                self.assertTrue(f.m.verify_totp(secret, codes[offset]))
            for offset in (-2, 2):
                self.assertTrue(not f.m.verify_totp(secret, codes[offset]))

    @both_versions
    def test_trusted_browser_logout_and_password_still_required(self, f):
        f.enroll()
        name = f.m.trusted_device_cookie_name(f.user()['id'])
        self.assertTrue(f.client.get_cookie(name) is not None)
        self.redirected(f.send('/logout'), '/')
        self.assertTrue(f.client.get_cookie(name) is not None)
        self.assertTrue(f.login(password=f.password + 'x').status_code == 200)
        self.redirected(f.login(), '/dashboard')
        fresh = f.m.app.test_client()
        self.redirected(f.login(client=fresh), '/verify')

    @both_versions
    def test_expired_trust_requires_verification(self, f):
        f.enroll(); f.send('/logout')
        with f.m.get_db() as conn:
            conn.execute("UPDATE trusted_devices SET expires_at=datetime(CURRENT_TIMESTAMP, '-1 day')")
        self.redirected(f.login(), '/verify')

    @both_versions
    def test_invalid_and_cross_account_trust(self, f):
        secret = f.enroll(); f.send('/logout')
        first_id = f.user()['id']
        first_cookie = f.client.get_cookie(f.m.trusted_device_cookie_name(first_id)).value
        second_email = 'second-qa@example.invalid'
        f.register(second_email)
        second_id = f.m.get_user_by_email(second_email)['id']
        with f.m.get_db() as conn:
            conn.execute('UPDATE users SET two_factor_enabled=1,totp_secret=? WHERE id=?', (secret, second_id))
        f.client.set_cookie(f.m.trusted_device_cookie_name(second_id), first_cookie)
        self.redirected(f.send('/', 'POST', {'email': second_email, 'password': f.password}), '/verify')
        f.client.set_cookie(f.m.trusted_device_cookie_name(first_id), 'invalid-disposable-cookie')
        self.redirected(f.login(), '/verify')

    @both_versions
    def test_trust_cookie_attributes(self, f):
        f.register(); f.login(); f.send('/setup')
        with f.client.session_transaction() as state:
            secret = state['temp_totp_secret']
        response = f.send('/setup', 'POST', {'token': pyotp.TOTP(secret).now()}, base_url='https://localhost')
        self.redirected(response, '/dashboard')
        cookie = f.client.get_cookie(f.m.trusted_device_cookie_name(f.user()['id']))
        self.assertTrue(cookie is not None and cookie.http_only and cookie.secure and cookie.same_site == 'Lax')
        self.assertTrue(cookie.path == '/' and cookie.expires is not None)
        self.assertTrue(str(cookie.max_age) == str(f.m.TRUSTED_DEVICE_DAYS * 24 * 60 * 60))

    @both_versions
    def test_all_dashboard_states(self, f):
        f.register()
        f.state(user_id=f.user()['id'], email=f.email)
        for enabled, available in ((False, False), (True, True), (True, False)):
            f.account_state(enabled, pyotp.random_base32() if available else None)
            response = f.send('/dashboard')
            body = response.get_data(as_text=True)
            screen = Screen(body)
            self.assertTrue(response.status_code == 200 and f.email in body)
            self.assertTrue(screen.links.count('/logout') == 1)
            self.assertTrue(screen.links.count('/setup') == (0 if enabled and available else 1))
            if not enabled:
                self.assertTrue('Chưa bật' in html.unescape(body))
            elif available:
                self.assertTrue('30' in body and 'TOTP' in body)
            else:
                self.assertTrue('Khóa TOTP' in html.unescape(body))
                if 'ed-profile' in body:
                    self.assertTrue('Cần thiết lập lại TOTP' in body and '2FA đã được xác nhận' not in body)

    @both_versions
    def test_missing_key_login_enters_reenrollment(self, f):
        f.register(); f.account_state(True)
        self.redirected(f.login(), '/setup')
        with f.client.session_transaction() as state:
            self.assertTrue('user_id' in state and 'pending_user_id' not in state)
        self.assertTrue(f.send('/dashboard').status_code == 200)
        self.assertTrue(f.send('/setup').status_code == 200)
        with f.client.session_transaction() as state:
            secret = state['temp_totp_secret']
        self.redirected(f.send('/setup', 'POST', {'token': pyotp.TOTP(secret).now()}), '/dashboard')
        self.assertTrue(f.user()['two_factor_enabled'] and f.user()['totp_secret'] == secret)

    @both_versions
    def test_absent_pending_user_and_missing_key(self, f):
        f.state(pending_user_id=999999)
        self.redirected(f.send('/verify'), '/')
        f.register()
        f.state(pending_user_id=f.user()['id'])
        self.redirected(f.send('/verify'), '/')
        with f.client.session_transaction() as state:
            self.assertTrue('pending_user_id' not in state)

    @both_versions
    def test_deleted_dashboard_user_clears_session(self, f):
        f.register(); f.login()
        with f.m.get_db() as conn:
            conn.execute('DELETE FROM users')
        self.redirected(f.send('/dashboard'), '/')
        with f.client.session_transaction() as state:
            self.assertTrue('user_id' not in state)

    @both_versions
    def test_existing_stale_setup_session_error(self, f):
        # Characterization of an existing backend defect; do not silently fix it.
        f.state(user_id=999999)
        self.assertTrue(f.send('/setup').status_code == 500)

    @both_versions
    def test_compatibility_endpoint_methods(self, f):
        self.redirected(f.send('/confirm-setup', 'POST'), '/setup')
        self.assertTrue(f.send('/confirm-setup').status_code == 405)
        self.assertTrue(f.send('/dashboard', 'POST').status_code == 405)
        self.assertTrue(f.send('/logout', 'POST').status_code == 405)

    @both_versions
    def test_logout_and_flash_visibility(self, f):
        f.register(); f.login()
        self.redirected(f.send('/logout'), '/')
        with f.client.session_transaction() as state:
            self.assertTrue('user_id' not in state and 'email' not in state)
        first = Screen(f.send('/').get_data(as_text=True))
        second = Screen(f.send('/').get_data(as_text=True))
        self.assertTrue(len(first.flashes) == 1 and first.flashes[0][0] == 'success' and not second.flashes)

    @both_versions
    def test_escaped_email_and_long_flash(self, f):
        f.register()
        address = '<script>fixture()</script>' + 'x' * 150 + '@example.invalid'
        with f.m.get_db() as conn:
            conn.execute('UPDATE users SET email=?', (address,))
        user = f.m.get_user_by_email(address)
        f.state(user_id=user['id'], email=address,
                _flashes=[('error', '<script>fixture_feedback()</script> ' + 'x' * 500)])
        response = f.send('/dashboard')
        body = response.get_data(as_text=True)
        self.assertTrue(html.escape(address, quote=False) in body and '<script>fixture()' not in body)
        self.assertTrue(len(Screen(body).flashes) == 1)
        self.assertTrue(not Screen(f.send('/dashboard').get_data(as_text=True)).flashes)

    def test_all_templates_compile_and_login_script_is_local(self):
        for version, module in self.modules.items():
            for name in ('base', 'login', 'register', 'setup', 'verify', 'dashboard'):
                module.app.jinja_env.get_template(name + '.html')
            response = module.app.test_client().get('/')
            screen = Screen(response.get_data(as_text=True))
            response.close()
            self.assertTrue(len(screen.scripts) == (1 if version == 'redesign' else 0))
            if version == 'redesign':
                self.assertTrue(screen.scripts[0].get('src') == '/static/login-motion.js')
                self.assertTrue('defer' in screen.scripts[0])
                script = module.app.test_client().get('/static/login-motion.js')
                self.assertTrue(script.status_code == 200)
                script.get_data()
                script.close()

    @both_versions
    def test_native_form_contracts_and_static_assets(self, f):
        for path in ('/', '/register'):
            screen = Screen(f.send(path).get_data(as_text=True))
            self.assertTrue(len(screen.forms) == 1 and screen.forms[0] == ('post', ''))
            self.assertTrue(set(screen.references) <= set(screen.ids))
        f.enroll()
        fresh = f.m.app.test_client()
        f.login(client=fresh)
        screen = Screen(f.send('/verify', client=fresh).get_data(as_text=True))
        self.assertTrue(len(screen.inputs) == 1 and screen.forms == [('post', '')])
        self.assertTrue(set(screen.references) <= set(screen.ids))
        self.assertTrue(f.send('/static/app.css').status_code == 200)


if __name__ == '__main__':
    unittest.main(verbosity=2)
