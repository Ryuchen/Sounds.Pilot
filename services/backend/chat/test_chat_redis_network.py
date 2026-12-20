"""Real multi-process chat delivery and history recovery with isolated Redis."""
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory

import redis
from django.conf import settings
from django.db import connection
from django.test import TransactionTestCase

from club_accounts.services import get_or_create_account_for_legacy_user, link_legacy_relations
from club_accounts.tokens import issue_account_tokens
from console.models import AdminMembership
from orders.tests.factories import make_console_user, make_user


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


class ChatRedisNetworkTest(TransactionTestCase):
    def test_two_staff_and_boss_receive_and_recover_real_messages(self):
        node = shutil.which('node')
        database = os.environ.get('PILOT_ASGI_NETWORK_TEST_DB')
        if os.environ.get('PILOT_ASGI_REDIS_NETWORK') != '1' or not node or not database or connection.settings_dict['NAME'] != database:
            self.skipTest('requires explicitly isolated ASGI database and Redis network opt-in')

        boss, first, second, unrelated, no_chat = (
            make_user(), make_console_user(['chat:view', 'chat:reply']),
            make_console_user(['chat:view', 'chat:reply']), make_user(), make_console_user(['order:view']),
        )
        accounts = []
        for user in (boss, first, second, unrelated, no_chat):
            account = get_or_create_account_for_legacy_user(user)
            link_legacy_relations(user, account)
            accounts.append(account)
        for user, account in ((first, accounts[1]), (second, accounts[2]), (no_chat, accounts[4])):
            AdminMembership.objects.filter(user=user).update(account=account)

        ports = set()
        while len(ports) < 3:
            ports.add(free_port())
        redis_port, http_port, socket_port = ports
        password = secrets.token_hex(16)
        media_root = TemporaryDirectory(prefix='pilot-chat-redis-media-')
        self.addCleanup(media_root.cleanup)
        env = {**os.environ, 'DJANGO_SETTINGS_MODULE': 'config.asgi_redis_network_test_settings',
               'PILOT_ASGI_TEST_REDIS_URL': f'redis://:{password}@127.0.0.1:{redis_port}/0',
               'PILOT_ASGI_TEST_REDIS_PREFIX': 'pilot_asgi_test_' + secrets.token_hex(8),
               'PILOT_ASGI_TEST_MEDIA_ROOT': media_root.name,
               'WECHAT_APPID': '', 'WECHAT_SECRET': '', 'KOOK_ENABLED': 'false',
               'WECOM_DISPATCH_ENABLED': 'false'}
        processes = []
        redis_client = redis.Redis(host='127.0.0.1', port=redis_port, password=password, socket_timeout=.2)
        flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
        container_name = 'pilot-chat-network-' + secrets.token_hex(6)
        docker = ['wsl.exe', '-d', 'PILOT-Ubuntu-24.04', '-u', 'root', '--', 'docker']
        try:
            server = subprocess.Popen(docker + ['run', '--rm', '--name', container_name,
                '-p', f'127.0.0.1:{redis_port}:6379', 'redis:alpine',
                'redis-server', '--save', '', '--appendonly', 'no', '--requirepass', password],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)
            processes.append(server)
            for _ in range(150):
                if server.poll() is not None:
                    self.fail('isolated Redis exited before startup')
                try:
                    if redis_client.ping():
                        break
                except redis.RedisError:
                    time.sleep(.1)
            else:
                self.fail('isolated Redis did not start')
            for port in (http_port, socket_port):
                proc = subprocess.Popen([sys.executable, '-m', 'daphne', '-b', '127.0.0.1', '-p', str(port),
                    'config.asgi:application'], cwd=settings.BASE_DIR, env=env, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, creationflags=flags)
                processes.append(proc)
                for _ in range(150):
                    if proc.poll() is not None:
                        self.fail('isolated ASGI server exited before startup')
                    try:
                        with socket.create_connection(('127.0.0.1', port), timeout=.2):
                            break
                    except OSError:
                        time.sleep(.1)
                else:
                    self.fail('isolated ASGI server did not start')
            self.assertNotEqual(processes[1].pid, processes[2].pid)
            repo = Path(settings.BASE_DIR).parent.parent
            result = subprocess.run([node, str(repo / 'scripts/asgi-chat-network.cjs')],
                input=json.dumps({'httpPort': http_port, 'socketPort': socket_port,
                    'tokens': [issue_account_tokens(account)[0] for account in accounts]}),
                text=True, encoding='utf-8', capture_output=True, timeout=45, cwd=repo)
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        finally:
            for proc in processes[1:]:
                proc.terminate()
            for proc in processes[1:]:
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=10)
            try:
                redis_client.shutdown(nosave=True)
            except redis.RedisError:
                pass
            # Keep teardown scoped to this test's disposable Redis instance.
            subprocess.run(docker + ['stop', container_name],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if processes:
                try:
                    processes[0].wait(timeout=10)
                except subprocess.TimeoutExpired:
                    processes[0].terminate()
                    processes[0].wait(timeout=10)
