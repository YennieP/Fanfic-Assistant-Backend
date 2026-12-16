"""生产数据库连接的快速失败设置。

这些测试只解析配置，不建立任何数据库连接；用到的 DATABASE_URL 都是虚构地址。
"""
import runpy
from pathlib import Path

import dotenv
import psycopg2.extensions
import pytest

from core.settings import POSTGRES_FAST_FAIL_OPTIONS, build_database_config

SETTINGS_PATH = Path(__file__).resolve().parent.parent / 'core' / 'settings.py'
FAKE_POSTGRES_URL = 'postgres://fake-user:fake-password@db.invalid:5432/fake_db'

EXPECTED_OPTIONS = {
    'connect_timeout': 5,
    'keepalives': 1,
    'keepalives_idle': 30,
    'keepalives_interval': 10,
    'keepalives_count': 3,
    'tcp_user_timeout': 10000,
}


def load_settings(monkeypatch, database_url):
    """在隔离的命名空间里执行 core/settings.py，不读本机 .env，也不改动已加载的设置。"""
    monkeypatch.setattr(dotenv, 'load_dotenv', lambda *args, **kwargs: False)
    if database_url is None:
        monkeypatch.delenv('DATABASE_URL', raising=False)
    else:
        monkeypatch.setenv('DATABASE_URL', database_url)
    return runpy.run_path(str(SETTINGS_PATH))


def test_fast_fail_option_values_are_pinned():
    assert POSTGRES_FAST_FAIL_OPTIONS == EXPECTED_OPTIONS


def test_database_url_branch_applies_fast_fail_settings(monkeypatch):
    settings = load_settings(monkeypatch, FAKE_POSTGRES_URL)
    default = settings['DATABASES']['default']

    assert default['ENGINE'] == 'django.db.backends.postgresql'
    assert default['CONN_MAX_AGE'] == 600
    assert default['CONN_HEALTH_CHECKS'] is True
    assert default['OPTIONS'] == EXPECTED_OPTIONS


def test_url_query_options_are_kept_and_explicit_values_win():
    config = build_database_config(f'{FAKE_POSTGRES_URL}?sslmode=require&connect_timeout=10')

    assert config['OPTIONS']['sslmode'] == 'require'
    assert config['OPTIONS']['connect_timeout'] == 10
    assert config['OPTIONS']['tcp_user_timeout'] == 10000


def test_fast_fail_options_are_valid_libpq_keywords():
    # PQconninfoParse 会拒绝未知参数名；这里用驱动自带的 libpq 校验拼写，不发起连接。
    parsed = psycopg2.extensions.parse_dsn(
        psycopg2.extensions.make_dsn(**POSTGRES_FAST_FAIL_OPTIONS)
    )
    assert parsed == {key: str(value) for key, value in POSTGRES_FAST_FAIL_OPTIONS.items()}


def test_non_postgres_database_url_gets_no_libpq_options():
    config = build_database_config('sqlite:///fake.sqlite3')

    assert config['ENGINE'] == 'django.db.backends.sqlite3'
    assert 'connect_timeout' not in config.get('OPTIONS', {})


def test_local_sqlite_fallback_is_unchanged(monkeypatch):
    settings = load_settings(monkeypatch, None)

    assert settings['DATABASES'] == {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': settings['BASE_DIR'] / 'db.sqlite3',
        }
    }


def test_test_settings_keep_in_memory_sqlite():
    from django.conf import settings

    # pytest-django 建测试库时会改写 NAME，所以这里只断言引擎和 OPTIONS。
    assert settings.DATABASES['default']['ENGINE'] == 'django.db.backends.sqlite3'
    assert 'connect_timeout' not in settings.DATABASES['default'].get('OPTIONS', {})


@pytest.mark.parametrize('scheme', ['postgres', 'postgresql', 'pgsql'])
def test_all_postgres_schemes_get_fast_fail_options(scheme):
    config = build_database_config(f'{scheme}://fake-user:fake-password@db.invalid:5432/fake_db')

    assert config['OPTIONS'] == EXPECTED_OPTIONS
