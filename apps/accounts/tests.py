import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

from django.core import mail
from django.conf import settings
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from .models import OTP, User


@override_settings(
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    DEV_MODE=True,
)
class RegistrationOtpTests(TestCase):
    def registration_data(self):
        return {
            'first_name': 'Test',
            'last_name': 'Buyer',
            'email': 'new-buyer@example.com',
            'phone': '',
            'role': 'customer',
            'password': 'Strong-test-password-123!',
            'confirm_password': 'Strong-test-password-123!',
        }

    def test_registration_requires_emailed_otp_and_then_admin_approval(self):
        response = self.client.post(reverse('accounts:register'), self.registration_data())
        self.assertRedirects(response, reverse('accounts:verify_otp'), fetch_redirect_response=False)

        user = User.objects.get(email='new-buyer@example.com')
        self.assertFalse(user.email_verified)
        self.assertFalse(user.is_approved)
        otp = OTP.objects.get(user=user, is_used=False)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(otp.code, mail.outbox[0].body)

        wrong_code = '000000' if otp.code != '000000' else '000001'
        response = self.client.post(reverse('accounts:verify_otp'), {'otp': wrong_code})
        self.assertEqual(response.status_code, 200)
        user.refresh_from_db()
        self.assertFalse(user.email_verified)

        response = self.client.post(reverse('accounts:verify_otp'), {'otp': otp.code})
        self.assertRedirects(response, reverse('accounts:pending_approval'))
        user.refresh_from_db()
        self.assertTrue(user.email_verified)
        self.assertFalse(user.is_approved)

    def test_registration_rolls_back_if_verification_email_cannot_be_sent(self):
        with patch('apps.accounts.views.send_otp_email', return_value=False) as send_email:
            response = self.client.post(reverse('accounts:register'), self.registration_data())
        send_email.assert_called_once()
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'We could not send a verification email.')
        self.assertFalse(User.objects.filter(email='new-buyer@example.com').exists())
        self.assertFalse(OTP.objects.exists())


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

    def test_verified_but_unapproved_user_is_not_auto_approved_by_login(self):
        self.user.is_approved = False
        self.user.save(update_fields=['is_approved'])
        token = self.login_page()

        response = self.client.post(self.url, self.credentials(token))

        self.assertRedirects(
            response, reverse('accounts:pending_approval'), fetch_redirect_response=False,
        )
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_approved)
        self.assertNotIn('_auth_user_id', self.client.session)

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
