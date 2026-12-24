"""Real MySQL tenant regression for local Docker and the historical preview."""
import os

from config.test_isolation import clone_mysql_databases, store_isolation_settings

if os.environ.get('PILOT_DOCKER_MYSQL_TESTS') == '1':
    from .container_test_settings import *  # noqa: F403

    if DATABASES['default']['HOST'] != 'db' or DATABASES['default']['USER'] != 'pilot_test_docker':  # noqa: F405
        raise RuntimeError('Docker tenant tests must use the dedicated regression service and account.')
    ISOLATED_CONTROL_PLANE = True
    TEST_RUNNER = 'django.test.runner.DiscoverRunner'
    COMPLIANCE_ALLOW_BUILTIN_BOOTSTRAP = True
    _schemas = {'default': 'pilot_test_docker_regression_control',
                'store_a': 'pilot_test_stores_a_20261104', 'store_b': 'pilot_test_stores_b_20261104'}
else:
    from .fronted_mysql_test_settings import *  # noqa: F403

    _schemas = {'default': 'pilot_test_stores_a_20261104', 'store_b': 'pilot_test_stores_b_20261104'}

DATABASES = clone_mysql_databases(DATABASES['default'], _schemas)  # noqa: F405
globals().update(
    store_isolation_settings(
        tuple(alias for alias in _schemas if alias != 'default'),
        disable_external_webhooks=False,
    )
)
LOGIN_OTP_REQUIRED = False
