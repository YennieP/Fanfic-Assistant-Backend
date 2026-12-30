from pathlib import Path
from dotenv import load_dotenv
import os
import dj_database_url

# 将.env的内容写入当前进程的环境变量 os.environ
# load_dotenv(override=True)
load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = os.getenv('SECRET_KEY') # Django 用于签名 session、CSRF token 等的密钥。
DEBUG = os.getenv('DEBUG', 'False') == 'True' # 将环境变量中的字符串T/F转换为boolean格式的T/F
ALLOWED_HOSTS = [
    host.strip()
    for host in os.getenv('ALLOWED_HOSTS', 'localhost,127.0.0.1').split(',')
    if host.strip()
] # 从环境变量中获取允许访问的主机名列表；本地默认只允许 localhost

# Railway 的平台健康检查使用固定 Host 请求头；显式允许该主机，避免正常启动的
# deployment 因 Django DisallowedHost 返回 400 而被错误判定为不健康。
RAILWAY_HEALTHCHECK_HOST = 'healthcheck.railway.app'
if RAILWAY_HEALTHCHECK_HOST not in ALLOWED_HOSTS:
    ALLOWED_HOSTS.append(RAILWAY_HEALTHCHECK_HOST)

# 项目中所有已激活的app。用于进行模型发现、数据库迁移等操作。
INSTALLED_APPS = [
    'django.contrib.admin', # admin 后台
    'django.contrib.auth', # 内置用户系统
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'rest_framework', # DRF (Django REST Framework)，用于快速构建RESTful API
    'rest_framework_simplejwt', # JDW，DRF的认证插件
    'corsheaders', # CORS，处理跨域资源共享
    'characters', # 角色卡app
    'users', # 用户app
    'logs',
    'generation',
    'evaluation',
    'examples',
    'activity', # 首页起居注的活动记录
]

MIDDLEWARE = [
    'corsheaders.middleware.CorsMiddleware', # CORS，必须放在第一个，因为必须在响应被其他中间件修改前添加
    'django.middleware.security.SecurityMiddleware', # 提供一系列安全增强功能
    'whitenoise.middleware.WhiteNoiseMiddleware', # 在生产环境（DEBUG=False）中高效地提供静态文件。它需要紧跟 Security，因为WhiteNoise 需要尽早处理静态文件请求，避免不必要的开销
    'logs.middleware.RequestLoggingMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware', # 启用会话支持。
    'django.middleware.common.CommonMiddleware', # 提供一些通用功能,需要访问请求的路径信息，但不需要会话数据
    'django.middleware.csrf.CsrfViewMiddleware', # 跨站请求伪造（CSRF）保护
    'django.contrib.auth.middleware.AuthenticationMiddleware', # 将用户与请求关联
    'django.contrib.messages.middleware.MessageMiddleware', # 支持一次性消息（如操作成功/失败提示）
    'django.middleware.clickjacking.XFrameOptionsMiddleware', # 防止点击劫持（clickjacking）
]

ROOT_URLCONF = 'core.urls' # URL 路由配置, 指定 Django 项目的根 URL 配置文件

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates', # 指定使用的模板引擎类(负责加载、编译和渲染模板)
        'DIRS': [], # 指定自定义模板目录的列表
        'APP_DIRS': True, # 控制 Django 是否在每个已安装的应用（INSTALLED_APPS 中的每个应用）的 templates 子目录中自动查找模板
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

# PostgreSQL 连接的「快速失败」参数（libpq 连接参数，经 psycopg2 透传）。
# 背景：Postgres 重新部署时旧实例下线、新实例接管有几秒空窗。之前没有任何超时，
# 一次 /health/ 请求在空窗里卡了约 270 秒才返回 503；gunicorn gthread 的 --timeout
# 管不到卡在单个线程里的请求。目标是数据库不可达时请求在几秒内失败，而不是挂几分钟。
POSTGRES_FAST_FAIL_OPTIONS = {
    # 建立新连接最多等 5 秒（libpq 对每个候选地址分别计时）。Railway 私网里正常建连
    # 远低于 1 秒，5 秒足够容纳偶发抖动，又能让停机空窗里的请求很快拿到错误。
    # 注意：libpq 的主机名解析（getaddrinfo）发生在计时之外，不受这个值约束。
    'connect_timeout': 5,
    # 开启 TCP keepalive，及时发现「对端已消失但没发 RST」的空闲长连接
    # （conn_max_age=600 会让连接空闲保留最多 10 分钟）。空闲 30 秒后开始探测，
    # 每 10 秒一次，连续 3 次无响应即判定断开：死连接约 60 秒内被系统关掉，
    # 探测流量对数据库可以忽略。
    'keepalives': 1,
    'keepalives_idle': 30,
    'keepalives_interval': 10,
    'keepalives_count': 3,
    # 已发出的数据 10 秒内没有收到 TCP 确认就断开（Linux TCP_USER_TIMEOUT，单位毫秒；
    # 其他系统上 libpq 会忽略）。keepalive 只管空闲连接，管不到「复用旧长连接发出
    # 查询后对端已消失」的情况；这个值补上这一段。它只看 TCP 层确认，不会打断
    # 数据库正常执行中的慢查询。
    'tcp_user_timeout': 10000,
}


def build_database_config(database_url):
    """把 DATABASE_URL 解析成 Django 数据库配置，PostgreSQL 时附带快速失败参数。"""
    config = dj_database_url.parse(
        database_url,
        conn_max_age=600,
        # 复用长连接前先检查它是否仍可用；旧连接已失效时 Django 会丢弃并重新建连，
        # 而不是让本次请求直接撞上失效连接报错。
        conn_health_checks=True,
    )
    if config.get('ENGINE') == 'django.db.backends.postgresql':
        # URL 查询串里显式写的同名参数（如 ?connect_timeout=10）优先，方便临时调整。
        config['OPTIONS'] = {**POSTGRES_FAST_FAIL_OPTIONS, **config.get('OPTIONS', {})}
    return config


# 数据库：优先读 DATABASE_URL（Railway 注入），fallback 到本地 SQLite
DATABASE_URL = os.getenv('DATABASE_URL')
if DATABASE_URL:
    DATABASES = {
        'default': build_database_config(DATABASE_URL)
    }
else:
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': BASE_DIR / 'db.sqlite3',
        }
    }

AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

LANGUAGE_CODE = 'zh-hans'
TIME_ZONE = 'Asia/Shanghai'
USE_I18N = True
USE_TZ = True

STATIC_URL = 'static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'
STATICFILES_STORAGE = 'whitenoise.storage.CompressedManifestStaticFilesStorage'

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

REST_FRAMEWORK = {
    'EXCEPTION_HANDLER': 'core.exceptions.custom_exception_handler',
    'DEFAULT_AUTHENTICATION_CLASSES': (
        'rest_framework_simplejwt.authentication.JWTAuthentication',
    ),
    'DEFAULT_PERMISSION_CLASSES': (
        'rest_framework.permissions.IsAuthenticated',
    ),
    'DEFAULT_RENDERER_CLASSES': (
        'djangorestframework_camel_case.render.CamelCaseJSONRenderer',
        'djangorestframework_camel_case.render.CamelCaseBrowsableAPIRenderer',
    ),
    'DEFAULT_PARSER_CLASSES': (
        'djangorestframework_camel_case.parser.CamelCaseJSONParser',
    ),
}

from datetime import timedelta
SIMPLE_JWT = {
    'ACCESS_TOKEN_LIFETIME': timedelta(days=1),
    'REFRESH_TOKEN_LIFETIME': timedelta(days=7),
}

CORS_ALLOWED_ORIGINS = os.getenv('CORS_ALLOWED_ORIGINS', 'http://localhost:5173').split(',')

# CSRF：信任来自这些域名的请求（Django Admin 登录需要）
# 环境变量示例：https://web-production-29e7.up.railway.app,https://your-frontend.up.railway.app
CSRF_TRUSTED_ORIGINS = os.getenv('CSRF_TRUSTED_ORIGINS', 'http://localhost:5173').split(',')

ENCRYPTION_KEY = os.getenv('ENCRYPTION_KEY', '')

# ── 日志配置 ──────────────────────────────────────────────────────────────────
# Railway 部署时所有输出通过 stdout 收集，StreamHandler 是最合适的 handler。
# LOG_LEVEL 可通过环境变量覆盖（默认 WARNING，不记录 Django 内部 DEBUG/INFO 噪音）。
# 应用层日志（generation/evaluation/examples 等）继承 root，级别 = LOG_LEVEL。
# django.request 独立配置：ERROR 级别记录 5xx，400-499 不记录（属于正常业务）。
LOG_LEVEL = os.getenv('LOG_LEVEL', 'WARNING')

LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'filters': {
        'safe_gemini_warning': {
            '()': 'generation.diagnostics.SafeGeminiWarningFilter',
        },
    },
    'formatters': {
        'standard': {
            # asctime levelname name: message
            # 例：2026-05-04 11:00:00,123 ERROR generation.providers.gemini: Gemini 503 ...
            'format': '{asctime} {levelname} {name}: {message}',
            'style': '{',
        },
    },
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
            'formatter': 'standard',
            'filters': ['safe_gemini_warning'],
        },
    },
    'root': {
        # 所有未单独配置的 logger 的兜底 handler
        'handlers': ['console'],
        'level': LOG_LEVEL,
    },
    'loggers': {
        'py.warnings': {
            'handlers': ['console'],
            'level': 'WARNING',
            'propagate': False,
        },
        'generation.providers.gemini': {
            'handlers': ['console'],
            # Safe capacity telemetry contains only model/status/token counts.
            # Keep it visible when the application-wide default is WARNING.
            'level': 'INFO',
            'propagate': False,
        },
        'django': {
            'handlers': ['console'],
            # INFO：记录启动信息和请求日志（Railway log panel 可见）
            'level': 'INFO',
            'propagate': False,
        },
        'django.request': {
            'handlers': ['console'],
            # ERROR：只记录 5xx，4xx（用户错误）不记录
            'level': 'ERROR',
            'propagate': False,
        },
        'django.db.backends': {
            'handlers': ['console'],
            # WARNING：记录慢查询等数据库异常，不记录每条 SQL（太噪）
            'level': 'WARNING',
            'propagate': False,
        },
    },
}
