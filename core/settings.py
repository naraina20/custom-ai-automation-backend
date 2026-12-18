"""
Django settings for core project.
BodhixTech Agent Systems - Agentic Tool Gateway & Tax Engine
"""

from pathlib import Path
import socket
from urllib.parse import urlparse, unquote
from decouple import config, Csv

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent

# Security and Debug
SECRET_KEY = config('SECRET_KEY', default='customaitools-ai-super-secret-gateway-key-34b8aee8-2026-production')
DEBUG = config('DEBUG', default=True, cast=bool)
ALLOWED_HOSTS = ['*'] if DEBUG else ['api.customaitools.bodhixtech.in']
CSRF_TRUSTED_ORIGINS = (
    ['http://localhost:3000', 'http://127.0.0.1:8000'] if DEBUG
    else ['https://api.customaitools.bodhixtech.in']
)
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
USE_X_FORWARDED_HOST = True

# Application definition - Daphne must be listed first before staticfiles
INSTALLED_APPS = [
    'daphne',
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    
    # Third-party apps
    'rest_framework',
    'channels',
    
    # Local apps
    'tools.apps.ToolsConfig',
    'tax_chat.apps.TaxChatConfig',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'core.urls'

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
            ],
        },
    },
]

WSGI_APPLICATION = 'core.wsgi.application'
ASGI_APPLICATION = 'core.asgi.application'

# Database Configuration with PostgreSQL and resilient local development fallback
DATABASE_URL = config('DATABASE_URL', default=f"sqlite:///{BASE_DIR / 'db.sqlite3'}")

def _check_socket(host: str, port: int) -> bool:
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(2.5)
        res = sock.connect_ex((host, int(port)))
        sock.close()
        return res == 0
    except Exception:
        return False

if DATABASE_URL.startswith(('postgres://', 'postgresql://')):
    parsed_db = urlparse(DATABASE_URL)
    pg_host = parsed_db.hostname or 'localhost'
    pg_port = parsed_db.port or 5432
    pg_user = unquote(parsed_db.username or 'postgres')
    pg_password = unquote(parsed_db.password or '')
    pg_name = parsed_db.path.lstrip('/') or 'postgres'

    is_remote = pg_host not in ('localhost', '127.0.0.1')

    # Supabase Transaction Pooler Optimization:
    # Port 5432 on Supabase pooler runs in 'session' mode (max 15 connections total).
    # Port 6543 runs in 'transaction' mode (handles high concurrency without session limits).
    is_supabase_pooler = 'pooler.supabase.com' in pg_host
    if is_supabase_pooler and pg_port == 5432:
        pg_port = 6543

    db_options = {
        'connect_timeout': 10,
    }
    if is_supabase_pooler or pg_port == 6543:
        # Supabase transaction pooler (port 6543) requires disabling server-side cursors
        db_options['options'] = '-c search_path=public'
        DISABLE_SERVER_SIDE_CURSORS = True
    else:
        DISABLE_SERVER_SIDE_CURSORS = False

    # If PostgreSQL host & port are reachable, use PostgreSQL; otherwise fallback to local SQLite
    if _check_socket(pg_host, pg_port):
        DATABASES = {
            'default': {
                'ENGINE': 'django.db.backends.postgresql',
                'NAME': pg_name,
                'USER': pg_user,
                'PASSWORD': pg_password,
                'HOST': pg_host,
                'PORT': str(pg_port),
                'CONN_MAX_AGE': config('DB_CONN_MAX_AGE', default=0, cast=int),
                'OPTIONS': db_options,
                'DISABLE_SERVER_SIDE_CURSORS': DISABLE_SERVER_SIDE_CURSORS,
            }
        }
    else:
        # Fallback to local SQLite when local Postgres port is offline to prevent crashes
        DATABASES = {
            'default': {
                'ENGINE': 'django.db.backends.sqlite3',
                'NAME': BASE_DIR / 'db.sqlite3',
            }
        }
else:
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': BASE_DIR / 'db.sqlite3',
        }
    }

# Channels & Redis Layer Configuration
REDIS_URL = config('REDIS_URL', default='redis://127.0.0.1:6379/0')
parsed_redis = urlparse(REDIS_URL)
redis_host = parsed_redis.hostname or '127.0.0.1'
redis_port = parsed_redis.port or 6379

if _check_socket(redis_host, redis_port):
    CHANNEL_LAYERS = {
        'default': {
            'BACKEND': 'channels_redis.core.RedisChannelLayer',
            'CONFIG': {
                'hosts': [REDIS_URL],
            },
        },
    }
else:
    CHANNEL_LAYERS = {
        'default': {
            'BACKEND': 'channels.layers.InMemoryChannelLayer',
        },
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
STATIC_URL = 'static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'

# Media files (User uploads, OCR temporary images, Generated PDFs)
MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'
TEMP_TOOL_IMAGES_DIR = MEDIA_ROOT / 'temp_tool_images'
TEMP_TOOL_IMAGES_DIR.mkdir(parents=True, exist_ok=True)

# Default primary key field type
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# REST Framework Configuration
REST_FRAMEWORK = {
    'DEFAULT_RENDERER_CLASSES': [
        'rest_framework.renderers.JSONRenderer',
        'rest_framework.renderers.BrowsableAPIRenderer',
    ],
    'DEFAULT_PARSER_CLASSES': [
        'rest_framework.parsers.JSONParser',
        'rest_framework.parsers.FormParser',
        'rest_framework.parsers.MultiPartParser',
    ],
    'DEFAULT_AUTHENTICATION_CLASSES': [
        'core.authentication.ClerkJWTAuthentication',
    ],
}

CLERK_SECRET_KEY = config('CLERK_SECRET_KEY', default='')

# Google OAuth 2.0 Credentials (from Google Cloud Console -> APIs & Services -> Credentials)
GOOGLE_OAUTH_CLIENT_ID = config('GOOGLE_OAUTH_CLIENT_ID', default=config('GOOGLE_CLIENT_ID', default=''))
GOOGLE_OAUTH_CLIENT_SECRET = config('GOOGLE_OAUTH_CLIENT_SECRET', default=config('GOOGLE_CLIENT_SECRET', default=''))
GOOGLE_OAUTH_REDIRECT_URI = config(
    'GOOGLE_OAUTH_REDIRECT_URI',
    default='http://localhost:3000/api/proxy/oauth/google/callback/'
)
GOOGLE_DEVELOPER_KEY = config('GOOGLE_DEVELOPER_KEY', default=config('GEMINI_API_KEY', default=''))



# Brand & Custom Brevo SMTP Configuration
COMPANY_NAME = config('COMPANY_NAME', default="BodhixTech")

# Brevo SMTP Configuration (Primary Provider)
BRAVO_HOST = config('BRAVO_HOST', default='smtp-relay.brevo.com')
BRAVO_PORT = config('BRAVO_PORT', default=587, cast=int)
BRAVO_USER = config('BRAVO_USER', default='')
BRAVO_PASS = config('BRAVO_PASS', default='')

# Contextual Sender Addresses for Brevo
BRAVO_HELLO_EMAIL = config('BRAVO_HELLO_EMAIL', default='hello.cutomaitools@bodhixtech.in')
BRAVO_SUPPORT_EMAIL = config('BRAVO_SUPPORT_EMAIL', default='support.cutomaitools@bodhixtech.in')
BRAVO_INFO_EMAIL = config('BRAVO_INFO_EMAIL', default='info.cutomaitools@bodhixtech.in')

COMPANY_SUPPORT_EMAIL = config('COMPANY_SUPPORT_EMAIL', default=BRAVO_SUPPORT_EMAIL)

# Set Brevo as PRIMARY SMTP backend whenever credentials exist in .env
EMAIL_BACKEND = config('EMAIL_BACKEND', default='django.core.mail.backends.smtp.EmailBackend')
if BRAVO_HOST and BRAVO_USER and BRAVO_PASS:
    EMAIL_HOST = config('EMAIL_HOST', default=BRAVO_HOST)
    EMAIL_PORT = config('EMAIL_PORT', default=BRAVO_PORT, cast=int)
    EMAIL_USE_TLS = config('EMAIL_USE_TLS', default=True, cast=bool)
    EMAIL_HOST_USER = config('EMAIL_HOST_USER', default=BRAVO_USER)
    EMAIL_HOST_PASSWORD = config('EMAIL_HOST_PASSWORD', default=BRAVO_PASS)
    DEFAULT_FROM_EMAIL = config('DEFAULT_FROM_EMAIL', default=f"{COMPANY_NAME} <{BRAVO_INFO_EMAIL}>")
else:
    EMAIL_HOST = config('EMAIL_HOST', default='smtp.gmail.com')
    EMAIL_PORT = config('EMAIL_PORT', default=587, cast=int)
    EMAIL_USE_TLS = config('EMAIL_USE_TLS', default=True, cast=bool)
    EMAIL_HOST_USER = config('EMAIL_HOST_USER', default='')
    EMAIL_HOST_PASSWORD = config('EMAIL_HOST_PASSWORD', default='')
    DEFAULT_FROM_EMAIL = config('DEFAULT_FROM_EMAIL', default=f"{COMPANY_NAME} <{BRAVO_SUPPORT_EMAIL}>")

# Default LLM Providers & Keys
GEMINI_API_KEY = config('GEMINI_API_KEY', default='')
GEMINI_MODELS_POOL = config(
    'GEMINI_MODELS_POOL',
    default='gemini-3.8-flash,gemini-3.6-flash,gemini-3.5-flash-lite,gemini-3.1-flash-lite',
    cast=Csv()
)
GROQ_API_KEY = config('GROQ_API_KEY', default='')
GROQ_MODELS_POOL = config(
    'GROQ_MODELS_POOL',
    default='openai/gpt-oss-20b,llama-3.1-8b-instant,qwen/qwen3.8-27b,openai/gpt-oss-120b',
    cast=Csv()
)
HF_GRAVITA_ENDPOINT = config('HF_GRAVITA_ENDPOINT', default='https://hf.space')
HF_TOKEN = config('HF_TOKEN', default='')

# Disable default loggers; all application logs go through core.logger.app_logger
LOGGING = {
    'version': 1,
    'disable_existing_loggers': True,
    'handlers': {
        'null': {
            'class': 'logging.NullHandler',
        },
    },
    'root': {
        'handlers': ['null'],
        'level': 'CRITICAL',
    },
    'loggers': {
        'django': {
            'handlers': ['null'],
            'level': 'CRITICAL',
            'propagate': False,
        },
        'django.request': {
            'handlers': ['null'],
            'level': 'CRITICAL',
            'propagate': False,
        },
        'django.server': {
            'handlers': ['null'],
            'level': 'CRITICAL',
            'propagate': False,
        },
        'tools': {
            'handlers': ['null'],
            'level': 'CRITICAL',
            'propagate': False,
        },
        'tax_chat': {
            'handlers': ['null'],
            'level': 'CRITICAL',
            'propagate': False,
        },
        'core': {
            'handlers': ['null'],
            'level': 'CRITICAL',
            'propagate': False,
        },
    },
}

