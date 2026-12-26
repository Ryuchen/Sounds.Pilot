"""SA14 regression with real tenant row locks and control database outages."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, time, timedelta
import os
from select import select
import socket
from socketserver import BaseRequestHandler, ThreadingTCPServer
from threading import Event, Thread
from time import monotonic, sleep
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.conf import settings
from django.db import DatabaseError, close_old_connections, connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from club_accounts.license_quota import LicenseAdmissionError, lock_category
from club_accounts.models import ClubAccount, LicenseQuotaLock
from club_accounts.tokens import issue_account_tokens
from common.mysql_test_support import mysql_locking_statements, require_disposable_mysql
from stores.db import transaction

from . import test_business_certificates as certificate_fixture
from .business_certificates import CERTIFICATE_TIMEZONE
from .context import resolve_store, store_context
from .license_codes import _activate_after_verified_store_auth, issue
from .models import Store
from .tests_foundation import admin


class _RelayConnection(BaseRequestHandler):
    def handle(self):
        if self.server.disconnected.is_set():
            return
        try:
            with socket.create_connection(self.server.upstream, timeout=2) as upstream:
                sockets = (self.request, upstream)
                while not self.server.disconnected.is_set():
                    readable, _, _ = select(sockets, (), (), .02)
                    for current in readable:
                        data = current.recv(65536)
                        if not data or self.server.disconnected.is_set():
                            return
                        peer = upstream if current is self.request else self.request
                        peer.sendall(data)
        except OSError:
            return


@contextmanager
def _control_link():
    """Route only the test control alias through a dedicated TCP relay."""
    control = connections['default']
    require_disposable_mysql(control)
    original_port = control.settings_dict['PORT']
    with ThreadingTCPServer(('127.0.0.1', 0), _RelayConnection) as relay:
        relay.upstream = ('127.0.0.1', int(original_port))
        relay.disconnected = Event()
        thread = Thread(target=relay.serve_forever, kwargs={'poll_interval': .02}, daemon=True)
        thread.start()
        control.close()
        control.settings_dict['PORT'] = str(relay.server_address[1])
        try:
            yield relay.disconnected
        finally:
            try:
                control.close()
            finally:
                control.settings_dict['PORT'] = original_port
                relay.shutdown()
                thread.join(timeout=2)


@contextmanager
def _stop_registered_control():
    """Suspend only the independently registered, disposable control daemon."""
    from pathlib import Path
    import shutil
    import subprocess

    import pymysql

    control = connections['default']
    require_disposable_mysql(control)
    spec = settings.SA14_TEST_CONTROL_INSTANCE
    port = spec['port']
    datadir = spec['datadir'].resolve()
    if (str(port) != str(control.settings_dict['PORT'])
            or any(str(port) == str(connections[name].settings_dict['PORT']) for name in ('store_a', 'store_b'))):
        raise AssertionError('只允许停止独立登记的控制 MySQL')
    pidfile = datadir.parent / 'mysql-control.pid'
    executable = shutil.which('mysqld')
    if not executable:
        raise AssertionError('停机前须确认本机 mysqld 可用于恢复登记控制实例')
    mysqld = Path(executable).resolve()

    def connect():
        return pymysql.connect(unix_socket=spec['socket'], user='root', password=spec['root_password'],
                               connect_timeout=1, read_timeout=2, autocommit=True)

    def identity(cursor):
        cursor.execute('SELECT @@socket, @@datadir, @@port, @@pid_file, @@server_uuid')
        endpoint, directory, observed_port, observed_pidfile, server_id = cursor.fetchone()
        if (Path(endpoint).resolve() != Path(spec['socket']).resolve() or Path(directory).resolve() != datadir
                or observed_port != port or Path(observed_pidfile).resolve() != pidfile):
            raise AssertionError('控制实例的 socket、目录、端口或 PID 文件与登记不符')
        return server_id

    with connect() as db, db.cursor() as cursor:
        server_id = identity(cursor)
    recovery_needed = False
    process = None

    def tcp_refused():
        try:
            with socket.create_connection(('127.0.0.1', port), timeout=1):
                return False
        except ConnectionRefusedError:
            return True

    def stop():
        nonlocal recovery_needed
        # The test driver starts a new request when probing the two tenant
        # databases. Worker connections remain under Celery's own lifecycle.
        connections.close_all()
        with connect() as db, db.cursor() as cursor:
            if identity(cursor) != server_id:
                raise AssertionError('控制实例身份改变，拒绝停止')
            recovery_needed = True
            try:
                cursor.execute('SHUTDOWN')
            except pymysql.err.OperationalError as exc:
                # The daemon can close the connection before the acknowledgement.
                if exc.args[0] not in (2006, 2013):
                    raise
        deadline = monotonic() + 10
        while pidfile.exists() and monotonic() < deadline:
            sleep(.05)
        if pidfile.exists():
            raise AssertionError('登记控制进程尚未退出')
        if not tcp_refused():
            raise AssertionError('停机期间控制库仍可建立 TCP 连接')
        print(f'SA14 控制 MySQL 已实际退出 port={port}', flush=True)

    def restart():
        nonlocal recovery_needed, process
        if not recovery_needed:
            return
        deadline = monotonic() + 15
        started = False
        while monotonic() < deadline:
            if (not started and (process is None or process.poll() is not None)
                    and not pidfile.exists() and tcp_refused()):
                with (datadir.parent / 'mysql-control.log').open('a') as log:
                    process = subprocess.Popen([mysqld, '--no-defaults', f'--datadir={datadir}',
                        '--bind-address=127.0.0.1', f'--port={port}', f'--socket={spec["socket"]}',
                        f'--pid-file={pidfile}', '--mysqlx=0', '--innodb-buffer-pool-size=64M',
                        '--innodb-lock-wait-timeout=8', '--skip-log-bin'],
                        stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
                started = True
            try:
                with connect() as db, db.cursor() as cursor:
                    if identity(cursor) != server_id:
                        raise AssertionError('恢复后的控制库 UUID 与原登记不符')
            except pymysql.MySQLError:
                if started and process.poll() is not None:
                    break
                sleep(.1)
                continue
            recovery_needed = False
            control.close()
            print(f'SA14 控制 MySQL 已恢复 port={port} uuid={server_id}', flush=True)
            return
        raise AssertionError('登记控制 MySQL 未恢复，请查 mysql-control.log')

    try:
        yield SimpleNamespace(set=stop, clear=restart)
    finally:
        restart()


@contextmanager
def _celery_process(command, *, env, log):
    import subprocess
    import sys
    from pathlib import Path

    with log.open('wb') as output:
        process = subprocess.Popen([sys.executable, '-m', 'celery', '-A', 'config', *command],
            cwd=Path(__file__).resolve().parents[1], env=env, stdout=output, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL)
        try:
            yield process
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)


def _registered_redis_urls():
    from urllib.parse import quote

    import redis

    broker = settings.SA14_TEST_REDIS
    port = broker['port']
    with redis.Redis(host='127.0.0.1', port=port, password=broker['password'],
                     socket_connect_timeout=2, socket_timeout=2) as client:
        server = client.info('server')
    if (server['process_id'], server['tcp_port']) != (broker['pid'], port):
        raise AssertionError('Redis 实例与本次登记不符')
    base = f'redis://:{quote(broker["password"], safe="")}@127.0.0.1:{port}'
    return f'{base}/0', f'{base}/1'


@contextmanager
def _store_task_app(*, registered_redis):
    from celery import Celery, _state, current_app
    from kombu import Exchange, Queue

    if os.environ.get('TEST_BROKER'):
        raise AssertionError('测试 worker 只允许使用本次隔离的 broker')
    queue = f'pilot_sa14_worker_{uuid4().hex}'
    previous_app = current_app._get_current_object()
    previous_default = _state.default_app
    app = Celery(queue, task_cls='stores.tasks:StoreTask', set_as_current=False)
    try:
        broker_url, backend_url = (_registered_redis_urls() if registered_redis
                                   else ('memory://', 'cache+memory://'))
        app.conf.update(broker_url=broker_url, result_backend=backend_url, task_default_queue=queue,
            task_default_exchange=queue, task_default_routing_key=queue,
            task_queues=(Queue(queue, Exchange(queue), routing_key=queue),),
            task_always_eager=False, task_ignore_result=False,
            broker_transport_options={'global_keyprefix': queue + ':'},
            result_backend_transport_options={'global_keyprefix': queue + ':'},
            worker_enable_remote_control=False, worker_hijack_root_logger=False)
        if not (app.conf.broker_url == app.conf.broker_read_url == app.conf.broker_write_url == broker_url
                and app.conf.result_backend == backend_url):
            raise AssertionError('Celery 地址与隔离测试登记不符')
        app.set_current()
        yield app, queue
    finally:
        app.close()
        _state.set_default_app(previous_default)
        previous_app.set_current()


@skipUnless(settings.SETTINGS_MODULE == 'config.certificate_mysql_test_settings',
            'Requires registered SA14 control and tenant MySQL databases')
@override_settings(STORE_CERTIFICATE_ENFORCEMENT_ENABLED=True, LICENSE_ACCOUNT_ADMISSION_ENABLED=True,
    LICENSE_BENEFIT_ENFORCEMENT_ENABLED=True, LICENSE_SNAPSHOT_CACHE_ENABLED=True,
    LICENSE_NOTICE_DISPATCH_ENABLED=False, PLATFORM_IDENTITY_ENABLED=True, BOSS_FUNDING_SELECTION_ENABLED=True,
    ORDINARY_SERVICE_FUNDING_ENABLED=True, ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True,
    PLATFORM_PASS_REPAYMENT_ENABLED=True, DISCOUNT_OPTIONS_PREVIEW_ENABLED=True, KOOK_ENABLED=False,
    WECOM_DISPATCH_ENABLED=False)
class CertificateAdmissionMySQLTests(TransactionTestCase):
    databases = {'default', 'store_a', 'store_b'}
    reset_sequences = True
    platform = certificate_fixture.BusinessCertificateTests.platform
    image = certificate_fixture.BusinessCertificateTests.image
    upload = certificate_fixture.BusinessCertificateTests.upload

    def setUp(self):
        for alias in self.databases:
            connection = connections[alias]
            require_disposable_mysql(connection)
            with connection.cursor() as cursor:
                cursor.execute('SELECT DATABASE()')
                self.assertEqual(cursor.fetchone()[0], connection.settings_dict['NAME'])
        self.now = timezone.now()
        self.actor, self.owner = self.platform('sa14-platform-owner', 'SUPER_ADMIN')
        access = AccessToken(self.owner.defaults['HTTP_AUTHORIZATION'].split()[1])
        self.stores, self.certificate_ids = {}, {}
        for slug, prefix, alias, expiry in (
            ('shenglang', 'SL', 'store_a', timezone.localdate(self.now, CERTIFICATE_TIMEZONE)),
            ('xinan', 'XA', 'store_b', None),
        ):
            store, _ = Store.objects.update_or_create(slug=slug, defaults={'database_alias': alias,
                'name': slug, 'entity_prefix': prefix, 'status': Store.Status.ACTIVE, 'initialized_at': self.now})
            self.stores[slug] = store
            with store_context(store):
                operator = admin(f'{slug}-sa14-admin', super_admin=True)
            _, code = issue(access, store_slug=slug, tier='PRO', kind='INITIAL',
                starts_at=self.now - timedelta(days=1), ends_at=self.now + timedelta(days=30), backdate_reason='隔离验收')
            _activate_after_verified_store_auth(store=store, actor_id=operator.pk, code=code)
            self.certificates = f'/api/admin/platform/store-management/{store.pk}/business-certificates'
            registered = self.upload(expires=expiry.isoformat() if expiry else '')
            self.assertEqual(registered.status_code, 201, registered.data)
            self.certificate_ids[slug] = registered.data['data']['id']

    def test_blocked_account_creation_rechecks_midnight_without_locking_the_other_store(self):
        left, right = self.stores['shenglang'], self.stores['xinan']
        attempted = Event()
        current = self.now

        def register(store):
            close_old_connections()
            try:
                with store_context(store):
                    if store == left:
                        attempted.set()
                    return ClubAccount.objects.create_account(username='same-boss-name', account_type='BOSS')
            finally:
                connections.close_all()

        def await_lock():
            self.assertTrue(attempted.wait(5))
            table = LicenseQuotaLock._meta.db_table
            until = monotonic() + 5
            while not mysql_locking_statements(connections[left.database_alias], table):
                self.assertLess(monotonic(), until, 'registration never waited on the InnoDB row')
                sleep(.02)

        with patch('django.utils.timezone.now', side_effect=lambda: current), ThreadPoolExecutor(2) as pool:
            with store_context(left), transaction.atomic():
                before = lock_category('BOSS').active_count
                waiting = pool.submit(register, left)
                await_lock()
                tomorrow = timezone.localdate(self.now, CERTIFICATE_TIMEZONE) + timedelta(days=1)
                current = datetime.combine(tomorrow, time.min, CERTIFICATE_TIMEZONE)
                independent = pool.submit(register, right).result(timeout=5)
                self.assertEqual(independent._state.db, right.database_alias)
                self.assertFalse(waiting.done())
            with self.assertRaisesMessage(LicenseAdmissionError, '证照已过期'):
                waiting.result(timeout=5)
            with store_context(left):
                self.assertEqual(LicenseQuotaLock.objects.get(account_type='BOSS').active_count, before)
                self.assertFalse(ClubAccount.objects.filter(username='same-boss-name').exists())
                attempted.clear()
                with transaction.atomic():
                    lock_category('BOSS')
                    waiting = pool.submit(register, left)
                    await_lock()
                    self.certificates = f'/api/admin/platform/store-management/{left.pk}/business-certificates'
                    renewed = self.upload(expected=self.certificate_ids[left.slug])
                    self.assertEqual(renewed.status_code, 201, renewed.data)
                    self.assertFalse(waiting.done())
                admitted = waiting.result(timeout=5)
                self.assertEqual(admitted._state.db, left.database_alias)
                self.assertEqual(LicenseQuotaLock.objects.get(account_type='BOSS').active_count, before + 1)
        with store_context(right):
            self.assertEqual(ClubAccount.objects.get(username='same-boss-name').pk, independent.pk)
        print(f'SA14 InnoDB {left.slug} 拒绝过期后开户、换证后开户={admitted.pk}，'
              f'{right.slug} 持锁窗口内开户={independent.pk}', flush=True)

    def _prepare_business(self, store, host, amount):
        from coupons.models import Coupon
        from engagement.models import KookBinding, KookPointsConfig, KookOnlineRuleVersion
        from orders.tests.test_service_funding_api import ServiceFundingApiTest
        from .license_snapshot import business_status

        store = resolve_store(store.slug)
        with store_context(store):
            ServiceFundingApiTest.setUp(self)
            coupon = Coupon.objects.create(name='到期前已有券', discount_type='DIRECT', amount=amount)
            other_coupon = Coupon.objects.create(name='故障期间的新券', discount_type='DIRECT', amount=50)
            headers = {'HTTP_HOST': host, 'HTTP_AUTHORIZATION': 'Bearer ' + issue_account_tokens(self.account)[0]}
            boss = APIClient(**headers)
            player = APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.provider)[0])
            claim_url = f'/api/coupons/{coupon.pk}/claim/'
            claim = boss.post(claim_url, {}, format='json')
            self.assertEqual(claim.status_code, 200, claim.data)
            owned_id = claim.data['data']['id']
            payload = ServiceFundingApiTest.payload(self, user_coupon_id=owned_id)
            self.assertEqual(business_status(store)['license_source'], 'ONLINE')
            voice_start = timezone.now() + timedelta(seconds=1)
            KookPointsConfig.objects.create(enabled=True, guild_id='fixture-guild', checkin_channel_id='fixture-text',
                voice_channel_ids=['fixture-voice'], started_at=voice_start)
            KookOnlineRuleVersion.objects.get_or_create(pk=0, defaults={'window_ms': 7200000, 'points': 1})
            binding = KookBinding.objects.create(account=self.account, user_id='fixture-voice-user',
                channel_id='fixture-voice', accounted_at=voice_start, online_milliseconds=7190000,
                business_cycle=self.account.business_cycle)
        return SimpleNamespace(store=store, boss=boss, player=player, payload=payload,
            debit=1000 - amount, binding=binding, at=voice_start + timedelta(seconds=20), headers=headers,
            claim_url=claim_url, other_coupon_id=other_coupon.pk, owned_id=owned_id)

    def test_physical_control_disconnect_keeps_both_stores_operating_and_restores_certificate_review(self):
        from console.models import AdminAuditLog
        from coupons.models import UserCoupon
        from engagement.kook_points import checkpoint
        from engagement.models import KookOnlineInterval, PointLedger
        from orders.models import Order
        from wallet.models import Transaction
        from .license_benefits import check_new_benefits
        from .license_snapshot import business_status

        cases = [
            self._prepare_business(self.stores['shenglang'], 'sl.esports.club', 100),
            self._prepare_business(self.stores['xinan'], 'xa.esports.club', 200),
        ]
        for case in cases:
            created = case.boss.post('/api/orders/create/', case.payload, format='json')
            self.assertEqual(created.data['code'], 0, created.data)
            case.order_id = created.data['data']['id']
        with _control_link() as disconnected:
            control = connections['default']
            with control.cursor() as cursor:
                cursor.execute('SELECT DATABASE(), CONNECTION_ID()')
                schema, original_connection = cursor.fetchone()
                self.assertEqual(schema, control.settings_dict['NAME'])
                disconnected.set()
                with self.assertRaises(DatabaseError) as old:
                    cursor.execute('SELECT 1')
            self.assertIn(old.exception.args[0], (2006, 2013))
            # Reuse the stale connection first, to exercise the driver's
            # InterfaceError on the normal wallet request.
            self.assertEqual(cases[0].boss.get('/api/wallet/info/').status_code, 200)
            control.close()
            with self.assertRaises(DatabaseError) as new:
                with control.cursor() as cursor:
                    cursor.execute('SELECT 1')
            self.assertIn(new.exception.args[0], (2003, 2006, 2013))
            print(f'SA14 控制 TCP 会话断开={old.exception.args[0]}，新连接失败={new.exception.args[0]}', flush=True)
            for case in cases:
                self.assertEqual(case.boss.get('/api/wallet/info/').status_code, 200)
                repeat = case.boss.post(case.claim_url, {}, format='json')
                self.assertEqual((repeat.data['data']['id'], repeat.data['data']['replayed']), (case.owned_id, True))
                denied = case.boss.post(f'/api/coupons/{case.other_coupon_id}/claim/', {}, format='json')
                self.assertEqual(denied.status_code, 503, denied.data)
                denied_new = case.boss.post('/api/orders/create/', {
                    **case.payload, 'client_request_id': f'sa14-outage-new-{uuid4()}',
                }, format='json')
                self.assertEqual((denied_new.status_code, denied_new.data['errorCode']),
                                 (503, 'STORE_CLOSURE_STATUS_UNAVAILABLE'), denied_new.data)
                started = case.player.post(f'/api/orders/orders/{case.order_id}/start/', {}, format='json')
                self.assertEqual(started.data['code'], 0, started.data)
                with store_context(case.store):
                    self.assertEqual(business_status(case.store)['license_source'], 'CACHE')
                    outcome, evidence = check_new_benefits('PROMOTIONS')
                    self.assertEqual((outcome, evidence['business_certificate']['status']),
                                     ('UNKNOWN', 'CONTROL_UNAVAILABLE'))
                    before = LicenseQuotaLock.objects.get(account_type='BOSS').active_count
                    with self.assertRaises(LicenseAdmissionError) as admission:
                        ClubAccount.objects.create_account(username='during-control-break', account_type='BOSS')
                    self.assertEqual(admission.exception.status_code, 503)
                    self.assertEqual(LicenseQuotaLock.objects.get(account_type='BOSS').active_count, before)
                    self.assertFalse(ClubAccount.objects.filter(username='during-control-break').exists())
                    self.assertFalse(UserCoupon.objects.filter(coupon_id=case.other_coupon_id).exists())
                    order = Order.objects.get(pk=case.order_id)
                    self.assertEqual((order.amount, order.status), (case.debit, 'IN_SERVICE'))
                    tx = Transaction.objects.get(order=order, tx_type='PAY')
                    self.assertEqual((tx.balance_before, tx.amount, tx.balance_after),
                                     (1700, -case.debit, 1700 - case.debit))
                    self.assertTrue(checkpoint(case.at))
                    interval = KookOnlineInterval.objects.get(binding=case.binding)
                    self.assertEqual((interval.processing_status, interval.elapsed_ms), ('WAITING', 20000))
                    self.assertFalse(PointLedger.objects.exists())
                    case.source_id = AdminAuditLog.objects.get(pk=interval.decision_source_id).pk
            self.assertEqual(cases[0].order_id, cases[1].order_id)
            mismatched = APIClient(**{**cases[0].headers, 'HTTP_HOST': 'xa.esports.club'})
            self.assertIn(mismatched.get('/api/wallet/info/').status_code, (401, 403))
            disconnected.clear()
            close_old_connections()
            with control.cursor() as cursor:
                cursor.execute('SELECT DATABASE(), CONNECTION_ID()')
                schema, recovered_connection = cursor.fetchone()
                self.assertEqual(schema, control.settings_dict['NAME'])
                self.assertNotEqual(original_connection, recovered_connection)
            for case in cases:
                with store_context(case.store):
                    self.assertEqual(business_status(case.store)['license_source'], 'ONLINE')
                claim = case.boss.post(f'/api/coupons/{case.other_coupon_id}/claim/', {}, format='json')
                self.assertEqual((claim.status_code, claim.data['code']), (200, 0))
                replay = case.boss.post('/api/orders/create/', case.payload, format='json')
                self.assertEqual(replay.data['errorCode'], 'FUND_ALREADY_PROCESSED')
                self.assertEqual(replay.data['fundResult']['data']['id'], case.order_id)
                url = f'/api/admin/platform/store-management/{case.store.pk}/license-kook-review/{case.source_id}/resolve'
                body = {'request_id': str(uuid4()), 'outcome': 'ALLOW', 'reason': '隔离控制连接恢复后核对原证照'}
                reviewed = self.owner.post(url, body, format='json')
                self.assertEqual(reviewed.status_code, 200, reviewed.data)
                result = reviewed.data['data']
                self.assertEqual((result['credited_milliseconds'], result['awarded_points_hundredths']), (20000, 100))
                self.assertEqual(self.owner.post(url, body, format='json').data, reviewed.data)
                with store_context(case.store):
                    self.assertEqual(PointLedger.objects.get(kind='KOOK_LICENSE_REVIEW').amount, 100)
                    self.assertEqual(Transaction.objects.filter(order_id=case.order_id, tx_type='PAY').count(), 1)
                print(f'SA14 {case.store.slug} 订单={case.order_id} 实扣={case.debit} '
                      f'在线原事件={case.source_id} 核对请求={body["request_id"]} 补记毫秒=20000 补发=100',
                      flush=True)

    @override_settings(ORDER_SETTLEMENT_MODE='REPORT_APPROVAL')
    def test_periodic_worker_settles_both_stores_during_control_disconnect(self):
        self._verify_periodic_settlement()

    @skipUnless(getattr(settings, 'SA14_TEST_CONTROL_INSTANCE', None) and getattr(settings, 'SA14_TEST_REDIS', None),
                'Requires a separate registered control daemon and Redis broker')
    @override_settings(ORDER_SETTLEMENT_MODE='REPORT_APPROVAL')
    def test_beat_and_redis_settle_both_stores_when_control_instance_stops(self):
        self._verify_periodic_settlement(standalone=True)

    @skipUnless(getattr(settings, 'SA14_TEST_REDIS', None), 'Requires a registered disposable Redis broker')
    def test_redis_worker_requires_task_store_and_preserves_it_on_retry(self):
        from celery.contrib.testing.worker import start_worker

        from .context import current_store
        from .tasks import StoreTask

        outside = self.stores['shenglang']
        identity = 6600001
        for store in self.stores.values():
            with store_context(store):
                ClubAccount.objects.create_account(pk=identity, username='same-worker-account',
                    account_type='BOSS', nickname=store.slug)

        received = {}

        class NestedStoreTask(StoreTask):
            def __call__(self, *args, **kwargs):
                with store_context(outside):
                    received[self.request.id] = (current_store().slug, self.request.called_directly)
                    return super().__call__(*args, **kwargs)

        with _store_task_app(registered_redis=True) as (app, queue):
            attempts = []

            @app.task(base=NestedStoreTask, bind=True, name=f'{queue}.read_store_account',
                      shared=False, lazy=False, max_retries=1)
            def read_store_account(task, account_id, retry_once=False):
                store = current_store().slug
                attempts.append((task.request.id, store, (task.request.headers or {}).get('store_slug'),
                                 task.request.retries))
                nickname = ClubAccount.objects.get(pk=account_id).nickname
                if retry_once and task.request.retries == 0:
                    raise task.retry(countdown=0, exc=RuntimeError('temporary test read failure'))
                return {'store': store, 'nickname': nickname}

            with start_worker(app, pool='solo', queues=[queue], perform_ping_check=False,
                              without_heartbeat=True, loglevel='WARNING'):
                for headers, reason in (
                    ({}, '门店业务任务必须指定所属门店'),
                    ({'store_slug': ''}, '门店业务任务的门店标识无效'),
                ):
                    with self.subTest(headers=headers):
                        rejected = app.send_task(read_store_account.name, args=[identity], headers=headers)
                        error = rejected.get(timeout=15, propagate=False, disable_sync_subtasks=False)
                        self.assertIsInstance(error, ValueError)
                        self.assertEqual(str(error), reason)
                        self.assertTrue(rejected.failed())
                        self.assertEqual(received[rejected.id], (outside.slug, False))
                        self.assertEqual(attempts, [])
                        print(f'SA14 Redis worker rejected unrouted task={rejected.id}', flush=True)

                for store in self.stores.values():
                    retry_once = store.slug == 'xinan'
                    with store_context(store):
                        reply = read_store_account.delay(identity, retry_once=retry_once)
                    self.assertEqual(reply.get(timeout=15, disable_sync_subtasks=False),
                                     {'store': store.slug, 'nickname': store.slug})
                    retries = [0, 1] if retry_once else [0]
                    self.assertEqual([attempt[1:] for attempt in attempts if attempt[0] == reply.id],
                        [(store.slug, store.slug, retry) for retry in retries])
                    print(f'SA14 Redis worker task={reply.id} store={store.slug} '
                          f'account={identity} retries={retries}', flush=True)

    @skipUnless(os.environ.get('PILOT_SA14_BEAT_DAEMON') == '1'
                and getattr(settings, 'SA14_TEST_CONTROL_INSTANCE', None) and getattr(settings, 'SA14_TEST_REDIS', None),
                'Requires opt-in, independently registered control MySQL and Redis')
    @override_settings(ORDER_SETTLEMENT_MODE='REPORT_APPROVAL')
    def test_cli_beat_resumes_persisted_schedule_during_control_instance_stop(self):
        import json
        from pathlib import Path
        import re
        import shelve
        from tempfile import mkdtemp

        import redis

        from orders.models import Order
        from wallet.models import ProviderReport

        directory = Path(os.environ['PILOT_SA14_MYSQL_REGISTRATION']).resolve().parent
        work = Path(mkdtemp(prefix='beat-daemon-', dir=directory))
        schedule = work / 'celerybeat-schedule'
        worker_log = work / 'worker.log'
        queue = f'pilot_sa14_cli_{uuid4().hex}'
        env = {**os.environ, 'DJANGO_SETTINGS_MODULE': 'config.certificate_celery_test_settings',
               'PILOT_SA14_CELERY_QUEUE': queue, 'PILOT_SA14_CELERY_MEDIA': str(work / 'media'),
               'PILOT_SA14_CELERY_BEAT_ENTRY': 'confirm-member-consumption'}
        key = 'confirm-member-consumption'
        entry = settings.CELERY_BEAT_SCHEDULE[key]
        interval = entry['schedule']
        self.assertEqual(interval, 60.0)
        sent = re.compile(re.escape(entry['task']) + r' sent\. id->([0-9a-f-]{36})')
        print(f'SA14 Celery CLI evidence={work.name}', flush=True)
        self.enterContext(override_settings(MEDIA_ROOT=str(work / 'media')))
        cases = self._prepare_periodic_orders()
        # Keep the actual payment and approved report. Only age the fixture
        # timestamps used to determine settlement eligibility.
        completed = timezone.now() - timedelta(hours=80)
        submitted = completed + timedelta(minutes=10)
        for case in cases:
            with store_context(case.store):
                order = Order.objects.get(pk=case.order_id)
                order.completed_at, order.report_ready_at = completed, submitted
                order.consumption_ready_at = submitted + timedelta(hours=order.service_freeze_hours)
                order.save(update_fields=['completed_at', 'report_ready_at', 'consumption_ready_at'])
                ProviderReport.objects.filter(order=order, status='APPROVED').update(submitted_at=submitted)

        def wait_for(read, timeout, watching, reason):
            deadline = monotonic() + timeout
            while monotonic() < deadline:
                for process in watching:
                    self.assertIsNone(process.poll(), f'Celery PID {process.pid} 提前退出，查看 {work}')
                value = read()
                if value:
                    return value
                sleep(.15)
            self.fail(f'{reason}，查看 {work}')

        def receive(log, seen, watching, fallback):
            task_id = wait_for(lambda: next((value for value in sent.findall(log.read_text()) if value not in seen),
                                           None), interval + 20, watching, 'Beat 未按时发布结算任务')
            observed = monotonic()
            seen.add(task_id)

            def result(identifier):
                redis_key = f'{queue}:celery-task-meta-{identifier}'
                value = wait_for(lambda: backend.get(redis_key), 15, watching, f'缺少任务 {identifier} 的 Redis 结果')
                receipt = json.loads(value)
                self.assertEqual(receipt['status'], 'SUCCESS')
                return receipt['result']

            fanout = result(task_id)
            self.assertEqual(fanout['directory_fallback'], fallback)
            self.assertEqual(fanout['enqueue_unknown'], [])
            self.assertCountEqual([job['store'] for job in fanout['stores']], ['shenglang', 'xinan'])
            for job in fanout['stores']:
                result(job['task_id'])
            print(f'SA14 Beat scan={task_id} fallback={fallback} stores={fanout["stores"]}', flush=True)
            return observed

        broker = settings.SA14_TEST_REDIS
        backend = self.enterContext(redis.Redis(host='127.0.0.1', port=broker['port'], db=1,
            password=broker['password'], socket_connect_timeout=2, socket_timeout=2))
        beat_command = ['beat', '-l', 'DEBUG', '--schedule', str(schedule)]
        worker_command = ['worker', '-P', 'solo', '-l', 'INFO', '--without-mingle', '--without-gossip']
        first_log, resumed_log = work / 'beat-first.log', work / 'beat-resumed.log'
        seen = set()

        with _stop_registered_control() as control, _celery_process(worker_command, env=env, log=worker_log) as worker:
            wait_for(lambda: ' ready.' in worker_log.read_text(), 20, (worker,), 'Worker 未就绪')
            control.set()
            with _celery_process(beat_command, env=env, log=first_log) as beat:
                print(f'SA14 Celery worker PID={worker.pid} Beat PID={beat.pid}', flush=True)
                started = monotonic()
                first_send = receive(first_log, seen, (worker, beat), fallback=True)
                self.assertGreaterEqual(first_send - started, interval - 2)
                ledger = [self._periodic_ledger(case) for case in cases]
            self.assertEqual(beat.returncode, 0, f'Beat 未正常退出，查看 {first_log}')
            with shelve.open(str(schedule), flag='r') as saved:
                first_entry = saved['entries'][key]
                self.assertEqual(first_entry.total_run_count, 1)
            wait_for(lambda: monotonic() - first_send >= 24, 30, (worker,), '未到计划重启时点')
            with _celery_process(beat_command, env=env, log=resumed_log) as beat:
                print(f'SA14 Celery Beat restarted PID={beat.pid}', flush=True)
                restarted = monotonic()
                second_send = receive(resumed_log, seen, (worker, beat), fallback=True)
                self.assertAlmostEqual(second_send - first_send, interval, delta=8)
                self.assertLess(second_send - restarted, interval - 10)
                self.assertEqual([self._periodic_ledger(case) for case in cases], ledger)
                control.clear()
                third_send = receive(resumed_log, seen, (worker, beat), fallback=False)
                self.assertAlmostEqual(third_send - second_send, interval, delta=8)
                self.assertEqual([self._periodic_ledger(case) for case in cases], ledger)
            self.assertEqual(beat.returncode, 0, f'Beat 未正常退出，查看 {resumed_log}')
            with shelve.open(str(schedule), flag='r') as saved:
                last_entry = saved['entries'][key]
                self.assertEqual(last_entry.total_run_count, 3)
                self.assertAlmostEqual((last_entry.last_run_at - first_entry.last_run_at).total_seconds(),
                                       2 * interval, delta=8)

        print(f'SA14 Beat intervals={second_send-first_send:.2f},{third_send-second_send:.2f}s '
              f'restart-to-dispatch={second_send-restarted:.2f}s', flush=True)
        for case, (_, vip_id, points_id, entries) in zip(cases, ledger):
            print(f'SA14 Beat store={case.store.slug} order={case.order_id} ledger={entries} '
                  f'vip={vip_id} points={points_id}', flush=True)

    def _prepare_periodic_orders(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        from club_accounts.services import get_or_create_account_for_legacy_user
        from orders.models import Order
        from orders.tests.factories import make_console_user
        from wallet.models import ProviderReport

        def report_image():
            return SimpleUploadedFile('evidence.png', self.image(), content_type='image/png')

        def accepted(response):
            self.assertEqual(response.data['code'], 0, response.data)
            return response.data.get('data')

        left = self.stores['shenglang']
        self.certificates = f'/api/admin/platform/store-management/{left.pk}/business-certificates'
        renewed = self.upload(expected=self.certificate_ids[left.slug])
        self.assertEqual(renewed.status_code, 201, renewed.data)
        cases = [
            self._prepare_business(left, 'sl.esports.club', 100),
            self._prepare_business(self.stores['xinan'], 'xa.esports.club', 200),
        ]
        for case in cases:
            paid = accepted(case.boss.post('/api/orders/create/', case.payload, format='json'))
            case.order_id = paid['id']
            path = f'/api/orders/orders/{case.order_id}/'
            accepted(case.player.post(path + 'start/', {'entry_image': report_image()}, format='multipart'))
            accepted(case.player.post(path + 'complete/', {'completion_image': report_image()}, format='multipart'))
            with store_context(case.store):
                report = ProviderReport.objects.get(order_id=case.order_id)
                staff = make_console_user(['report:view', 'report:audit'])
                reviewer = get_or_create_account_for_legacy_user(staff)
                staff.admin_membership.account = reviewer
                staff.admin_membership.save(update_fields=['account'])
                admin_client = APIClient(HTTP_HOST='admin.esports.club',
                    HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(reviewer)[0])
            path = f'/api/wallet/reports/{report.pk}/'
            accepted(case.player.post(path + 'images/', {'kind': 'RESULT', 'image': report_image()}, format='multipart'))
            accepted(case.player.post(path + 'submit/', {}, format='json'))
            accepted(admin_client.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json'))
            with store_context(case.store):
                order = Order.objects.get(pk=case.order_id)
                self.assertEqual(order.status, 'COMPLETED')
                self.assertIsNone(order.settled_at)
                self.assertFalse(order.transactions.filter(amount__gt=0).exists())
        self.assertEqual(cases[0].order_id, cases[1].order_id)
        return cases

    def _periodic_ledger(self, case):
        from engagement.models import LicenseConsumptionPointsDecision, LicenseRefundVipDecision, PointLedger
        from orders.models import Order
        from wallet.models import Transaction

        with store_context(case.store):
            order = Order.objects.get(pk=case.order_id)
            self.assertIsNotNone(order.settled_at)
            self.assertIsNotNone(order.funding_benefits_resolved_at)
            vip = LicenseRefundVipDecision.objects.get(order=order)
            points = LicenseConsumptionPointsDecision.objects.get(order=order)
            self.assertEqual((vip.outcome, points.outcome), ('UNKNOWN', 'UNKNOWN'))
            self.assertEqual(points.license_evidence['vip_decision_id'], vip.pk)
            self.assertEqual(points.license_evidence['points_outcome'], 'UNKNOWN')
            for evidence in (vip.license_evidence, points.license_evidence['points_evidence']):
                self.assertEqual(evidence['license_source'], 'CACHE')
                self.assertEqual(evidence['business_certificate']['status'], 'CONTROL_UNAVAILABLE')
            self.assertFalse(PointLedger.objects.filter(order=order).exists())
            entries = list(order.transactions.order_by('pk').values_list('tx_type', 'amount'))
            expected = [(Transaction.TxType.PAY, -case.debit), (Transaction.TxType.INCOME, order.provider_income)]
            if order.shop_income:
                expected.append((Transaction.TxType.SHOP_INCOME, order.shop_income))
            self.assertCountEqual(entries, expected)
            self.assertEqual(sum(amount for _, amount in entries), 0)
            return order.settled_at, vip.pk, points.pk, entries

    def _verify_periodic_settlement(self, *, standalone=False):
        from tempfile import TemporaryDirectory

        from celery.contrib.testing.worker import start_worker

        from engagement import tasks as consumption_tasks
        from .context import current_store

        media = self.enterContext(TemporaryDirectory(prefix='pilot-sa14-worker-'))
        self.enterContext(override_settings(MEDIA_ROOT=media))
        left = self.stores['shenglang']
        cases = self._prepare_periodic_orders()
        # Settlement maturity is judged by the trusted database clock, not patched Python now.
        from orders.models import Order
        from wallet.models import ProviderReport
        completed = timezone.now() - timedelta(hours=80)
        submitted = completed + timedelta(minutes=10)
        for case in cases:
            with store_context(case.store):
                order = Order.objects.get(pk=case.order_id)
                order.completed_at, order.report_ready_at = completed, submitted
                order.consumption_ready_at = submitted + timedelta(hours=order.service_freeze_hours)
                order.save(update_fields=['completed_at', 'report_ready_at', 'consumption_ready_at'])
                ProviderReport.objects.filter(order=order, status='APPROVED').update(submitted_at=submitted)

        with _store_task_app(registered_redis=standalone) as (app, queue):
            app.finalize()
            scan = app.tasks[consumption_tasks.confirm_due_consumption.name]
            recovered = timezone.now() + timedelta(hours=80)

            def run_scan(*, fallback, slugs=('shenglang', 'xinan')):
                self.assertIsNone(current_store())
                if standalone:
                    from celery.beat import ScheduleEntry, Scheduler

                    spec = settings.CELERY_BEAT_SCHEDULE['confirm-member-consumption']
                    self.assertEqual(spec['task'], scan.name)
                    identifier = str(uuid4())
                    entry = ScheduleEntry(name='confirm-member-consumption', **{**spec,
                        'options': {**spec.get('options', {}), 'task_id': identifier}},
                        last_run_at=app.now() - timedelta(seconds=spec['schedule'] + 1), app=app)
                    Scheduler(app=app, schedule={entry.name: entry}, lazy=True).tick()
                    result = app.AsyncResult(identifier)
                else:
                    result = scan.delay()
                fanout = result.get(timeout=15, disable_sync_subtasks=False)
                self.assertEqual(fanout['directory_fallback'], fallback)
                self.assertEqual(fanout['enqueue_unknown'], [])
                self.assertCountEqual([job['store'] for job in fanout['stores']], slugs)
                for job in fanout['stores']:
                    app.AsyncResult(job['task_id']).get(timeout=15, disable_sync_subtasks=False)
                return result.id

            control_outage = _stop_registered_control if standalone else _control_link
            with control_outage() as disconnected, patch('django.utils.timezone.now', return_value=recovered):
                disconnected.set()
                if standalone:
                    for case in cases:
                        tenant = connections[case.store.database_alias]
                        with tenant.cursor() as cursor:
                            cursor.execute('SELECT DATABASE(), @@port')
                            self.assertEqual(cursor.fetchone(), (tenant.settings_dict['NAME'],
                                                                 int(tenant.settings_dict['PORT'])))
                with start_worker(app, pool='solo', queues=[queue], perform_ping_check=False, without_heartbeat=True):
                    original = run_scan(fallback=True)
                    first = [self._periodic_ledger(case) for case in cases]
                    run_scan(fallback=True)
                    self.assertEqual([self._periodic_ledger(case) for case in cases], first)
                    disconnected.clear()
                    run_scan(fallback=False)
                    self.assertEqual([self._periodic_ledger(case) for case in cases], first)
                    left.refresh_from_db()
                    disabled = self.owner.patch(f'/api/admin/platform/store-management/{left.pk}', {
                        'status': 'DISABLED', 'expected_updated_at': left.updated_at.isoformat(),
                    }, format='json')
                    self.assertEqual(disabled.status_code, 200, disabled.data)
                    disconnected.set()
                    run_scan(fallback=True, slugs=('xinan',))
                    self.assertEqual([self._periodic_ledger(case) for case in cases], first)
            for case, (_, vip_id, points_id, entries) in zip(cases, first):
                print(f'SA14 Celery 扫描={original} 门店={case.store.slug} 订单={case.order_id} '
                      f'流水={entries} VIP待核={vip_id} 积分待核={points_id}', flush=True)
