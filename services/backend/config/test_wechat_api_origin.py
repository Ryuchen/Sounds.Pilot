"""微信 H5 设置映射的环境变量回归测试（独立进程，避免污染当前设置）。"""
import os
from pathlib import Path
import subprocess
import sys

from django.test import SimpleTestCase


BACKEND = Path(__file__).resolve().parent.parent


class WechatSettingsMappingTest(SimpleTestCase):
    def read_origin(self, value=None):
        env = {key: item for key, item in os.environ.items()
               if key not in ('WECHAT_H5_API_ORIGIN', 'DJANGO_SETTINGS_MODULE')
               and not key.startswith('WECHAT_H5_APPID')}
        if value is not None:
            env['WECHAT_H5_API_ORIGIN'] = value
        env['PYTHONDONTWRITEBYTECODE'] = '1'
        env['PYTHONPATH'] = str(BACKEND)
        result = subprocess.run(
            [sys.executable, '-c',
             'from config import settings; print(repr(settings.WECHAT_H5_API_ORIGIN))'],
            cwd=BACKEND, env=env, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_default_is_empty_and_environment_value_is_mapped(self):
        self.assertEqual(self.read_origin(), "''")
        self.assertEqual(self.read_origin('https://api.example.com'), "'https://api.example.com'")

    def test_current_process_is_not_polluted(self):
        os.environ['WECHAT_H5_API_ORIGIN'] = 'https://polluted.example.com'
        try:
            self.assertEqual(self.read_origin(), "''")
        finally:
            os.environ.pop('WECHAT_H5_API_ORIGIN', None)
