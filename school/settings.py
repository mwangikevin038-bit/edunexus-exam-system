from dotenv import load_dotenv
load_dotenv()

"""
Django settings for Mainametrics Exam System.
"""
import os
from pathlib import Path
from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent.parent

# Fresh clones (Docker builds, CI, new machines) may not have the logs/
# directory — the RotatingFileHandlers below would crash Django at startup.
os.makedirs(BASE_DIR / 'logs', exist_ok=True)


def env_csv(name, default=""):
    return [item.strip() for item in os.environ.get(name, default).split(",") if item.strip()]

# ==============================================================================
# SECURITY — READ FROM ENVIRONMENT, NEVER HARDCODE
# ==============================================================================
SECRET_KEY = os.environ.get(
    'DJANGO_SECRET_KEY',
    'django-insecure-CHANGE-THIS-BEFORE-PRODUCTION'
)

import hashlib, hmac
SUPERUSER_SECRET_TOKEN = hmac.new(
    SECRET_KEY.encode(), b'superuser-login-salt', hashlib.sha256
).hexdigest()[:20]

DEBUG = os.environ.get('DJANGO_DEBUG', 'True') == 'True'

if not DEBUG and SECRET_KEY.startswith('django-insecure-'):
    raise ImproperlyConfigured('DJANGO_SECRET_KEY must be set to a secure value when DJANGO_DEBUG=False.')

LOCAL_ALLOWED_HOSTS = [
    'localhost',
    '.localhost',
    '127.0.0.1',
    '192.168.36.186',
    '192.168.60.204',
    '192.168.202.230',
    '192.168.48.107',
    '192.168.56.116',
    '192.168.52.230',
    '192.168.213.230',
    '192.168.62.11',
    '192.168.29.91',
    '10.209.98.230',
    '10.231.220.230',
    '192.168.112.230',
    '192.168.1.100',
    '192.168.1.101',
    '192.168.1.102',
    '192.168.39.127',
    '192.168.75.230',
    '192.168.19.230',
    '10.227.19.230',
    '192.168.40.20',
    '192.168.37.183',
    '192.168.100.35',
    '192.168.34.218',
    '192.168.115.230',
    '192.168.41.238',
    '192.168.36.203',
    'mainametrics.local',
]

# DEBUG (school LAN / dev): accept ANY host so the app keeps working when a
# phone/laptop gets a new DHCP IP or a different port — no more DisallowedHost
# 400s. Production (DEBUG=False) must set ALLOWED_HOSTS explicitly via env.
ALLOWED_HOSTS = env_csv('ALLOWED_HOSTS', '*' if DEBUG else '')
if not DEBUG and not ALLOWED_HOSTS:
    raise ImproperlyConfigured('ALLOWED_HOSTS must be set when DJANGO_DEBUG=False.')


# ==============================================================================
# APPS
# ==============================================================================
INSTALLED_APPS = [
    'daphne',
    'channels',
    'unfold',
    'students.apps.StudentsConfig',
    'superuser',
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'axes',  # Brute-force login protection — pip install django-axes
]


# ==============================================================================
# MIDDLEWARE — ORDER MATTERS
# ==============================================================================
MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.middleware.gzip.GZipMiddleware',
    'students.security.middleware.SecurityHeadersMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    # Messages must be set up before any middleware that may add a
    # message (ForcePasswordChangeMiddleware, tenant blockers, etc.).
    'django.contrib.messages.middleware.MessageMiddleware',
    'students.security.middleware.ForcePasswordChangeMiddleware',
    'axes.middleware.AxesMiddleware',
    'students.school_scope.CurrentSchoolMiddleware',
    'students.security.middleware.TenantIsolationMiddleware',
    'students.security.middleware.SecurityAuditMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    # Close stale DB connections at the end of every request so the
    # auto-save endpoints + async audit logger don't accumulate idle
    # connections until Postgres' max_connections is hit.
    'students.security.middleware.CloseOldConnectionsMiddleware',
]

# Dev: disable browser caching on all responses
if DEBUG:
    # Add no-cache header to every response
    MIDDLEWARE.insert(0, 'school.middleware.NoCacheMiddleware')

# ==============================================================================
# AUTHENTICATION
# ==============================================================================
LOGIN_URL = '/login/'
LOGOUT_REDIRECT_URL = '/login/'

AUTHENTICATION_BACKENDS = [
    # django-axes must wrap the real backend
    'axes.backends.AxesStandaloneBackend',
    'students.backends.SchoolScopedAuthBackend',
]

# ==============================================================================
# BRUTE-FORCE PROTECTION (django-axes)
# ==============================================================================
AXES_FAILURE_LIMIT = 10          # Lock after 10 failed attempts
AXES_COOLOFF_TIME = 0.25         # Locked for 15 minutes
AXES_RESET_ON_SUCCESS = True     # Reset fail counter after successful login
AXES_LOCKOUT_PARAMETERS = ['username', 'ip_address']

# ==============================================================================
# FIELD ENCRYPTION & DATA INTEGRITY
# ==============================================================================
FIELD_ENCRYPTION_KEY = os.environ.get('FIELD_ENCRYPTION_KEY', SECRET_KEY)
DATA_INTEGRITY_KEY = os.environ.get('DATA_INTEGRITY_KEY', SECRET_KEY)

# ==============================================================================
# RATE LIMITING (django cache backend)
# -----------------------------------------------------------------------------
# LocMemCache is per-process and breaks rate limiting with multiple Gunicorn
# workers.  Production MUST use a shared backend (Redis recommended).
# Set MAINAMETRICS_REDIS_URL=redis://127.0.0.1:6379/0 to enable.
# ==============================================================================
_REDIS_URL = os.environ.get('MAINAMETRICS_REDIS_URL', '')

if _REDIS_URL:
    # ── Connection budget ────────────────────────────────────────────────
    # The Windows Redis fork services only ~64 sockets per poll cycle:
    # once the SERVER sees ~63+ connected clients, data arriving on most
    # connections doesn't wake its event loop — every cache call then
    # stalls ~40 ms waiting for the next poll tick (measured: 1.6 ms -> 38 ms
    # exactly at 63 idle connections). The pools below used to grow one
    # connection per Waitress thread (63 observed), pushing the whole
    # server past that cliff. Cap them well under budget instead.
    #
    # BlockingConnectionPool waits for a free connection (instead of the
    # default ConnectionPool, which raises "Too many connections"), so a
    # burst of threads degrades into a few ms of waiting, never an error.
    _REDIS_POOL_OPTIONS = {
        'pool_class': 'redis.connection.BlockingConnectionPool',
        'timeout': 10,
    }
    # school.redis_pool.SharedPoolRedisCache: Django's cache handler is
    # contextvar-local, so each of the 64 Waitress threads used to build its
    # own pool — 50+ sockets, past the ~64-socket cliff above. The shared
    # backend keeps ONE pool per alias (16 + 4 + 4 sockets total).
    CACHES = {
        'default': {
            'BACKEND': 'school.redis_pool.SharedPoolRedisCache',
            'LOCATION': _REDIS_URL,
            'KEY_FUNCTION': 'school.cache_keys.safe_make_key',
            # Rate limiting, sessions, school scope + dashboard caches all
            # share this pool; 16 covers every concurrent request path.
            'OPTIONS': {**_REDIS_POOL_OPTIONS, 'max_connections': 16},
        },
        'csv_upload': {
            'BACKEND': 'school.redis_pool.SharedPoolRedisCache',
            'LOCATION': _REDIS_URL,
            'KEY_FUNCTION': 'school.cache_keys.safe_make_key',
            'POOL_NAMESPACE': 'csv_upload',
            'OPTIONS': {**_REDIS_POOL_OPTIONS, 'max_connections': 4},
        },
        'pdf_generation': {
            'BACKEND': 'school.redis_pool.SharedPoolRedisCache',
            'LOCATION': _REDIS_URL,
            'KEY_FUNCTION': 'school.cache_keys.safe_make_key',
            'POOL_NAMESPACE': 'pdf_generation',
            'OPTIONS': {**_REDIS_POOL_OPTIONS, 'max_connections': 4},
        },
    }
else:
    CACHES = {
        'default': {
            'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
            'KEY_FUNCTION': 'school.cache_keys.safe_make_key',
        },
        'csv_upload': {
            'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
            'KEY_FUNCTION': 'school.cache_keys.safe_make_key',
        },
        'pdf_generation': {
            'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
            'KEY_FUNCTION': 'school.cache_keys.safe_make_key',
        },
    }
RATELIMIT_DISABLE = os.environ.get('RATELIMIT_DISABLE', 'False') == 'True'

# ==============================================================================
# SESSION SECURITY
# ==============================================================================
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = 'Lax'
SESSION_EXPIRE_AT_BROWSER_CLOSE = False
SESSION_ENGINE = 'django.contrib.sessions.backends.cached_db'
SESSION_CACHE_ALIAS = 'default'
SESSION_SAVE_EVERY_REQUEST = False
SESSION_COOKIE_AGE = 60 * 60 * 24 * 14  # 2 weeks

# ==============================================================================
# UPLOAD SIZE LIMITS — prevent OOM from large file uploads
# ==============================================================================
DATA_UPLOAD_MAX_MEMORY_SIZE = 5 * 1024 * 1024   # 5 MB — inline parse limit
FILE_UPLOAD_MAX_MEMORY_SIZE = 5 * 1024 * 1024    # 5 MB — switch to temp file above this


# ==============================================================================
# DATA-IMPORT / MIGRATION DEFAULTS
# ------------------------------------------------------------------------------
# These are the defaults used by the management commands that import /
# restore student rosters from external sources (e.g. scanned mark-entry
# sheets, CSVs).  Override any of them with the matching env var in
# your deployment.
# ==============================================================================
# Phone used to identify a placeholder Guardian row attached to a
# student who has been freshly imported but whose real parent has not
# yet been linked.  Import commands will reuse the same Guardian row
# across all unlinked students of one import run, so the user can
# then re-link them in the admin without ending up with a pile of
# throwaway guardians.
UNLINKED_GUARDIAN_PHONE = os.environ.get(
    'MAINAMETRICS_UNLINKED_GUARDIAN_PHONE', '0700000000',
)
# Name written to the placeholder Guardian row so it's easy to spot
# in the admin and re-link via the link button.
UNLINKED_GUARDIAN_NAME = os.environ.get(
    'MAINAMETRICS_UNLINKED_GUARDIAN_NAME', 'Unlinked — link in Faculty admin',
)

# ── HTTPS / proxy behaviour ────────────────────────────────────────────────
# Every flag is env-overridable so the same image works behind an
# HTTPS-terminating proxy (cloudflared tunnel, Caddy) or plain HTTP.
def env_flag(name, default):
    return os.environ.get(name, str(default)).strip().lower() in ('1', 'true', 'yes', 'on')


# Trust X-Forwarded-Proto from the reverse proxy so Django knows the original
# request was HTTPS. Without this, SECURE_SSL_REDIRECT would loop forever
# behind cloudflared/Caddy.
if env_flag('MAINAMETRICS_SECURE_PROXY', not DEBUG):
    SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')

SESSION_COOKIE_SECURE = env_flag('SESSION_COOKIE_SECURE', not DEBUG)
CSRF_COOKIE_SECURE = env_flag('CSRF_COOKIE_SECURE', not DEBUG)
CSRF_COOKIE_HTTPONLY = False       # JS must read csrftoken cookie for AJAX CSRF
CSRF_COOKIE_SAMESITE = 'Lax'

# Development: HTTP is fine. Production: redirect everything to HTTPS.
SECURE_SSL_REDIRECT = env_flag('SECURE_SSL_REDIRECT', not DEBUG)

# Production only — don't enable in dev (breaks HTTP).
if not DEBUG and env_flag('MAINAMETRICS_HSTS', True):
    SECURE_HSTS_SECONDS = 31536000
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True

# ==============================================================================
# SECURITY HEADERS
# ==============================================================================
SECURE_BROWSER_XSS_FILTER = True
X_FRAME_OPTIONS = 'DENY'
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = 'strict-origin-when-cross-origin'
SECURE_CROSS_ORIGIN_OPENER_POLICY = 'same-origin'


# ==============================================================================
# CSRF TRUSTED ORIGINS (local network dev + deploy override)
# ==============================================================================
_DEFAULT_CSRF_ORIGINS = [
    'http://*.localhost:8000',
    'http://192.168.60.204:8000',
    'http://192.168.56.116:8000',
    'http://192.168.36.186:8000',
    'http://192.168.57.195:8000',
    'http://192.168.213.230:8000',
    'http://192.168.202.230:8000',
    'http://192.168.29.91:8000',
    'http://192.168.62.11:8000',
    'http://10.209.98.230:8000',
    'http://192.168.112.230:8000',
    'http://192.168.1.102:8000',
    'http://192.168.39.127:8000',
    'http://192.168.19.230:8000',
    'http://localhost:8000',
    'http://127.0.0.1:8000',
    'http://192.168.34.218:8000',
    'http://192.168.115.230:8000',
    'http://192.168.75.230:8000',
    'http://192.168.52.230:8000',
    'http://10.231.220.230:8000',
    'http://10.227.19.230:8000',
    'http://192.168.1.100:8000',
    'http://192.168.1.101:8000',
    'http://192.168.37.183:8000',
    'http://192.68.40.20:8000',
    'http://192.168.100.35:8000',
    'http://192.168.36.203:8000',
]

# Deploy override, e.g. CSRF_TRUSTED_ORIGINS=https://my-app.trycloudflare.com
# DEBUG: also trust any origin so same-app fetch POSTs keep working across any
# LAN IP/port (or a tunnel) without editing this file. The CSRF token check
# still applies — this only relaxes the Origin/Referer precondition.
_csrf_default = ','.join(_DEFAULT_CSRF_ORIGINS + (['http://*', 'https://*'] if DEBUG else []))
CSRF_TRUSTED_ORIGINS = env_csv('CSRF_TRUSTED_ORIGINS', _csrf_default)


# ==============================================================================
# DATABASE — credentials from environment
# ==============================================================================
# CONN_MAX_AGE:
#   * Production (DEBUG=False): persistent connections (60s) so a busy
#     worker can reuse them — saves the ~3-15 ms TCP+TLS handshake per
#     request.
#   * Development (DEBUG=True): force connections closed after every
#     request (CONN_MAX_AGE=0). The auto-save endpoints + async audit
#     logger can otherwise open enough connections to exhaust Postgres's
#     default max_connections=100, producing intermittent
#     "OperationalError: too many clients already" errors during local
#     testing.
DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': os.environ.get('DB_NAME', 'school_exam_db'),
        'USER': os.environ.get('DB_USER', 'postgres'),
        'PASSWORD': os.environ.get('DB_PASSWORD', ''),
        'HOST': os.environ.get('DB_HOST', '127.0.0.1'),
        'PORT': os.environ.get('DB_PORT', '5432'),
        'CONN_MAX_AGE': 300,
        'CONN_HEALTH_CHECKS': True,
        'OPTIONS': {
            'connect_timeout': 5,
        },
    },
}


# ==============================================================================
# PASSWORD VALIDATION
# ==============================================================================
AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
     'OPTIONS': {'min_length': 8}},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]


# ==============================================================================
# UNFOLD ADMIN
# ==============================================================================
UNFOLD = {
    "SITE_TITLE": "MAINAMETRICS Superadmin Engine",
    "SITE_HEADER": "MAINAMETRICS",
    "SHOW_METRICS": True,
    "DASHBOARD_CALLBACK": "students.dashboard.get_dashboard_context",
    "SIDEBAR": {
        "show_search": True,
        "navigation": [
            {
                "title": "Core Operations",
                "separator": True,
                "items": [
                    {"title": "Dashboard Overview", "link": "/admin/", "icon": "dashboard"},
                    {"title": "Subscribed Schools", "link": "/admin/students/school/",
                     "icon": "corporate_fare", "description": "Manage school accounts"},
                ],
            },
            {
                "title": "Access & Security",
                "separator": True,
                "items": [
                    {"title": "Global System Users", "link": "/admin/auth/user/", "icon": "manage_accounts"},
                    {"title": "Permission Groups", "link": "/admin/auth/group/", "icon": "gavel"},
                    {"title": "Login Attempts", "link": "/admin/axes/accessattempt/", "icon": "security"},
                ],
            },
        ],
    },
}


ROOT_URLCONF = 'school.urls'

# Parse-once template loaders (see TEMPLATES below). Env-gated so you can
# fall back to the live-reload loaders while editing templates.
if os.environ.get('MAINAMETRICS_TEMPLATE_CACHE', '1') == '0':
    _template_loaders = [
        'django.template.loaders.filesystem.Loader',
        'django.template.loaders.app_directories.Loader',
    ]
else:
    _template_loaders = [
        ('django.template.loaders.cached.Loader', [
            'django.template.loaders.filesystem.Loader',
            'django.template.loaders.app_directories.Loader',
        ]),
    ]

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [
            BASE_DIR / 'school' / 'templates',
            BASE_DIR / 'students' / 'templates',
            BASE_DIR / 'superuser' / 'templates',
        ],
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'students.context_processors.school_context',
            ],
            # Parse every template once and re-use the compiled AST —
            # re-reading + re-parsing cost 26-58 ms per page before.
            # MAINAMETRICS_TEMPLATE_CACHE=0 disables it while you edit
            # templates (then restart the server to pick changes up).
            'loaders': _template_loaders,
        },
    },
]

WSGI_APPLICATION = 'school.wsgi.application'
ASGI_APPLICATION = 'school.asgi.application'

# ── Celery (background queue) ────────────────────────────────────────────
CELERY_BROKER_URL = os.environ.get("CELERY_BROKER_URL", "redis://127.0.0.1:6379/0")
CELERY_RESULT_BACKEND = os.environ.get("CELERY_RESULT_BACKEND", "redis://127.0.0.1:6379/1")
# Workers are launched with -Q default,csv_upload and -Q pdf_generation
# (run_server.py / start_workers.ps1). Celery's built-in default queue is
# named "celery", so without this every bare .delay() — SMS campaign dispatch,
# bulk report PDFs — was published to a queue no worker consumed and sat
# forever. Publish onto "default" so producer and consumers agree, and keep
# the PDF compile job on its dedicated worker pool.
CELERY_TASK_DEFAULT_QUEUE = "default"
CELERY_TASK_ROUTES = {
    "students.tasks.generate_bulk_report_pdf": {"queue": "pdf_generation"},
}
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
CELERY_TIMEZONE = "Africa/Nairobi"
CELERY_ENABLE_UTC = True
CELERY_WORKER_CONCURRENCY = 4
CELERY_WORKER_MAX_TASKS_PER_CHILD = 200
CELERY_WORKER_PREFETCH_MULTIPLIER = 1
CELERY_TASK_TIME_LIMIT = 3600
CELERY_TASK_SOFT_TIME_LIMIT = 3300
CELERY_TASK_ACKS_LATE = True
CELERY_TASK_REJECT_ON_WORKER_LOST = True
CELERY_BROKER_TRANSPORT_OPTIONS = {
    "visibility_timeout": 3600,
    "socket_connect_timeout": 5,
    "socket_timeout": 5,
    "retry_on_timeout": True,
}

# ── Django Channels (WebSocket) ──────────────────────────────────────────
# Host is env-driven so Docker can point at the redis service name.
REDIS_HOST = os.environ.get('REDIS_HOST', '127.0.0.1')
REDIS_PORT = int(os.environ.get('REDIS_PORT', '6379'))
CHANNEL_LAYERS = {
    "default": {
        "BACKEND": "channels_redis.core.RedisChannelLayer",
        "CONFIG": {
            "hosts": [(REDIS_HOST, REDIS_PORT)],
            "capacity": 1000,
        },
    },
}

# ── SMS & PAYMENTS (students/sms adapters) ───────────────────────────────
# All keys are env placeholders — see .env.example. Defaults are the
# offline dev providers (console gateway + mock payments) so the whole
# module works end-to-end with zero credentials.
SMS_PROVIDER = os.environ.get('MAINAMETRICS_SMS_PROVIDER', 'console').strip().lower()
SMS_API_KEY = os.environ.get('MAINAMETRICS_SMS_API_KEY', '')
SMS_API_USERNAME = os.environ.get('MAINAMETRICS_SMS_API_USERNAME', '')
SMS_DEFAULT_SENDER_ID = os.environ.get('MAINAMETRICS_SMS_SENDER_ID', 'MAINAMETRICS').strip() or 'MAINAMETRICS'
# Shared secret for payment / DLR / inbound webhooks (X-SMS-Webhook-Secret).
# Empty = verification disabled (dev only).
SMS_WEBHOOK_SECRET = os.environ.get('MAINAMETRICS_SMS_WEBHOOK_SECRET', '')
# Batch size for the background dispatch worker.
SMS_CHUNK_SIZE = int(os.environ.get('MAINAMETRICS_SMS_CHUNK_SIZE', '100'))

# Payment adapter: 'auto' (M-Pesa when keys exist, else mock), 'mpesa', 'mock'.
PAYMENT_PROVIDER = os.environ.get('MAINAMETRICS_PAYMENT_PROVIDER', 'auto').strip().lower()
MPESA_ENV = os.environ.get('MAINAMETRICS_MPESA_ENV', 'sandbox').strip().lower()
MPESA_CONSUMER_KEY = os.environ.get('MAINAMETRICS_MPESA_CONSUMER_KEY', '')
MPESA_CONSUMER_SECRET = os.environ.get('MAINAMETRICS_MPESA_CONSUMER_SECRET', '')
MPESA_SHORTCODE = os.environ.get('MAINAMETRICS_MPESA_SHORTCODE', '')
MPESA_PASSKEY = os.environ.get('MAINAMETRICS_MPESA_PASSKEY', '')
# Defaults to SITE_URL + the payment webhook path (overridable per tunnel).
MPESA_CALLBACK_URL = os.environ.get('MAINAMETRICS_MPESA_CALLBACK_URL', '')

LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'Africa/Nairobi'
USE_I18N = True
USE_TZ = True

STATIC_URL = '/static/'
STATICFILES_DIRS = [BASE_DIR / 'static']
STATIC_ROOT = BASE_DIR / 'staticfiles'
STATICFILES_FINDERS = [
    'django.contrib.staticfiles.finders.FileSystemFinder',
    'django.contrib.staticfiles.finders.AppDirectoriesFinder',
]

# WhiteNoise static file serving
WHITENOISE_MAX_AGE = 604800  # 1 week browser cache
WHITENOISE_USE_FINDERS = True
WHITENOISE_MANIFEST_STRICT = False
WHITENOISE_AUTOREFRESH = DEBUG  # Auto-refresh in dev only

MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

DJANGO_ADMIN_LOGS_ENABLED = False

# ==============================================================================
# EMAIL — credentials from environment
# ==============================================================================
EMAIL_BACKEND = 'django.core.mail.backends.smtp.EmailBackend'
EMAIL_HOST = 'smtp.gmail.com'
EMAIL_PORT = 587
EMAIL_USE_TLS = True
EMAIL_HOST_USER = os.environ.get('EMAIL_HOST_USER', '')
EMAIL_HOST_PASSWORD = os.environ.get('EMAIL_HOST_PASSWORD', '')
DEFAULT_FROM_EMAIL = f'MAINAMETRICS Portal <{EMAIL_HOST_USER}>'
EMAIL_CHARSET = 'utf-8'
DEFAULT_CHARSET = 'utf-8'

# Public URL used in email links (password reset, welcome credentials, etc.)
SITE_URL = os.environ.get('SITE_URL', 'http://localhost:8000').rstrip('/')

# Password-reset link lifetime: 24 hours (aligns with email/done-page copy;
# also invalidates reset tokens sooner than Django's 3-day default).
PASSWORD_RESET_TIMEOUT = 86400


# ==============================================================================
# SECURITY LOGGING
# ==============================================================================
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'security': {
            'format': '[%(asctime)s] %(levelname)s %(name)s: %(message)s',
            'datefmt': '%Y-%m-%d %H:%M:%S',
        },
    },
    'handlers': {
        'security_file': {
            'class': 'logging.handlers.RotatingFileHandler',
            'filename': BASE_DIR / 'logs' / 'security.log',
            'maxBytes': 5 * 1024 * 1024,  # 5 MB
            'backupCount': 5,
            'formatter': 'security',
        },
        'pdf_file': {
            'class': 'logging.handlers.RotatingFileHandler',
            'filename': BASE_DIR / 'server_err.log',
            'maxBytes': 5 * 1024 * 1024,  # 5 MB
            'backupCount': 3,
            'formatter': 'security',
        },
        'console': {
            'class': 'logging.StreamHandler',
            'formatter': 'security',
        },
    },
    'loggers': {
        'students.backends': {
            'handlers': ['security_file', 'console'],
            'level': 'INFO',
            'propagate': False,
        },
        'students.school_scope': {
            'handlers': ['security_file'],
            'level': 'WARNING',
            'propagate': False,
        },
        'students.security': {
            'handlers': ['security_file', 'console'],
            'level': 'INFO',
            'propagate': False,
        },
        'students.models': {
            'handlers': ['security_file'],
            'level': 'WARNING',
            'propagate': False,
        },
        'axes': {
            'handlers': ['security_file'],
            'level': 'WARNING',
            'propagate': False,
        },
        'pdf_export': {
            'handlers': ['pdf_file', 'console'],
            'level': 'WARNING',
            'propagate': False,
        },
    },
}
