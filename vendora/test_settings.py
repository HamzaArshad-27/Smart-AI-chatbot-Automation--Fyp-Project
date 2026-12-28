"""Explicit isolated settings: never connect the automated suite to project PostgreSQL."""
import tempfile
from pathlib import Path

from .settings import *  # noqa: F403

DATABASES = {'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}}
SECRET_KEY = 'isolated-test-key-not-for-production'
ALLOWED_HOSTS = ['testserver', 'localhost']
EMAIL_BACKEND = 'django.core.mail.backends.locmem.EmailBackend'
PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']
CACHES = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}}
_test_storage = tempfile.TemporaryDirectory(prefix='vendora-tests-')
MEDIA_ROOT = Path(_test_storage.name) / 'media'
AI_PRODUCT_DRAFT_ROOT = Path(_test_storage.name) / 'private'
STATIC_ROOT = Path(_test_storage.name) / 'staticfiles'
STATIC_ROOT.mkdir()
