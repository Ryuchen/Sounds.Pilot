"""SA05 through the real store APIs, MySQL locks and the wallet ledger."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import timedelta
from threading import Barrier
from time import monotonic, sleep
from unittest import skipUnless
from unittest.mock import patch
from urllib.parse import urlsplit

from django.conf import settings
from django.db import DatabaseError, InterfaceError, connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from chat.models import ChatSession
from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from common.mysql_test_support import (mysql_locking_sessions, mysql_session_time,
                                       mysql_settlement_time, require_disposable_mysql)
from engagement.models import ClubOperationConfig, DefaultPaymentSource
from orders.models import Order, StaffAudition, StaffAuditionCandidate, StaffAuditionGroup
from orders.reservation_clock import sample
from orders.tasks import expire_staff_auditions
from orders.tests import test_audition_recording, test_release_flow as release_flow
from orders.tests.factories import make_console_user, make_provider, make_user
from site_messages.models import Message
from site_messages.notifier import notify_messages_after_commit
from stores.context import current_store, resolve_store, store_context
from stores.db import transaction
from stores.models import Store
from users.models import PasswordLoginChallenge
from wallet.models import Transaction, Wallet


USER = '/api/orders/staff-auditions/'
STAFF = '/api/admin/staff-auditions/'


@skipUnless(settings.ISOLATED_CONTROL_PLANE and 'store_a' in connections and 'store_b' in connections
            and connections['default'].vendor == 'mysql', 'Requires isolated two-store MySQL')
@override_settings(PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=True, PROVIDER_WECHAT_GATE_ENABLED=True)
class StaffAuditionMySQLTest(TransactionTestCase):
    databases = {'default', *settings.STORE_DATABASE_ALIASES}
    login = release_flow.ReleaseFlowTest.login
    ok = release_flow.ReleaseFlowTest.ok
    recharge = release_flow.ReleaseFlowTest.recharge
    prepare = test_audition_recording.AuditionRecordingTests.prepare
    upload = test_audition_recording.AuditionRecordingTests.upload

    def test_single_paid_once(self):
        self.exercise(1)

    def test_double_paid_once(self):
        self.exercise(2)

    def test_single_authorization_and_payment_across_wallet_cutover(self):
        # 让媒体目录先恢复，再还原本次测试的钱包开关。
        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, WALLET_HUNDREDTHS_API_ENABLED=True,
                                            PRESTART_SCOPE_SNAPSHOT_ENABLED=True))
        self.exercise(1, cutover=True)

    def test_double_authorization_and_payment_across_wallet_cutover(self):
        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, WALLET_HUNDREDTHS_API_ENABLED=True,
                                            PRESTART_SCOPE_SNAPSHOT_ENABLED=True))
        self.exercise(2, cutover=True)

    def test_paused_book_defers_confirmed_payment_but_keeps_original_result(self):
        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, WALLET_HUNDREDTHS_API_ENABLED=True))
        self.exercise(1, pause_book=True)

    def test_timeout_releases_group_without_charging(self):
        self.exercise(1, expired=True)

    def test_double_timeout_releases_group_without_charging(self):
        self.exercise(2, expired=True)

    def test_quote_and_confirmation_recheck_store_clock_before_success(self):
        self.exercise(1, expired=True, delayed_quote=True)

    def test_first_open_rejects_store_clock_behind_created_at(self):
        self.run_in_stores(self.clock_behind_created_at)

    def test_two_receivers_compete_for_one_group_slot(self):
        self.run_in_stores(self.competing_receivers)

    def test_execute_rechecks_receiver_revoke_after_group_lock_wait(self):
        self.run_in_stores(self.revoked_receiver)

    def test_handoff_preserves_confirmation_and_execution_receipt(self):
        self.run_in_stores(self.handoff_receipt)

    def exercise(self, count, *, expired=False, pause_book=False, cutover=False, delayed_quote=False):
        def run(slug):
            with mysql_session_time(sample().instant) if expired else nullcontext():
                self.scenario(
                    slug, count, expired=expired, pause_book=pause_book,
                    cutover=cutover, delayed_quote=delayed_quote)

        self.run_in_stores(run)

    def run_in_stores(self, exercise):
        for alias in self.databases:
            require_disposable_mysql(connections[alias])
        routes = (('shenglang', 'sl.esports.club', 'store_a'), ('xinan', 'xa.esports.club', 'store_b'))
        stores = {slug: self.store(slug, alias) for slug, _, alias in routes}
        for slug, host, _ in routes:
            with self.subTest(store=slug), store_context(stores[slug]):
                self.client = APIClient(HTTP_HOST=host)
                release_flow.ReleaseFlowTest.setUp(self)
                exercise(slug)

    @staticmethod
    def store(slug, alias):
        Store.objects.update_or_create(slug=slug, defaults={
            'name': slug, 'database_alias': alias, 'status': Store.Status.ACTIVE, 'initialized_at': timezone.now(),
        })
        return resolve_store(slug)

    def post(self, path, data):
        return self.client.post(path, data, format='json')

    def api(self, account):
        return APIClient(HTTP_HOST=self.client.defaults['HTTP_HOST'],
                         HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(account)[0])

    def sms_console(self, slug, account, phone):
        login = APIClient(HTTP_HOST='admin.esports.club')
        path = '/api/admin/auth/password-login'
        credentials = {'username': f'{slug}/{account.username}', 'password': 'pass1234'}
        with patch('users.password_login.send_verification_code') as send:
            challenge = self.ok(login.post(path, credentials, format='json'))['smsChallenge']
        send.assert_called_once()
        sent_phone, code = send.call_args.args
        self.assertEqual(sent_phone, phone)
        token = self.ok(login.post(path, {**credentials, 'smsChallenge': challenge, 'smsCode': code},
                                   format='json'))['token']
        return APIClient(HTTP_HOST=self.client.defaults['HTTP_HOST'], HTTP_AUTHORIZATION='Bearer ' + token)

    def group_for_receivers(self, count):
        role = self.admin.admin_membership.roles.get()
        role.permissions = [*role.permissions, 'chat:view', 'chat:supervise', 'role:edit']
        role.save(update_fields=['permissions'])
        manager = self.api(self.accounts[self.admin.pk])
        ClubOperationConfig.objects.get_or_create(pk=1)
        receivers = []
        for _ in range(count):
            user = make_console_user(['order:dispatch', 'chat:view', 'chat:reply'])
            account = get_or_create_account_for_legacy_user(user)
            membership = user.admin_membership
            membership.account = account
            membership.save(update_fields=['account'])
            receivers.append((account, membership.roles.get()))
        group = self.ok(manager.post(f'{STAFF}groups/', {
            'name': '接待客服争组', 'member_ids': [account.pk for account, _ in receivers],
        }, format='json'))
        return manager, group['id'], receivers

    def request_for_receiver(self, boss, receiver, marker):
        session = ChatSession.objects.create(account=boss)
        self.ok(receiver.post(f'/api/admin/chat-sessions/{session.pk}/claim/',
                              {'expected_version': 0}, format='json'))
        return self.ok(self.api(boss).post(USER, {
            'session_id': session.pk, 'service_id': self.service.pk, 'client_request_id': marker,
        }, format='json'))

    def clock_behind_created_at(self, slug):
        manager, group_id, receivers = self.group_for_receivers(1)
        receiver = self.api(receivers[0][0])
        boss = get_or_create_account_for_legacy_user(make_user())
        entry = self.request_for_receiver(boss, receiver, 'clock-behind-open')
        created_at = StaffAudition.objects.get(pk=entry['id']).created_at
        ledger = list(Transaction.objects.order_by('pk').values_list('pk', 'tx_type', 'amount'))
        with mysql_session_time(created_at - timedelta(milliseconds=1)):
            refused = receiver.post(f"{STAFF}{entry['id']}/open/", {'group_id': group_id}, format='json')
        self.assertEqual(refused.status_code, 503, refused.data)
        untouched = StaffAudition.objects.get(pk=entry['id'])
        self.assertEqual(untouched.status, StaffAudition.Status.REQUESTED)
        self.assertIsNone(untouched.opened_at)
        self.assertIsNone(untouched.opened_by_id)
        self.assertIsNone(untouched.active_group_id)
        self.assertEqual([row['id'] for row in self.ok(manager.get(STAFF))
                          if row['group_id'] == group_id], [])
        self.assertFalse(Order.objects.exists())
        self.assertEqual(list(Transaction.objects.order_by('pk').values_list('pk', 'tx_type', 'amount')), ledger)

    def while_group_locked(self, group_id, calls, *, while_waiting=None):
        store = current_store()
        table = StaffAuditionGroup._meta.db_table

        def independently(call):
            try:
                with store_context(store):
                    return call()
            finally:
                connections.close_all()

        observer = connections[store.database_alias].copy()
        try:
            with ThreadPoolExecutor(max_workers=len(calls) + (while_waiting is not None)) as pool:
                with transaction.atomic():
                    StaffAuditionGroup.objects.select_for_update().get(pk=group_id)
                    futures = [pool.submit(independently, call) for call in calls]
                    deadline = monotonic() + 6
                    while monotonic() < deadline and not any(future.done() for future in futures):
                        sessions = mysql_locking_sessions(observer, table, row_id=group_id)
                        if len(set(sessions)) == len(futures):
                            break
                        sleep(.025)
                    else:
                        self.fail(f'未观察到 {len(calls)} 个真实请求等待派单组行锁 #{group_id}')
                    if while_waiting is not None:
                        self.ok(pool.submit(independently, while_waiting).result(timeout=6))
                        self.assertFalse(any(future.done() for future in futures))
                return [future.result(timeout=15) for future in futures], sessions
        finally:
            observer.close()

    def competing_receivers(self, slug):
        manager, group_id, receivers = self.group_for_receivers(2)
        clients = [self.api(account) for account, _ in receivers]
        bosses = (self.accounts[self.boss.pk], get_or_create_account_for_legacy_user(make_user()))
        entries = [self.request_for_receiver(boss, client, f'group-race-{index}')
                   for index, (boss, client) in enumerate(zip(bosses, clients))]
        paths = [f"{STAFF}{entry['id']}/" for entry in entries]
        launch = {'group_id': group_id}

        def open_entry(client, path):
            return lambda: client.post(f'{path}open/', launch, format='json')

        results, sessions = self.while_group_locked(
            group_id, [open_entry(client, path) for client, path in zip(clients, paths)])
        self.assertEqual(sorted(result.status_code for result in results), [200, 409])
        winner = next(index for index, result in enumerate(results) if result.status_code == 200)
        loser = 1 - winner
        self.assertIn('本组已有待处理的试音委托', str(results[loser].data))
        occupied = self.ok(manager.get(STAFF))
        self.assertEqual([row['id'] for row in occupied if row['group_id'] == group_id
                          and row['status'] in ('OPEN', 'CONFIRMED')], [entries[winner]['id']])
        for index, (client, path) in enumerate(zip(clients, paths)):
            self.assertEqual([row['id'] for row in self.ok(client.get(STAFF))], [entries[index]['id']])
            self.assertEqual(client.get(paths[1 - index]).status_code, 404)
            original = self.ok(client.get(path))
            self.assertEqual(original['expires_at'], entries[index]['expires_at'])
            self.assertEqual((original['status'], original['opened_by_id'], original['group_id']),
                             ('OPEN', receivers[index][0].pk, group_id) if index == winner
                             else ('REQUESTED', None, None))

        original = StaffAudition.objects.get(active_group_id=group_id)
        self.assertEqual(original.pk, entries[winner]['id'])
        with mysql_settlement_time(original.expires_at):
            expired = clients[winner].post(f'{paths[winner]}open/', launch, format='json')
        self.assertEqual((expired.status_code, expired.data.get('errorCode')), (409, 'STAFF_AUDITION_EXPIRED'))
        after = self.ok(manager.get(paths[winner]))
        self.assertEqual((after['status'], after['expires_at'], after['order_id']),
                         ('EXPIRED', entries[winner]['expires_at'], None))
        self.assertFalse(StaffAudition.objects.filter(active_group_id=group_id).exists())
        self.assertFalse(Order.objects.exists())
        self.assertFalse(Transaction.objects.filter(tx_type='PAY').exists())
        print(f'SA05 {slug} group={group_id} waiting={sessions} winner={original.pk} loser={entries[loser]["id"]} '
              f'original_expiry={after["expires_at"]} lock_conflict=409 expired=409 pay=0', flush=True)

    def revoked_receiver(self, slug):
        manager, group_id, [(staff, role)] = self.group_for_receivers(1)
        receiver = self.api(staff)
        boss = self.accounts[self.boss.pk]
        self.ok(self.recharge())
        entry = self.request_for_receiver(boss, receiver, 'execute-wait-revoke')
        work, detail = f"{STAFF}{entry['id']}/", f"{USER}{entry['id']}/"
        self.ok(receiver.post(f'{work}open/', {'group_id': group_id}, format='json'))
        self.prepare(self.provider)
        recording = self.upload(self.provider, '等锁回归试音')
        candidate = self.ok(self.post(f'{detail}candidates/', {'recording_id': recording['id']}))
        self.login(self.boss)
        quote = self.ok(self.post(f'{detail}quote/', {'candidate_id': candidate['id'], 'payment_method': 'WALLET'}))
        authorized = {'quote_token': quote['quote_token'], 'client_request_id': 'execute-wait-confirm'}
        confirmation = self.ok(self.post(f'{detail}confirm/', authorized))['confirmation']
        before = self.ok(receiver.get(work))
        wallet = Wallet.objects.get(account=boss)
        before_balance = wallet.balance
        execute = {'confirmation_id': confirmation['id'], 'client_request_id': 'execute-wait-original'}
        role_url = f'/api/admin/roles/{role.pk}/'
        reduced = [permission for permission in role.permissions if permission != 'order:dispatch']
        (blocked,), sessions = self.while_group_locked(
            group_id, [lambda: receiver.post(f'{work}execute/', execute, format='json')],
            while_waiting=lambda: manager.patch(role_url, {'permissions': reduced}, format='json'))
        self.assertEqual(blocked.status_code, 403, blocked.data)
        self.assertEqual(receiver.get(work).status_code, 403)
        self.assertIsNone(before['execution_request_id'])
        supervisor_detail = {key: value for key, value in before.items() if key != 'execution_request_id'}
        self.assertEqual(self.ok(manager.get(work)), supervisor_detail)
        self.assertEqual(self.ok(self.client.get(detail))['confirmation'], confirmation)
        self.assertEqual(self.ok(self.post(f'{detail}confirm/', authorized))['confirmation'], confirmation)
        self.assertFalse(Order.objects.exists())
        self.assertFalse(Transaction.objects.filter(tx_type='PAY').exists())
        wallet.refresh_from_db()
        self.assertEqual(wallet.balance, before_balance)

        self.ok(manager.patch(role_url, {'permissions': role.permissions}, format='json'))
        self.assertEqual(self.ok(receiver.get(work)), before)
        paid = self.ok(receiver.post(f'{work}execute/', execute, format='json'))
        self.assertEqual(self.ok(receiver.post(f'{work}execute/', execute, format='json')), paid)
        self.assertEqual((paid['status'], paid['expires_at']), ('EXECUTED', entry['expires_at']))
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(list(Transaction.objects.filter(tx_type='PAY').values_list(
            'order_id', 'amount', 'operator_account_id')), [(paid['order_id'], -quote['amount'], staff.pk)])
        wallet.refresh_from_db()
        self.assertEqual(wallet.balance, before_balance - quote['amount'])
        print(f'SA05 {slug} group={group_id} waiting={sessions} audition={entry["id"]} '
              f'original_expiry={entry["expires_at"]} confirmation={confirmation["id"]} '
              f'revoked=403 pay_after_revoke=0 order={paid["order_id"]} pay_after_restore_and_replay=1', flush=True)

    def handoff_receipt(self, slug):
        manager, group_id, [(original, role), (next_staff, supervisor_role), (final_staff, final_role)] = (
            self.group_for_receivers(3))
        for staff_role in (supervisor_role, final_role):
            self.ok(manager.patch(f'/api/admin/roles/{staff_role.pk}/', {
                'permissions': [*staff_role.permissions, 'chat:supervise'],
            }, format='json'))
        receiver, successor, reader = [self.api(account) for account in (original, next_staff, final_staff)]
        boss = self.accounts[self.boss.pk]
        self.ok(self.recharge())
        entry = self.request_for_receiver(boss, receiver, 'handoff-audition')
        work, detail = f"{STAFF}{entry['id']}/", f"{USER}{entry['id']}/"
        self.ok(receiver.post(f'{work}open/', {'group_id': group_id}, format='json'))
        self.prepare(self.provider)
        recording = self.upload(self.provider, '交接试音')
        candidate = self.ok(self.post(f'{detail}candidates/', {'recording_id': recording['id']}))
        self.login(self.boss)
        quote = self.ok(self.post(f'{detail}quote/', {'candidate_id': candidate['id'], 'payment_method': 'WALLET'}))
        confirm = {'quote_token': quote['quote_token'], 'client_request_id': 'handoff-confirm'}
        applied = StaffAuditionCandidate.objects.get(pk=candidate['id'])
        expected_recipients = {(applied.lead_id, applied.lead_cycle)}
        if applied.partner_id:
            expected_recipients.add((applied.partner_id, applied.partner_cycle))
        with patch('orders.staff_audition_views.notify_messages_after_commit',
                   wraps=notify_messages_after_commit) as notices:
            authorization = self.ok(self.post(f'{detail}confirm/', confirm))['confirmation']
            self.assertEqual(self.ok(self.post(f'{detail}confirm/', confirm))['confirmation'], authorization)
        self.assertEqual(sorted((call.args[0], call.kwargs['business_cycle']) for call in notices.call_args_list),
                         sorted(expected_recipients))
        execution = {'confirmation_id': authorization['id'], 'client_request_id': 'handoff-execute'}
        session_id = self.ok(receiver.get(work))['session_id']
        transfer = f'/api/admin/chat-sessions/{session_id}/transfer/'

        self.ok(receiver.post(transfer, {'expected_version': 1, 'account_id': next_staff.pk}, format='json'))
        self.assertEqual(receiver.post(f'{work}execute/', execution, format='json').status_code, 404)
        self.ok(manager.patch(f'/api/admin/roles/{role.pk}/', {
            'permissions': [permission for permission in role.permissions if permission != 'order:dispatch'],
        }, format='json'))
        self.assertEqual(receiver.post(f'{work}execute/', execution, format='json').status_code, 403)
        pending = self.ok(successor.get(work))
        self.assertEqual(pending['status'], 'CONFIRMED')
        self.assertEqual(pending['confirmation'], authorization)
        self.assertIsNone(pending['execution_request_id'])
        self.assertFalse(Transaction.objects.filter(tx_type='PAY').exists())

        paid = self.ok(successor.post(f'{work}execute/', execution, format='json'))
        wallet = Wallet.objects.get(account=boss)
        balance = wallet.balance
        ledger_fields = ('pk', 'order_id', 'tx_type', 'amount', 'balance_before', 'balance_after', 'operator_account_id')
        ledger = list(wallet.transactions.order_by('pk').values_list(*ledger_fields))
        self.ok(successor.post(transfer, {'expected_version': 2, 'account_id': final_staff.pk}, format='json'))
        self.assertEqual(successor.post(f'{work}execute/', execution, format='json').status_code, 404)
        recovered = self.ok(reader.get(work))
        self.assertEqual(recovered['confirmation'], authorization)
        self.assertEqual((recovered['status'], recovered['order_id'], recovered['executed_by_id']),
                         ('EXECUTED', paid['order_id'], next_staff.pk))
        self.assertEqual(recovered['execution_request_id'], execution['client_request_id'])
        supervisor_detail = {key: value for key, value in recovered.items() if key != 'execution_request_id'}
        self.assertEqual(self.ok(successor.get(work)), supervisor_detail)
        other_host = 'xa.esports.club' if slug == 'shenglang' else 'sl.esports.club'
        self.assertEqual(successor.get(work, HTTP_HOST=other_host).status_code, 401)
        self.assertEqual(successor.post(
            f'{work}execute/', execution, format='json', HTTP_HOST=other_host).status_code, 401)
        self.assertEqual(self.ok(reader.post(f'{work}execute/', execution, format='json')), paid)
        for mismatch in ({**execution, 'client_request_id': 'unrelated'}, {**execution, 'confirmation_id': 999999}):
            self.assertEqual(reader.post(f'{work}execute/', mismatch, format='json').status_code, 409)

        manager_role = self.admin.admin_membership.roles.get()
        manager_role.permissions = [*manager_role.permissions, 'admin:edit']
        manager_role.save(update_fields=['permissions'])
        membership_url = f'/api/admin/admins/{final_staff.admin_membership.pk}/'
        (revoked,), waiting = self.while_group_locked(
            group_id, [lambda: reader.post(f'{work}execute/', execution, format='json')],
            while_waiting=lambda: manager.patch(membership_url, {'is_active': False}, format='json'))
        self.assertEqual(revoked.status_code, 403, revoked.data)
        self.assertEqual(reader.get(work).status_code, 403)
        self.ok(manager.patch(membership_url, {'is_active': True}, format='json'))
        self.assertEqual(self.ok(reader.post(f'{work}execute/', execution, format='json')), paid)

        old_phone, new_phone = '13800001123', '13800001124'
        self.ok(manager.patch(membership_url, {'phone': old_phone}, format='json'))
        old_session = self.sms_console(slug, final_staff, old_phone)
        self.assertEqual(self.ok(old_session.get(work)), recovered)
        (stale,), phone_waiting = self.while_group_locked(
            group_id, [lambda: old_session.post(f'{work}execute/', execution, format='json')],
            while_waiting=lambda: manager.patch(membership_url, {'phone': new_phone}, format='json'))
        self.assertEqual(stale.status_code, 403, stale.data)
        self.assertEqual(old_session.get(work).status_code, 401)
        PasswordLoginChallenge.objects.filter(account=final_staff).update(
            sms_sent_at=timezone.now() - timedelta(seconds=61))
        reader = self.sms_console(slug, final_staff, new_phone)
        self.assertEqual(self.ok(reader.get(work)), recovered)
        for error in (DatabaseError, InterfaceError):
            with patch('orders.staff_audition_views.account_for_claims', side_effect=error):
                unavailable = reader.post(f'{work}execute/', execution, format='json')
            self.assertEqual(unavailable.status_code, 503, unavailable.data)
            self.assertEqual(unavailable.data['msg'], '门店账号服务暂不可用，请稍后重试')
        self.assertEqual(self.ok(reader.post(f'{work}execute/', execution, format='json')), paid)
        self.assertEqual(old_session.post(f'{work}execute/', execution, format='json').status_code, 401)

        self.ok(manager.post(f'{STAFF}groups/', {
            'name': StaffAuditionGroup.objects.get(pk=group_id).name,
            'member_ids': [next_staff.pk],
        }, format='json'))
        self.assertEqual(self.ok(reader.get(work)), supervisor_detail)
        self.assertEqual(reader.post(f'{work}execute/', execution, format='json').status_code, 404)
        owner_detail = self.ok(self.client.get(detail))
        self.assertEqual(owner_detail['confirmation'], authorization)
        self.assertNotIn('execution_request_id', owner_detail)
        self.assertEqual(StaffAudition.objects.get(pk=entry['id']).confirmations.count(), 1)
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(list(Transaction.objects.filter(tx_type='PAY').values_list(
            'order_id', 'amount', 'operator_account_id')), [(paid['order_id'], -quote['amount'], next_staff.pk)])
        wallet.refresh_from_db()
        self.assertEqual(wallet.balance, balance)
        self.assertEqual(list(wallet.transactions.order_by('pk').values_list(*ledger_fields)), ledger)
        print(f'SA05 {slug} audition={entry["id"]} confirmation={authorization["id"]} '
              f'original_request={execution["client_request_id"]} order={paid["order_id"]} pay=1 '
              f'replay_waiting={waiting} revoked=403 phone_waiting={phone_waiting} stale_session=403', flush=True)

    def post_concurrently(self, paths, payload, staff):
        store = current_store()
        host = self.client.defaults['HTTP_HOST']
        token = issue_account_tokens(staff)[0]
        barrier = Barrier(2)

        def execute(path):
            try:
                with store_context(store):
                    client = APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION=f'Bearer {token}')
                    barrier.wait(timeout=5)
                    return client.post(path, payload, format='json')
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = [executor.submit(execute, path) for path in paths]
            return [result.result(timeout=15) for result in results]

    def scenario(self, slug, count, *, expired, pause_book, cutover, delayed_quote):
        # 仅过期用例预固定数据库会话时点，由 exercise.run 在各店上下文内开始和还原。

        staff = self.accounts[self.admin.pk]
        boss = self.accounts[self.boss.pk]
        role = self.admin.admin_membership.roles.get()
        role.permissions = [*role.permissions, 'chat:view', 'chat:supervise']
        role.save(update_fields=['permissions'])
        ClubOperationConfig.objects.get_or_create(pk=1)
        if settings.WALLET_BOOK_WRITE_GATE_ENABLED:
            from wallet.models import WalletBookWriteGate
            WalletBookWriteGate.objects.get_or_create(pk=1)
        if pause_book or cutover:
            from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes
        session = ChatSession.objects.create(account=boss, claimed_by=staff)
        self.service.billing_provider_count = count
        self.service.fulfillment_provider_count = count
        if cutover:
            from wallet.models import SystemConfig
            from wallet.settlement_clocks import CONFIG_KEY

            SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={
                'value': '{"aftersale_hours": 0, "income_freeze_hours": 0, "version": 1}',
            })
            self.service.price = 9990
            self.service.commission_rate = 7
        self.service.save(update_fields=['billing_provider_count', 'fulfillment_provider_count', 'price', 'commission_rate'])
        self.ok(self.recharge())
        group = self.ok(self.post(f'{STAFF}groups/', {'name': '联调派单组', 'member_ids': [staff.pk]}))
        self.login(self.boss)
        payload = {'session_id': session.pk, 'service_id': self.service.pk, 'client_request_id': 'commission-1'}
        item = self.ok(self.post(USER, payload))
        self.assertEqual(self.ok(self.post(USER, payload))['id'], item['id'])
        second = self.ok(self.post(USER, {**payload, 'client_request_id': 'commission-2'}))
        self.login(self.admin)
        launch = {'group_id': group['id']}
        if not expired:
            paths = [f"{STAFF}{entry['id']}/open/" for entry in (item, second)]
            opened = self.post_concurrently(paths, launch, staff)
            self.assertEqual(sorted(row.status_code for row in opened), [200, 409])
            if opened[1].status_code == 200:
                item, second = second, item
        else:
            self.ok(self.post(f"{STAFF}{item['id']}/open/", launch))
        detail = f"{USER}{item['id']}/"
        work = f"{STAFF}{item['id']}/"
        self.assertEqual(self.client.get(f'{work}execute/').status_code, 405)
        self.assertEqual(self.post(STAFF, {}).status_code, 405)
        self.ok(self.post(f'{work}open/', launch))
        self.assertEqual(self.post(f"{STAFF}{second['id']}/open/", launch).status_code, 409)
        self.assertEqual(self.post(f'{work}execute/', {'confirmation_id': 1, 'client_request_id': 'early'}).status_code, 409)

        lead = self.prepare(self.provider)
        lead.nickname = ''
        lead.save()
        self.provider.escort_profile.display_name = '云帆'
        self.provider.escort_profile.save()
        recording = self.upload(self.provider, '本人试音')
        data = {'recording_id': recording['id']}
        recordings = {lead.pk: recording['id']}
        providers = [lead.pk]
        if count == 2:
            partner = make_provider(deposit_paid=40000, wechat_avatar_legacy_exempt=True)
            partner_account = self.prepare(partner)
            roster = self.ok(self.client.get(f'{detail}teammates/'))['items']
            self.assertIn(partner_account.pk, [entry['account_id'] for entry in roster])
            data['partner_id'] = partner_account.pk
            providers.append(partner_account.pk)
        candidate = self.ok(self.post(f'{detail}candidates/', data))
        self.assertEqual(self.ok(self.post(f'{detail}candidates/', data))['id'], candidate['id'])
        self.login(self.boss)
        quote_payload = {'candidate_id': candidate['id'], 'payment_method': 'WALLET'}
        if count == 2:
            self.assertEqual(self.post(f'{detail}quote/', quote_payload).status_code, 409)
            partner_recording = self.upload(partner, '队友本人试音')
            recordings[partner_account.pk] = partner_recording['id']
            self.ok(self.post(f"{detail}candidates/{candidate['id']}/confirm/", {'recording_id': partner_recording['id']}))
            self.login(self.boss)
        listing = self.ok(self.client.get(detail))['candidates'][0]
        self.assertTrue(listing['ready'])
        self.assertEqual(len(listing['members']), count)
        self.assertEqual({member['account_id']: member['recording']['id'] for member in listing['members']}, recordings)
        self.assertEqual(listing['members'][0]['nickname'], '云帆')
        other_host = 'xa.esports.club' if slug == 'shenglang' else 'sl.esports.club'
        self.assertIn(self.client.get(detail, HTTP_HOST=other_host).status_code, (401, 403))
        audio_urls = []
        for member in listing['members']:
            url = urlsplit(member['recording']['audio_url'])
            audio_path = f'{url.path}?{url.query}' if url.query else url.path
            audio_urls.append(audio_path)
            response = self.client.get(audio_path, HTTP_RANGE='bytes=0-43')
            self.assertEqual(response.status_code, 206)
            self.assertEqual(b''.join(response.streaming_content)[:4], b'RIFF')
            if url.query:
                self.assertEqual(self.client.get(audio_path, HTTP_HOST=other_host).status_code, 400)
            self.assertEqual(self.client.get(url.path, HTTP_HOST=other_host).status_code, 404)
        quote = self.ok(self.post(f'{detail}quote/', quote_payload))
        authorized = {'quote_token': quote['quote_token'], 'client_request_id': 'confirm-1'}
        self.login(self.admin)
        self.assertEqual(self.post(f'{detail}confirm/', authorized).status_code, 404)
        self.login(self.boss)
        previous = self.ok(self.post(f'{detail}confirm/', authorized))['confirmation']
        self.assertEqual(self.ok(self.post(f'{detail}confirm/', authorized))['confirmation']['id'], previous['id'])
        confirmation = self.ok(self.post(f'{detail}confirm/', {**authorized, 'client_request_id': 'confirm-2'}))['confirmation']
        self.assertNotEqual(previous['id'], confirmation['id'])
        self.assertFalse(Order.objects.exists())
        self.login(self.admin)
        execute = {'confirmation_id': confirmation['id'], 'client_request_id': 'execute-1'}
        self.assertEqual(self.post(f'{work}execute/', {**execute, 'confirmation_id': previous['id']}).status_code, 409)
        self.assertFalse(Order.objects.exists())
        wallet = Wallet.objects.get(account=boss)
        self.assertEqual(wallet.balance, 21000)
        prior_entries = list(wallet.transactions.order_by('pk').values_list('pk', 'tx_type', 'amount'))
        if expired:
            deadline = StaffAudition.objects.get(pk=item['id']).expires_at
            with mysql_settlement_time(deadline + timedelta(seconds=1)):
                if delayed_quote:
                    self.login(self.boss)
                    action, data = (('quote', quote_payload) if slug == 'shenglang' else
                                    ('confirm', {**authorized, 'client_request_id': 'late-confirm'}))
                    with patch('orders.staff_audition_views.store_now',
                               side_effect=[deadline - timedelta(microseconds=1), deadline]):
                        response = self.post(f'{detail}{action}/', data)
                    self.assertEqual((response.status_code, response.data.get('errorCode')),
                                     (409, 'STAFF_AUDITION_EXPIRED'), response.data)
                    self.assertFalse(StaffAudition.objects.get(pk=item['id']).confirmations.filter(
                        client_request_id='late-confirm').exists())
                    self.assertEqual(self.ok(self.post(f'{detail}confirm/', authorized))['confirmation'], previous)
                    self.login(self.admin)
                elif count == 1:
                    self.assertGreaterEqual(expire_staff_auditions.apply(headers={'store_slug': slug}).get(), 1)
                    self.assertEqual(expire_staff_auditions.apply(headers={'store_slug': slug}).get(), 0)
                self.assertEqual(self.post(f'{work}execute/', execute).status_code, 409)
                self.login(self.boss)
                for audio_path in audio_urls:
                    self.assertEqual(self.client.get(audio_path).status_code, 404)
                self.login(self.admin)
            self.assertEqual(self.ok(self.client.get(work))['status'], 'EXPIRED')
            self.assertIsNone(StaffAudition.objects.get(pk=item['id']).active_group_id)
            self.assertEqual(Message.objects.filter(recipient_account=boss, title='客服代派试音已超时',
                action_url=f'/staff-auditions/{item["id"]}').count(), 1)
            self.assertFalse(Order.objects.exists())
            wallet.refresh_from_db()
            self.assertEqual(wallet.balance, 21000)
            self.assertEqual(list(wallet.transactions.order_by('pk').values_list('pk', 'tx_type', 'amount')), prior_entries)
            print(f'SA05 {slug} audition={item["id"]} expired balance=21000 order=none', flush=True)
        else:
            if cutover:
                self.assertTrue(pause_wallet_writes('audition-wallet-cutover'))
                self.assertTrue(convert_live_wallets(pause_request_id='audition-wallet-cutover')['changed'])
                self.assertTrue(resume_wallet_writes('audition-wallet-cutover', expected_coin_units=100))
                changed = self.post(f'{work}execute/', execute)
                self.assertEqual((changed.status_code, changed.data.get('errorCode')),
                                 (409, 'WALLET_UNIT_CHANGED'), changed.data)
                self.assertFalse(Order.objects.exists())
                self.assertEqual(list(wallet.transactions.order_by('pk').values_list('pk', 'tx_type', 'amount')), prior_entries)

                self.login(self.boss)
                original = self.ok(self.post(f'{detail}confirm/', authorized))['confirmation']
                self.assertEqual(original['quote']['amount'], 9990 * count)
                self.assertNotIn('coin_units_per_coin', original['quote'])
                stale = self.post(f'{detail}confirm/', {**authorized, 'client_request_id': 'confirm-3'})
                self.assertEqual((stale.status_code, stale.data.get('errorCode')),
                                 (409, 'WALLET_UNIT_CHANGED'), stale.data)
                quote = self.ok(self.post(f'{detail}quote/', quote_payload))
                self.assertEqual((quote['original_amount'], quote['amount'], quote['coin_units_per_coin']),
                                 (99900 * count, 99900 * count, 100))
                native_authorization = {'quote_token': quote['quote_token'], 'client_request_id': 'confirm-3'}
                confirmation = self.ok(self.post(f'{detail}confirm/', native_authorization))['confirmation']
                self.assertEqual(confirmation['quote']['coin_units_per_coin'], 100)
                execute['confirmation_id'] = confirmation['id']
                from orders.models import StaffAuditionConfirmation

                original_confirmation = StaffAuditionConfirmation.objects.get(pk=confirmation['id'])
                self.assertEqual(original_confirmation.quote_coin_units_per_coin, 100)
                saved = original_confirmation.quote
                StaffAuditionConfirmation.objects.filter(pk=original_confirmation.pk).update(
                    quote={**saved, 'quote': {**saved['quote'], 'amount': saved['quote']['amount'] - 1}})
                self.assertEqual(self.post(f'{detail}confirm/', native_authorization).status_code, 409)
                self.assertEqual(self.ok(self.client.get(detail))['confirmation']['quote_status'], 'REVIEW')
                self.login(self.admin)
                self.assertIsNone(self.ok(self.client.get(work))['confirmation']['quote'])
                self.assertEqual(self.post(f'{work}execute/', execute).status_code, 409)
                StaffAuditionConfirmation.objects.filter(pk=original_confirmation.pk).update(
                    quote={key: value for key, value in saved.items() if key != 'options'})
                self.assertEqual(self.post(f'{work}execute/', execute).status_code, 409)
                legacy_shape = {'options': saved['options'], 'quote': {
                    key: value for key, value in saved['quote'].items() if key != 'coin_units_per_coin'}}
                StaffAuditionConfirmation.objects.filter(pk=original_confirmation.pk).update(quote=legacy_shape)
                self.assertEqual(self.ok(self.client.get(work))['confirmation']['quote_status'], 'REVIEW')
                self.login(self.boss)
                self.assertIsNone(self.ok(self.client.get(detail))['confirmation']['quote'])
                self.login(self.admin)
                self.assertFalse(Order.objects.exists())
                StaffAuditionConfirmation.objects.filter(pk=original_confirmation.pk).update(quote=saved)

                from wallet.services import get_wallet

                def revoke_after_wallet_lock(*args, **kwargs):
                    locked_wallet = get_wallet(*args, **kwargs)
                    store = current_store()

                    def revoke():
                        try:
                            with store_context(store):
                                type(role).objects.filter(pk=role.pk).update(permissions=['chat:view'])
                        finally:
                            connections.close_all()

                    with ThreadPoolExecutor(max_workers=1) as pool:
                        pool.submit(revoke).result(timeout=5)
                    return locked_wallet

                with patch('console.views_orders.get_wallet', side_effect=revoke_after_wallet_lock):
                    self.assertEqual(self.post(f'{work}execute/', execute).status_code, 403)
                self.assertFalse(Order.objects.exists())
                self.assertEqual(list(wallet.transactions.order_by('pk').values_list('pk', 'tx_type', 'amount')), prior_entries)
                role.save(update_fields=['permissions'])
            if pause_book:
                self.assertTrue(pause_wallet_writes('audition-execution-pause'))
                blocked = self.post(f'{work}execute/', execute)
                self.assertEqual((blocked.status_code, blocked.data.get('errorCode')),
                                 (503, 'WALLET_BOOK_WRITE_PAUSED'), blocked.data)
                self.assertEqual(StaffAudition.objects.get(pk=item['id']).status, 'CONFIRMED')
                self.assertFalse(Order.objects.exists())
                self.assertEqual(list(wallet.transactions.order_by('pk').values_list('pk', 'tx_type', 'amount')), prior_entries)
                self.assertTrue(resume_wallet_writes('audition-execution-pause', expected_coin_units=10))
            self.service.price += 100
            self.service.save(update_fields=['price'])
            self.assertEqual(self.post(f'{work}execute/', execute).status_code, 409)
            self.assertFalse(Order.objects.exists())
            self.service.price -= 100
            self.service.save(update_fields=['price'])
            unit, paid, initial_balance = (100, 99900 * count, 210000) if cutover else (10, 10000 * count, 21000)
            if cutover:
                from orders.state_machine import IllegalTransitionError
                with patch('console.views_orders.transition', side_effect=IllegalTransitionError('指派状态已变化')) as assign:
                    self.assertEqual(self.post(f'{work}execute/', execute).status_code, 400)
                assign.assert_called_once()
                self.assertFalse(Order.objects.exists())
                self.assertFalse(wallet.transactions.filter(tx_type='PAY').exists())
                self.assertEqual(Wallet.objects.get(pk=wallet.pk).balance, initial_balance)
            outcomes = [self.ok(response) for response in self.post_concurrently([f'{work}execute/'] * 2, execute, staff)]
            outcome = outcomes[0]
            self.assertEqual(outcomes[1]['order_id'], outcome['order_id'])
            if pause_book or cutover:
                self.assertTrue(pause_wallet_writes('audition-execution-replay'))
            self.assertEqual(self.ok(self.post(f'{work}execute/', execute)), outcome)
            self.assertEqual(self.post(f'{work}execute/', {**execute, 'confirmation_id': previous['id']}).status_code, 409)
            order = Order.objects.get(pk=outcome['order_id'])
            self.assertEqual(Order.objects.count(), 1)
            self.assertEqual((order.status, order.payment_status), ('GRABBED', 'PAID'))
            self.assertEqual((order.responsible_staff_id, order.funding_confirmation['confirmed_by_account_id'],
                              order.funding_confirmation['confirmation_id']), (staff.pk, boss.pk, confirmation['id']))
            self.assertEqual(set(order.providers.values_list('provider_account_id', flat=True)), set(providers))
            self.assertEqual(list(order.transactions.values_list('tx_type', 'amount', 'operator_account_id',
                                                                 'coin_units_per_coin')),
                             [('PAY', -paid, staff.pk, unit)])
            wallet.refresh_from_db()
            self.assertEqual(wallet.balance, initial_balance - paid)
            self.assertEqual(list(DefaultPaymentSource.objects.filter(snapshot__order=order)
                                  .values_list('kind', 'amount', 'snapshot__coin_units_per_coin')),
                             [('PREPAID', paid, unit)])
            if cutover:
                from orders.precise_settlement import verify_plan
                from orders.precise_settlement_models import OrderPreciseSettlement
                plan = OrderPreciseSettlement.objects.select_related('payment__wallet').get(order=order)
                self.assertEqual(outcome['payment'], {'transaction_id': plan.payment_id, 'amount': paid, 'coin_units_per_coin': 100})
                self.assertEqual((plan.paid_amount, plan.shop_income), (paid, 6993 * count))
                self.assertEqual(list(plan.shares.order_by('pk').values_list('settlement_base', 'provider_income')),
                                 [(99900, 92907)] * count)
                self.assertEqual(len(verify_plan(order, plan, list(order.providers.all()))), count)
                from wallet.models import Transaction

                Transaction.objects.filter(pk=plan.payment_id).update(coin_units_per_coin=10)
                self.assertEqual(self.post(f'{work}execute/', execute).status_code, 409)
                StaffAuditionConfirmation.objects.filter(pk=original_confirmation.pk).update(
                    quote=legacy_shape, quote_coin_units_per_coin=10)
                self.assertEqual(self.post(f'{work}execute/', execute).status_code, 409)
                self.assertEqual(self.ok(self.client.get(work))['confirmation']['quote_status'], 'REVIEW')
                self.login(self.boss)
                self.assertIsNone(self.ok(self.client.get(detail))['confirmation']['quote'])
                self.assertEqual(self.ok(self.post(f'{detail}confirm/', authorized))['confirmation'], previous)
                StaffAuditionConfirmation.objects.filter(pk=original_confirmation.pk).update(
                    quote=saved, quote_coin_units_per_coin=100)
                self.assertEqual(order.transactions.filter(tx_type='PAY').count(), 1)
                Transaction.objects.filter(pk=plan.payment_id).update(coin_units_per_coin=100)
                self.assertTrue(resume_wallet_writes('audition-execution-replay', expected_coin_units=100))
                self.login(self.admin)
            self.assertEqual(Message.objects.filter(recipient_account=boss, related_order_id=order.pk,
                                                    title='客服已按你的试音确认付款派单').count(), 1)
            self.ok(self.post(f"{STAFF}{second['id']}/open/", launch))
            players = [self.provider, partner] if count == 2 else [self.provider]
            for player in players:
                self.login(player)
                assigned = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
                self.assertEqual(assigned['status'], 'GRABBED')
            if cutover:
                self.settle_precise_order(order, players)
                self.assertEqual(self.ok(self.post(f'{work}execute/', execute)), outcome)
            if pause_book:
                self.assertTrue(convert_live_wallets(pause_request_id='audition-execution-replay')['changed'])
                self.assertTrue(resume_wallet_writes('audition-execution-replay', expected_coin_units=100))
                self.login(self.admin)
                self.assertEqual(self.ok(self.post(f'{work}execute/', execute)), outcome)
                self.assertNotIn('payment', outcome)
                self.assertEqual(list(order.transactions.values_list('tx_type', 'amount', 'coin_units_per_coin')),
                                 [('PAY', -paid, 10)])
                order.transactions.filter(tx_type='PAY').update(amount=-paid + 1)
                self.assertEqual(self.post(f'{work}execute/', execute).status_code, 409)
                order.transactions.filter(tx_type='PAY').update(amount=-paid)
                from wallet.models import IdempotencyKey

                receipt = IdempotencyKey.objects.get(account=staff, request_id=execute['client_request_id'])
                receipts = IdempotencyKey.objects.filter(pk=receipt.pk)
                receipts.update(response={**receipt.response, 'code': 409})
                self.assertEqual(self.post(f'{work}execute/', execute).status_code, 409)
                receipts.update(response=receipt.response, request_fingerprint='0' * 64)
                self.assertEqual(self.post(f'{work}execute/', execute).status_code, 409)
                receipts.update(request_fingerprint=receipt.request_fingerprint)
                self.assertEqual(self.ok(self.post(f'{work}execute/', execute)), outcome)
                wallet.refresh_from_db()
                self.assertEqual((wallet.balance, wallet.coin_units_per_coin), ((initial_balance - paid) * 10, 100))
            print(f'SA05 {slug} audition={item["id"]} order={order.order_no} boss={boss.pk} '
                  f'staff={staff.pk} providers={providers} wallet={initial_balance}/{wallet.balance} U{unit}', flush=True)

    def settle_precise_order(self, order, players):
        from engagement.tasks import confirm_due_consumption
        from engagement.test_real_matured_settlement import MaturedSettlementRealTest

        for action, image in (('start', 'entry_image'), ('complete', 'completion_image')):
            for player in players:
                self.login(player)
                self.ok(self.client.post(f'/api/orders/orders/{order.pk}/{action}/',
                    {image: release_flow.screenshot()}, format='multipart'))
        # 注册会自动开钱包，审批前让末席缺少钱包，核实整单暂缓入账。
        last_player = players[-1]
        auto_wallet = Wallet.objects.get(user=last_player)
        self.assertEqual(auto_wallet._state.db, current_store().database_alias)
        self.assertEqual((auto_wallet.user_id, auto_wallet.balance, auto_wallet.coin_units_per_coin),
                         (last_player.pk, 0, 100))
        self.assertEqual((auto_wallet.frozen_amount, auto_wallet.total_recharge, auto_wallet.total_gift),
                         (0, 0, 0))
        self.assertFalse(auto_wallet.transactions.exists())
        auto_wallet.delete()
        for player in players:
            profile = player.escort_profile
            profile.deposit_paid = profile.effective_deposit_required
            profile.save(update_fields=['deposit_paid'])
            MaturedSettlementRealTest._approve_precise_report(self, order, player)
            confirm_due_consumption()
        from wallet.services import get_wallet
        order.refresh_from_db()
        self.assertIsNone(order.settled_at)
        self.assertFalse(order.transactions.exclude(tx_type='PAY').exists())
        self.assertFalse(Wallet.objects.filter(user=last_player).exists())
        for seated in players[:-1]:
            seated_wallet = Wallet.objects.get(user=seated)
            self.assertEqual((seated_wallet.balance, seated_wallet.coin_units_per_coin), (0, 100))
            self.assertFalse(seated_wallet.transactions.exists())
        for player in players:
            recipient = get_wallet(account=self.accounts[player.pk], user=player)
            self.assertEqual((recipient.balance, recipient.coin_units_per_coin), (0, 100))
        confirm_due_consumption()
        self.assertEqual(confirm_due_consumption(), 0)
        order.refresh_from_db()
        self.assertIsNotNone(order.settled_at)
        credits = list(order.transactions.exclude(tx_type='PAY').order_by('pk')
                       .values_list('tx_type', 'amount', 'coin_units_per_coin'))
        self.assertEqual(credits, [('INCOME', 92907, 100)] * len(players) + [('SHOP_INCOME', 6993 * len(players), 100)])
