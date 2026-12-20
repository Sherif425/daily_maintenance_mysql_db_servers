"""Django settings for the MySQL health check app.

Everything environment specific is read from environment variables so the same
code runs on a laptop, a VM or in a container. See README.md for the full list.
"""

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def env_bool(name, default=False):
    return os.environ.get(name, str(default)).lower() in ("1", "true", "yes", "on")


DEBUG = env_bool("DJANGO_DEBUG", False)

SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY")
if not SECRET_KEY:
    if DEBUG:
        SECRET_KEY = "dev-only-insecure-key-change-me"
    else:
        raise RuntimeError("Set DJANGO_SECRET_KEY (or DJANGO_DEBUG=1 for local development).")

ALLOWED_HOSTS = [
    h.strip() for h in os.environ.get("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",") if h.strip()
]
CSRF_TRUSTED_ORIGINS = [o.strip() for o in os.environ.get("DJANGO_CSRF_TRUSTED_ORIGINS", "").split(",") if o.strip()]

# Key used to encrypt the MySQL passwords stored for monitored servers.
# Generate one with:  python manage.py generate_key
FIELD_ENCRYPTION_KEY = os.environ.get("FIELD_ENCRYPTION_KEY", "")

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "monitor",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "mysqlhealth.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "mysqlhealth.wsgi.application"

# The app's own database (where servers, check runs and findings are stored).
# Defaults to SQLite. Set APP_DB_ENGINE=mysql and the APP_DB_* variables to
# keep it in MySQL instead (needs the mysqlclient package).
if os.environ.get("APP_DB_ENGINE", "sqlite") == "mysql":
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.mysql",
            "NAME": os.environ.get("APP_DB_NAME", "mysqlhealth"),
            "USER": os.environ.get("APP_DB_USER", "mysqlhealth"),
            "PASSWORD": os.environ.get("APP_DB_PASSWORD", ""),
            "HOST": os.environ.get("APP_DB_HOST", "127.0.0.1"),
            "PORT": os.environ.get("APP_DB_PORT", "3306"),
            "OPTIONS": {"charset": "utf8mb4"},
        }
    }
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": os.environ.get("APP_DB_PATH", str(BASE_DIR / "db.sqlite3")),
        }
    }

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = os.environ.get("DJANGO_TIME_ZONE", "UTC")
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedStaticFilesStorage"},
}

if not DEBUG:
    SESSION_COOKIE_SECURE = env_bool("DJANGO_SECURE_COOKIES", True)
    CSRF_COOKIE_SECURE = env_bool("DJANGO_SECURE_COOKIES", True)

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

LOGIN_URL = "/accounts/login/"
LOGIN_REDIRECT_URL = "/"
LOGOUT_REDIRECT_URL = "/accounts/login/"

# Health-check tuning. All thresholds can be overridden with environment variables.
MYSQLHEALTH = {
    "CONNECT_TIMEOUT": int(os.environ.get("MH_CONNECT_TIMEOUT", 5)),
    "READ_TIMEOUT": int(os.environ.get("MH_READ_TIMEOUT", 60)),
    "LONG_QUERY_SECONDS": int(os.environ.get("MH_LONG_QUERY_SECONDS", 300)),
    "LONG_TRX_SECONDS": int(os.environ.get("MH_LONG_TRX_SECONDS", 600)),
    "LOCK_WAIT_SECONDS": int(os.environ.get("MH_LOCK_WAIT_SECONDS", 60)),
    "REPLICA_LAG_WARNING": int(os.environ.get("MH_REPLICA_LAG_WARNING", 60)),
    "REPLICA_LAG_ERROR": int(os.environ.get("MH_REPLICA_LAG_ERROR", 300)),
    "GR_QUEUE_WARNING": int(os.environ.get("MH_GR_QUEUE_WARNING", 1000)),
    "CONNECTION_USAGE_WARNING": float(os.environ.get("MH_CONNECTION_USAGE_WARNING", 0.85)),
    "FRAGMENTED_MIN_BYTES": int(os.environ.get("MH_FRAGMENTED_MIN_BYTES", 100 * 1024 * 1024)),
    "FRAGMENTED_RATIO": float(os.environ.get("MH_FRAGMENTED_RATIO", 0.2)),
    "ERROR_LOG_HOURS": int(os.environ.get("MH_ERROR_LOG_HOURS", 24)),
    "ROUTER_STALE_HOURS": int(os.environ.get("MH_ROUTER_STALE_HOURS", 24)),
    "KEEP_RUNS_DAYS": int(os.environ.get("MH_KEEP_RUNS_DAYS", 90)),
    # Path to MySQL Shell. Used for InnoDB Cluster fixes (rejoinInstance, rescan).
    "MYSQLSH_PATH": os.environ.get("MH_MYSQLSH_PATH", "mysqlsh"),
}

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    "loggers": {"monitor": {"handlers": ["console"], "level": os.environ.get("MH_LOG_LEVEL", "INFO")}},
}
