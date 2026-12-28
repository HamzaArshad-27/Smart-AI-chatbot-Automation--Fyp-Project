import shutil
import subprocess
from pathlib import Path

from django.conf import settings
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from .models import User


@override_settings(SESSION_COOKIE_SECURE=False, CSRF_COOKIE_SECURE=False)
class LoginTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email='login-test@example.com', password='test-password',
            email_verified=True, is_approved=True,
        )

    def setUp(self):
        self.client = Client(enforce_csrf_checks=True)
        self.url = reverse('accounts:login') + '?next=/products/create/'

    def login_page(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="login-form"')
        self.assertContains(response, 'js/accounts/login.js')
        self.assertIn('no-store', response.headers['Cache-Control'])
        return self.client.cookies['csrftoken'].value

    def credentials(self, token, password='test-password'):
        return {'email': self.user.email, 'password': password, 'csrfmiddlewaretoken': token}

    def test_successful_login_redirects_and_stale_duplicate_remains_protected(self):
        token = self.login_page()
        response = self.client.post(self.url, self.credentials(token))
        self.assertRedirects(response, '/products/create/', fetch_redirect_response=False)
        self.assertNotEqual(token, self.client.cookies['csrftoken'].value)
        self.assertEqual(int(self.client.session['_auth_user_id']), self.user.pk)
        # Disabling CSRF to accommodate duplicate submissions would be unsafe.
        self.assertEqual(self.client.post(self.url, self.credentials(token)).status_code, 403)

    def test_invalid_password_can_be_corrected_and_resubmitted(self):
        token = self.login_page()
        response = self.client.post(self.url, self.credentials(token, 'incorrect'))
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('_auth_user_id', self.client.session)
        token = self.client.cookies['csrftoken'].value
        self.assertEqual(self.client.post(self.url, self.credentials(token)).status_code, 302)

    def test_missing_csrf_token_is_rejected(self):
        self.login_page()
        self.assertEqual(self.client.post(self.url, {
            'email': self.user.email, 'password': 'test-password',
        }).status_code, 403)

    def test_next_cannot_redirect_to_another_host(self):
        token = self.login_page()
        response = self.client.post(
            reverse('accounts:login') + '?next=//other.example/products/', self.credentials(token),
        )
        self.assertRedirects(response, reverse('dashboard:customer'), fetch_redirect_response=False)


class LoginJavascriptTests(SimpleTestCase):
    def test_double_submit_is_blocked_and_restored_pages_reload(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('Node is required to execute the browser script')
        source = Path(settings.BASE_DIR) / 'static/js/accounts/login.js'
        harness = r"""
const vm = require('vm'), fs = require('fs'), assert = require('assert');
const handlers = {}, attributes = {}, button = {innerHTML:'Sign In',disabled:false};
let reloads = 0;
const form = {
  querySelectorAll: () => [button],
  addEventListener: (name, fn) => handlers[name] = fn,
  setAttribute: (name, value) => attributes[name] = value,
  removeAttribute: name => delete attributes[name]
};
const context = {
  document: {getElementById: () => form},
  window: {addEventListener: (name, fn) => handlers[name] = fn,
           location: {reload: () => reloads++}}
};
vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), context);
const submit = () => {
  const event = {defaultPrevented:false, preventDefault(){this.defaultPrevented=true;}};
  handlers.submit(event);
  return event;
};
handlers.pageshow({persisted:false});
assert.equal(submit().defaultPrevented,false); // The original POST proceeds normally.
assert.equal(button.disabled,true);
assert.equal(attributes['aria-busy'],'true');
assert.equal(submit().defaultPrevented,true); // Repeated Enter also gets blocked.
handlers.pageshow({persisted:true});
assert.equal(reloads,1); // Obtain a fresh CSRF token after browser Back.
handlers.pageshow({persisted:false});
assert.equal(button.disabled,false);
assert.equal(button.innerHTML,'Sign In');
assert.equal(submit().defaultPrevented,false);
"""
        result = subprocess.run([node, '-e', harness, str(source)], capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
