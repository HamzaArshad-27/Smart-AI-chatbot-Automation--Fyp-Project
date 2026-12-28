import os
from pathlib import Path
from decouple import config
import dj_database_url
# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = config('SECRET_KEY', default='django-insecure-your-secret-key-here')

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = True
# Site URL for emails
SITE_URL = os.environ.get('SITE_URL', 'http://127.0.0.1:8000')
ALLOWED_HOSTS = ['127.0.0.1', 'localhost',  '192.168.1.146' ,'192.168.0.112' ,'192.168.1.100']
# For testing, you can also add test emails that auto-verify
TEST_EMAILS = ['test@example.com', 'demo@vendora.com', 'admin@vendora.com']
# Development Mode - Set to True to bypass email verification and auto-approve users
# ⚠️ Set to False in production to enforce approval workflow
DEV_MODE = config('DEV_MODE', default=False, cast=bool)
# Application definitions
INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    
    # Third party apps
    'crispy_forms',
    'crispy_bootstrap5',
    'django_filters',
    'django_extensions',
    'corsheaders',
    'django_celery_results',
    
    
    # Local apps
    'apps.accounts',
    'apps.companies',
    'apps.products',
    'apps.orders',
    'apps.cart',
    'apps.reports',
    'apps.core',
    'apps.ai_assistant',
    'apps.dashboard',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'corsheaders.middleware.CorsMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'vendora.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'apps.core.context_processors.cart_count',
                'apps.core.context_processors.site_settings',
                'apps.core.context_processors.currency_settings'
            ],
        },
    },
]

WSGI_APPLICATION = 'vendora.wsgi.application'

# Database
DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': config('DB_NAME', default='vendora'),
        'USER': config('DB_USER', default='postgres'),
        'PASSWORD': config('DB_PASSWORD', default='123451'),
        'HOST': config('DB_HOST', default='localhost'),
        'PORT': config('DB_PORT', default='5432'),
    }
}

# Password validation
AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
]

# Internationalization
LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'UTC'
USE_I18N = True
USE_TZ = True

# Static files (CSS, JavaScript, Images)
STATIC_URL = '/static/'
STATICFILES_DIRS = [BASE_DIR / 'static']
STATIC_ROOT = BASE_DIR / 'staticfiles'
STATICFILES_STORAGE = 'whitenoise.storage.CompressedManifestStaticFilesStorage'

# Media files
MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'

# Default primary key field type
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# Custom user model
AUTH_USER_MODEL = 'accounts.User'

# Authentication backends
AUTHENTICATION_BACKENDS = [
    'django.contrib.auth.backends.ModelBackend',
]

# Login URLs
LOGIN_URL = 'accounts:login'
LOGIN_REDIRECT_URL = 'core:home'
LOGOUT_REDIRECT_URL = 'home'

# Email configuration
# AFTER (Fixed - uses SMTP to actually send emails)
EMAIL_BACKEND = config(
    'EMAIL_BACKEND',
    default='django.core.mail.backends.smtp.EmailBackend'  # Always use SMTP for real sending
)
EMAIL_HOST = config('EMAIL_HOST', default='smtp.gmail.com')
EMAIL_PORT = config('EMAIL_PORT', default=587, cast=int)
EMAIL_USE_TLS = config('EMAIL_USE_TLS', default=True, cast=bool)
EMAIL_USE_SSL = config('EMAIL_USE_SSL', default=False, cast=bool)
EMAIL_HOST_USER = config('EMAIL_HOST_USER', default='vendoraa.support.team@gmail.com')
EMAIL_HOST_PASSWORD = config('EMAIL_HOST_PASSWORD', default='gokb ylnu stcs kptz')
DEFAULT_FROM_EMAIL = config('DEFAULT_FROM_EMAIL', default='vendoraa.support.team@gmail.com')

# Crispy Forms
CRISPY_ALLOWED_TEMPLATE_PACKS = "bootstrap5"
CRISPY_TEMPLATE_PACK = "bootstrap5"

# Celery Configuration
CELERY_BROKER_URL = config('REDIS_URL', default='redis://localhost:6379')
CELERY_RESULT_BACKEND = 'django-db'
CELERY_ACCEPT_CONTENT = ['application/json']
CELERY_TASK_SERIALIZER = 'json'
CELERY_RESULT_SERIALIZER = 'json'
CELERY_TIMEZONE = TIME_ZONE

# AI assistant (Ollama)
OLLAMA_BASE_URL = config('OLLAMA_BASE_URL', default='http://localhost:11434')
OLLAMA_MODEL = config('OLLAMA_MODEL', default='tinyllama')
OLLAMA_TIMEOUT = config('OLLAMA_TIMEOUT', default=60, cast=int)
OLLAMA_FALLBACK_MODEL = config('OLLAMA_FALLBACK_MODEL', default='qwen2.5:3b')
AI_PRODUCT_MAX_IMAGE_MB = config('AI_PRODUCT_MAX_IMAGE_MB', default=10, cast=int)
AI_PRODUCT_MAX_IMAGE_PIXELS = config('AI_PRODUCT_MAX_IMAGE_PIXELS', default=20000000, cast=int)
AI_PRODUCT_RATE_LIMIT = config('AI_PRODUCT_RATE_LIMIT', default=30, cast=int)
AI_PRODUCT_DRAFT_DAYS = config('AI_PRODUCT_DRAFT_DAYS', default=7, cast=int)
AI_PRODUCT_DRAFT_ROOT = Path(config('AI_PRODUCT_DRAFT_ROOT', default=str(BASE_DIR / 'private_uploads')))
VLM_PROVIDER = config('VLM_PROVIDER', default='ollama')
VLM_MODEL = config('VLM_MODEL', default='qwen3-vl:8b-instruct')
VLM_TIMEOUT = config('VLM_TIMEOUT', default=180, cast=int)
AI_IMAGE_BUDGET = config('AI_IMAGE_BUDGET', default=65, cast=int)
AI_VLM_MODEL_REVISION = config('AI_VLM_MODEL_REVISION', default='')
AI_IMAGE_CACHE_TTL = config('AI_IMAGE_CACHE_TTL', default=300, cast=int)
VLM_MAX_SIDE = config('VLM_MAX_SIDE', default=768, cast=int)
VLM_MAX_TOKENS = config('VLM_MAX_TOKENS', default=768, cast=int)
VLM_CONTEXT = config('VLM_CONTEXT', default=4096, cast=int)
VLM_KEEP_ALIVE = config('VLM_KEEP_ALIVE', default='5m')
SELLER_TEXT_MODEL = config('SELLER_TEXT_MODEL', default='qwen3:4b')
SELLER_TEXT_KEEP_ALIVE = config('SELLER_TEXT_KEEP_ALIVE', default='0')
BUYER_CHAT_MODEL = config('BUYER_CHAT_MODEL', default=SELLER_TEXT_MODEL)
BUYER_CHAT_TIMEOUT = config('BUYER_CHAT_TIMEOUT', default=90, cast=int)
BUYER_CHAT_MAX_TOKENS = config('BUYER_CHAT_MAX_TOKENS', default=700, cast=int)
BUYER_CHAT_CONTEXT = config('BUYER_CHAT_CONTEXT', default=8192, cast=int)
BUYER_CHAT_KEEP_ALIVE = config('BUYER_CHAT_KEEP_ALIVE', default='5m')
BUYER_CHAT_RATE_LIMIT = config('BUYER_CHAT_RATE_LIMIT', default=20, cast=int)
SELLER_DESCRIPTION_MODEL = config('SELLER_DESCRIPTION_MODEL', default=SELLER_TEXT_MODEL)
SELLER_DESCRIPTION_TIMEOUT = config('SELLER_DESCRIPTION_TIMEOUT', default=90, cast=int)
SELLER_DESCRIPTION_MAX_TOKENS = config('SELLER_DESCRIPTION_MAX_TOKENS', default=650, cast=int)
SELLER_DESCRIPTION_CONTEXT = config('SELLER_DESCRIPTION_CONTEXT', default=4096, cast=int)
SELLER_DESCRIPTION_KEEP_ALIVE = config('SELLER_DESCRIPTION_KEEP_ALIVE', default='0')
LOCAL_AI_MAX_CONCURRENT = config('LOCAL_AI_MAX_CONCURRENT', default=1, cast=int)
LOCAL_AI_QUEUE_TIMEOUT = config('LOCAL_AI_QUEUE_TIMEOUT', default=2, cast=int)
AI_CACHE_URL = config('AI_CACHE_URL', default='')
if AI_CACHE_URL:
    CACHES = {'default': {'BACKEND': 'django.core.cache.backends.redis.RedisCache', 'LOCATION': AI_CACHE_URL,
                          'OPTIONS': {'socket_timeout': 2, 'socket_connect_timeout': 2}}}
OCR_MODEL = config('OCR_MODEL', default='PP-OCRv6-medium')
OCR_ENABLED = config('OCR_ENABLED', default=False, cast=bool)
OCR_TIMEOUT = config('OCR_TIMEOUT', default=12, cast=int)
OCR_DEVICE = config('OCR_DEVICE', default='cpu')
OCR_ENABLE_MKLDNN = config('OCR_ENABLE_MKLDNN', default=False, cast=bool)
OCR_MAX_SIDE = config('OCR_MAX_SIDE', default=1600, cast=int)
OCR_DETECTION_MODEL_DIR = config('OCR_DETECTION_MODEL_DIR', default='')
OCR_RECOGNITION_MODEL_DIR = config('OCR_RECOGNITION_MODEL_DIR', default='')
AI_HIGH_CONFIDENCE_THRESHOLD = config('AI_HIGH_CONFIDENCE_THRESHOLD', default=0.85, cast=float)
AI_LOW_CONFIDENCE_THRESHOLD = config('AI_LOW_CONFIDENCE_THRESHOLD', default=0.60, cast=float)
# Record timings and completion status without image bytes or extracted product text.
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'handlers': {'local_ai_console': {'class': 'logging.StreamHandler'}},
    'loggers': {
        name: {'handlers': ['local_ai_console'], 'level': 'INFO', 'propagate': False}
        for name in (
            'apps.ai_assistant.services.vlm_client',
            'apps.ai_assistant.services.product_analysis',
            'apps.ai_assistant.services.ollama_client',
            'apps.ai_assistant.services.product_description_writer',
            'apps.ai_assistant.graph',
            'apps.ai_assistant.chatbot',
            'apps.ai_assistant.services.ocr_service',
            'apps.ai_assistant.services.product_fusion',
            'apps.ai_assistant.services.local_runtime',
            'apps.ai_assistant.services.inference_cache',
            'apps.ai_assistant.services.seller_drafts',
            'apps.products.ai_views',
        )
    },
}
# AI Assistant Settings
AI_DATA_REFRESH_INTERVAL = 3600  # 1 hour
AI_EMBEDDING_MODEL = "all-MiniLM-L6-v2"
AI_EMBEDDING_INDEX_PATH = BASE_DIR / "ai_embeddings"
AI_EMBEDDING_DIMENSION = 384
OLLAMA_CHITCHAT_TEMPERATURE = 0.6
OLLAMA_FACTUAL_TEMPERATURE = 0.2
OLLAMA_MAX_TOKENS_CHITCHAT = 100
OLLAMA_MAX_TOKENS_FACTUAL = 160
# Session settings
SESSION_ENGINE = 'django.contrib.sessions.backends.db'
SESSION_COOKIE_AGE = 86400  # 24 hours
SESSION_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_SECURE = not DEBUG

# Security settings
if not DEBUG:
    SECURE_HSTS_SECONDS = 31536000
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True
    SECURE_SSL_REDIRECT = True
    SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
