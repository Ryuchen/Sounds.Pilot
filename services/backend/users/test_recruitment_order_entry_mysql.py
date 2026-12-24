"""First paid open-round receipt and first confirmed reservation for one readmitted provider."""
from datetime import timedelta
from io import BytesIO
import json
import secrets
from time import sleep
from unittest import skipUnless
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.db import connections
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient, APITransactionTestCase
from rest_framework_simplejwt.tokens import AccessToken

from club_accounts.models import ClubAccount, WechatIdentity
from club_accounts.provider_retirement import preview_retirement, retire_provider
from club_accounts.services import get_or_create_account_for_legacy_user, link_legacy_relations
from club_accounts.tokens import issue_account_tokens
from common.mysql_test_support import require_disposable_mysql
from console.capacity_config import save_capacity
from console.grab_config import save_grab_window
from console.models import AccountBan
from console.recruitment_admission import PERMISSIONS
from console.reservation_deadlines import save_deadlines
from engagement.models import ClubOperationConfig, PointFundingLot
from orders.grab_clock_contract import round_identity_valid
from orders.grab_round_opening import opening_bounds
from orders.models import (
    Order, OrderGrabReceiptProbe, OrderGrabRound, OrderGrabSingleAdmission, Reservation, ReservationClockReceipt,
    ReservationStatusLog,
)
from orders.tasks import open_committed_grab_order
from orders.tests.factories import make_service, make_user, make_wallet
from orders.tests.test_reservation_api import LIST_URL, slot
from stores.context import store_context
from stores.models import Store
from stores.tests_hosts import xinan_store
from users.models import EscortProfile, ProviderRegistration, RecruitmentAdmission, RecruitmentResult
from users.recruitment_eligibility import MISSING_CURRENT_ADMISSION
from users.test_recruitment_readmission import ReentryFixtures
from wallet.models import CashDepositTopup, SystemConfig


def emit(event, **fields):
    print('PILOT42 ' + json.dumps({'event': event, **fields}, ensure_ascii=False, default=str), flush=True)


@skipUnless('store_a' in settings.DATABASES and 'store_b' in settings.DATABASES
            and connections['store_a'].vendor == 'mysql' and settings.ISOLATED_CONTROL_PLANE,
            'Requires two registered MySQL stores')
@override_settings(
    PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'], LEGACY_FORCE_AUTH_COMPAT=False,
    WECHAT_MOCK_LOGIN=False, WECHAT_H5_APPID='wx-test', WECHAT_H5_SECRET='test-secret',
    WECHAT_H5_ALLOWED_ORIGINS=['https://sl.esports.club', 'https://xa.esports.club'],
    WECHAT_H5_AVATAR_SYNC_ENABLED=True, PROVIDER_WECHAT_GATE_ENABLED=True,
    ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club'], LICENSE_ACCOUNT_ADMISSION_ENABLED=False,
    PROVIDER_RETIREMENT_ENABLED=True, PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=True,
    GRAB_SINGLE_WINDOW_ENABLED=True, GRAB_POOL_ENTRY_SNAPSHOT_ENABLED=True,
    GRAB_COMMITTED_OPENING_ENABLED=True, GRAB_DB_CLOCK_TRUSTED_FOR_TESTS_ONLY=False,
    PRESTART_SCOPE_SNAPSHOT_ENABLED=True, REFUND_DEPOSIT_DEFICIT_ENFORCE_ENABLED=True,
    KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
)
class ReadmittedOrderEntryTests(ReentryFixtures, APITransactionTestCase):
    databases = {'default', 'store_a', 'store_b'}

    def setUp(self):
        for alias in self.databases:
            require_disposable_mysql(connections[alias])
        self.assertTrue(settings.ISOLATED_CONTROL_PLANE)
        self.assertEqual(settings.CELERY_BROKER_URL, 'memory://')
        self.assertEqual(settings.STORE_CHANNEL_LAYER['BACKEND'], 'channels.layers.InMemoryChannelLayer')
        self.assertIn('locmem', settings.CACHES['default']['BACKEND'])
        emit('resources', databases={alias: connections[alias].settings_dict['NAME']
                                    for alias in sorted(self.databases)}, message_broker=settings.CELERY_BROKER_URL)
        self.prepare_stores()

    def prepare_stores(self):
        self.a = Store.objects.create(slug='shenglang', name='声浪合成门店', entity_prefix='SL',
            database_alias='store_a', status=Store.Status.ACTIVE, initialized_at=timezone.now())
        self.b = xinan_store()
        # Kept MySQL schemas can start at different IDs. Only two inert fixture rows per
        # store place the allocators at the same position before either real intake.
        offline = dict(account_type='STAFF', password='!', is_active=False, can_login=False, can_view=False)
        positions = []
        for store in (self.a, self.b):
            with store_context(store):
                positions.append(ClubAccount.objects.create(username='pilot42-id-probe', **offline).pk)
        anchor = max(positions) + 1
        for store in (self.a, self.b):
            with store_context(store):
                ClubAccount.objects.create(pk=anchor, username='pilot42-id-anchor', **offline)

    def payload(self, **changes):
        if self.host == 'xa.esports.club':
            changes = {'username': 'pilot_reentry_fixture', 'phone': '13900001002',
                       'id_number': self.identity('002'), **changes}
        payload = super().payload(**changes)
        payload.pop('deposit_proof', None)
        return payload

    def success(self, response):
        self.assertEqual((response.status_code, response.data.get('code')), (200, 0), response.data.get('msg'))
        return response.data.get('data')

    def retire_and_rejoin(self, actor):
        original_cycle = self.account.business_cycle
        preview = preview_retirement(self.account, actor)
        self.assertTrue(preview['can_retire'], preview['facts']['blocking_reasons'])
        retired = retire_provider(self.account, actor, '隔离复考', preview['confirmation_token'],
                                  confirm=True, request_id='entry-retire-first-cycle')
        self.assertEqual(retired['business_cycle'], original_cycle + 1)
        self.login_client = APIClient(HTTP_HOST=self.host)
        credentials = {'audience': 'provider', 'username': self.account.username, 'password': self.payload()['password']}
        path = '/api/users/password-login/'
        # Capture the generated code at the synthetic recipient's transport, never override its verifier.
        with patch('users.password_login.send_verification_code') as delivery:
            challenge = self.success(self.login_client.post(path, credentials, format='json'))
        self.assertTrue(challenge['requiresSms'])
        delivery.assert_called_once()
        phone, code = delivery.call_args.args
        self.assertEqual(phone, self.original.phone)
        result = self.success(self.login_client.post(path, {**credentials, 'smsChallenge': challenge['smsChallenge'],
                                                           'smsCode': code}, format='json'))
        self.login_client.credentials(HTTP_AUTHORIZATION='Bearer ' + result['token'])
        self.account.refresh_from_db()
        self.assertEqual(self.account.business_cycle, original_cycle + 2)
        self.assertTrue(self.account.license_membership_active)
        claims = AccessToken(result['token'])
        self.assertEqual((claims['auth_method'], claims['account_id'], claims['business_cycle']),
                         ('password_sms', self.account.pk, self.account.business_cycle))

    def wechat_callback(self, purpose, profile):
        flow = self.success(self.owner.post('/api/users/h5-login/start/', {
            'audience': 'provider', 'purpose': purpose, 'return_origin': 'https://' + self.host,
        }, format='json'))
        query = parse_qs(urlsplit(flow['authorization_url']).query)
        self.assertEqual(query['scope'], ['snsapi_userinfo' if purpose == 'sync_avatar' else 'snsapi_base'])
        openid = 'synthetic-provider-' + self.host.split('.')[0]
        avatar = f'https://thirdwx.qlogo.cn/mmopen/{openid}/132'
        one_time_code = secrets.token_urlsafe(12)
        access = secrets.token_urlsafe(16)
        observed = []
        test_image = self.picture('avatar.png').read()

        def transport(opener, request, *args, **kwargs):
            url = getattr(request, 'full_url', request)
            parts = urlsplit(url)
            values = parse_qs(parts.query)
            observed.append(parts.path)
            self.assertEqual(parts.scheme, 'https')
            if url == avatar:
                self.assertEqual(purpose, 'sync_avatar')
                return BytesIO(test_image)
            self.assertEqual(parts.netloc, 'api.weixin.qq.com')
            if parts.path == '/sns/oauth2/access_token':
                self.assertEqual(values['code'], [one_time_code])
                self.assertEqual(values['appid'], [settings.WECHAT_H5_APPID])
                self.assertEqual(observed.count(parts.path), 1)
                data = {'openid': openid, 'access_token': access}
            else:
                self.assertEqual((parts.path, purpose), ('/sns/userinfo', 'sync_avatar'))
                self.assertEqual((values['access_token'], values['openid']), ([access], [openid]))
                data = {'openid': openid, 'headimgurl': avatar}
            return BytesIO(json.dumps(data).encode())

        browser = APIClient(HTTP_HOST=self.host)
        with patch('urllib.request.OpenerDirector.open', new=transport):
            callback = browser.get('/api/users/h5-login/callback/', {'state': query['state'][0], 'code': one_time_code})
        self.assertEqual(callback.status_code, 200)
        self.assertIn('微信授权已完成'.encode(), callback.content)
        result = self.success(browser.get('/api/users/h5-login/status/', {
            'ticket': flow['ticket'], 'poll_token': flow['poll_token'],
        }))
        self.assertEqual(result['status'], 'CONFIRMED')
        self.account.refresh_from_db()
        profile.refresh_from_db()
        self.assertTrue(self.account.is_openid_bound)
        self.assertTrue(WechatIdentity.objects.filter(account=self.account, channel='OFFICIAL_H5',
                                                     appid=settings.WECHAT_H5_APPID, openid=openid).exists())
        self.assertFalse(profile.wechat_avatar_legacy_exempt)
        if purpose == 'sync_avatar':
            self.assertEqual(result, {'status': 'CONFIRMED', 'avatarSynced': True})
            self.assertEqual((profile.avatar_source, self.account.avatar_url), ('WECHAT', avatar))
            self.assertIsNotNone(profile.wechat_avatar_verified_at)
            self.assertEqual(profile.wechat_acceptance_error(), '')
            self.assertEqual(observed, ['/sns/oauth2/access_token', '/sns/userinfo', urlsplit(avatar).path])
        else:
            self.assertIsNone(profile.wechat_avatar_verified_at)
            self.assertEqual(observed, ['/sns/oauth2/access_token'])

    def start_reentry(self, host):
        self.host = host
        self.client = APIClient(HTTP_HOST=host)
        ReentryFixtures.setUp(self)
        self.seed_retired()
        self.owner = self.login_client
        self.assertEqual(self.original.deposit_mode, 'EARNINGS')
        self.assertFalse(self.original.deposit_proof)
        self.assertFalse(CashDepositTopup.objects.exists())
        return self.submit_reentry()

    def prepare_store(self, store, host):
        reentry = self.start_reentry(host)
        training, exam = self.record_pair('entry-exam', reentry=reentry)
        self.assertEqual(exam['training_result_id'], training['id'])
        self.authenticate_admin(PERMISSIONS)
        admission = self.accepted(self.client.post(self.admit, self.admission_body(reentry, exam['id']), format='json'))
        self.assertEqual((admission['account_id'], admission['business_cycle'], admission['assessment_result_id']),
                         (self.account.pk, self.account.business_cycle, exam['id']))
        profile = EscortProfile.objects.get(account=self.account)
        self.assertEqual(profile.status, EscortProfile.Status.OFFLINE)
        self.assertFalse(self.account.is_openid_bound)
        self.wechat_callback('bind_wechat', profile)
        self.wechat_callback('sync_avatar', profile)
        self.success(self.owner.post('/api/users/escorts/status/', {'status': 'AVAILABLE'}, format='json'))
        admin_actor = self.authenticate_admin(['escort:view', 'user:ban'])
        emit('provider', store=store.slug, account=self.account.pk, cycle=self.account.business_cycle,
             original_admission=self.first_receipt['admission_id'], admission=admission['admission_id'],
             exam=exam['id'], wechat_avatar_verified_at=profile.wechat_avatar_verified_at,
             avatar_source=profile.avatar_source, legacy_exempt=profile.wechat_avatar_legacy_exempt,
             wechat_bound=self.account.is_openid_bound, login='password_sms', deposit_mode=self.original.deposit_mode)
        return {**self.prepare_order_context(store, host), 'admin': self.client,
                'profile': profile, 'admin_actor': admin_actor.pk}

    def prepare_order_context(self, store, host):
        buyer = make_user()
        buyer_account = get_or_create_account_for_legacy_user(buyer)
        link_legacy_relations(buyer, buyer_account)
        wallet = make_wallet(buyer, balance=100000)
        wallet.account = buyer_account
        wallet.save(update_fields=['account'])
        ClubOperationConfig.objects.get_or_create(pk=1)
        PointFundingLot.objects.create(account=buyer_account, source_key='entry-opening-principal',
                                       kind=PointFundingLot.Kind.PREPAID, remaining=100000)
        boss = APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(buyer_account)[0])
        service = make_service(name='隔离单陪', price=1000)
        save_grab_window(180, 0, lambda *_: None)
        save_capacity(3, 0, lambda *_: None)
        save_deadlines(30, 60, 0, lambda *_: None)
        for delay, tier in enumerate(('BLACK', 'GOLD', 'SILVER', 'BRONZE', 'NONE')):
            SystemConfig.objects.update_or_create(key='provider_pass_delay_seconds_' + tier,
                                                   defaults={'value': str(delay)})
        return dict(store=store.slug, provider=self.account, client=self.owner, service=service, boss=boss, wallet=wallet)

    def pay_offer(self, local, suffix):
        key = 'pilot42-order-' + suffix
        data = self.success(local['boss'].post('/api/orders/create/', {
            'service_id': local['service'].pk, 'dispatch_mode': 'AUTO_GRAB', 'client_request_id': key,
        }, format='json'))
        order = Order.objects.get(pk=data['id'])
        self.assertEqual((order.status, order.payment_status, order.requires_boss_selection), ('PENDING', 'PAID', False))
        payment = order.transactions.get(tx_type='PAY')
        self.assertLess(payment.amount, 0)
        self.assertEqual(payment.wallet_id, local['wallet'].pk)
        return order, payment

    def offer(self, local, suffix):
        order, payment = self.pay_offer(local, suffix)
        # Run the actual post-commit opening task in the store context; the broker is process-local.
        self.assertEqual(open_committed_grab_order.run(order.pk), 'OPENED')
        round_ = OrderGrabRound.objects.get(pool__order=order)
        self.assertEqual(round_.single_state.status, 'OPEN')
        self.assertTrue(round_identity_valid(round_))
        latest_open = opening_bounds(round_)[1]
        unranked_delay = round_.pool.visibility_delays['']
        self.assertEqual(unranked_delay, 4)
        visible_at = latest_open + timedelta(seconds=unranked_delay)
        sleep(max(0, (visible_at - timezone.now()).total_seconds()) + 0.1)
        emit('opening', store=local['store'], order=order.pk, request='pilot42-order-' + suffix, payment=payment.pk,
             debit=payment.amount, round=round_.pk, opened_by=latest_open, visible_by=visible_at,
             deadline=round_.deadline, status=round_.single_state.status)
        return order, round_

    def grab(self, local, order, round_, key):
        path = f'/api/orders/orders/{order.pk}/grab/'
        payload = {'client_request_id': key}
        receipt = self.success(local['client'].post(path, payload, format='json'))
        self.assertEqual(receipt['status'], 'PENDING')
        self.assertEqual(self.success(local['client'].post(path, payload, format='json')), receipt)
        candidate = OrderGrabSingleAdmission.objects.get(round=round_, account=local['provider'])
        self.assertEqual((candidate.receipt.actor_id, candidate.receipt.round_id),
                         (local['provider'].pk, round_.pk))
        self.assertEqual((candidate.status, candidate.receipt_id, candidate.receipt.actor_business_cycle,
                          candidate.receipt.request_key), ('ACTIVE', receipt['receipt_id'],
                                                            local['provider'].business_cycle, key))
        order.refresh_from_db()
        self.assertIsNone(order.provider_account_id)
        emit('grab', store=local['store'], account=local['provider'].pk, cycle=candidate.receipt.actor_business_cycle,
             order=order.pk, round=round_.pk, request=key, receipt=candidate.receipt_id,
             candidate=candidate.pk, status=receipt['status'], original=receipt, replay=True)

    def invite(self, local, days):
        start = slot(days_ahead=days)
        payload = {'provider_account_id': local['provider'].pk, 'service_id': local['service'].pk,
                   'start_time': start.isoformat(), 'end_time': (start + timedelta(hours=1)).isoformat(),
                   'game_rounds': 1}
        response = local['boss'].post(LIST_URL, payload, format='json')
        self.assertIn(response.status_code, (200, 201), response.data.get('msg'))
        self.assertEqual(response.data['code'], 0, response.data.get('msg'))
        booking = Reservation.objects.get(pk=response.data['data']['id'])
        self.assertEqual((booking.provider_account_id, booking.provider_business_cycle, booking.status),
                         (local['provider'].pk, local['provider'].business_cycle, 'PENDING'))
        return booking

    def confirm(self, local, booking):
        key = f"pilot42-confirm-{local['store']}"
        data = self.success(local['client'].post(f'{LIST_URL}{booking.pk}/confirm/', {'decision_key': key}, format='json'))
        booking.refresh_from_db()
        self.assertEqual((data['status'], booking.status), ('CONFIRMED', 'CONFIRMED'))
        self.assertLess(booking.confirmed_at, booking.confirmation_deadline)
        log = ReservationStatusLog.objects.get(reservation=booking, action='CONFIRM')
        self.assertEqual((log.operator_account_id, log.from_status, log.to_status),
                         (local['provider'].pk, 'PENDING', 'CONFIRMED'))
        clock = ReservationClockReceipt.objects.get(reservation=booking, decision_key=key)
        self.assertEqual((clock.actor_account_id, clock.action, clock.state, clock.deadline),
                         (local['provider'].pk, 'CONFIRM', 'BEFORE', booking.confirmation_deadline))
        self.assertLess(clock.upper_at, clock.deadline)
        emit('reservation', store=local['store'], account=local['provider'].pk, cycle=booking.provider_business_cycle,
             reservation=booking.pk, request=key, status=booking.status, confirmed_at=booking.confirmed_at,
             deadline=booking.confirmation_deadline, confirm_log=log.pk, clock_receipt=clock.pk,
             clock_state=clock.state, upper_at=clock.upper_at)

    def test_same_grab_request_succeeds_after_current_rule_readmission(self):
        key = 'pilot42-grab-after-rule-change'
        with store_context(self.b):
            neighbour = self.prepare_store(self.b, 'xa.esports.club')
            neighbour_order, neighbour_round = self.offer(neighbour, 'reentry-rule-xa')
            self.grab(neighbour, neighbour_order, neighbour_round, key)

        with store_context(self.a):
            old_intake = self.start_reentry('sl.esports.club')
            self.assertEqual(self.account.pk, neighbour['provider'].pk)
            _, old_exam = self.record_pair('before-rule-change', reentry=old_intake)
            previous = self.rule
            self.rule = previous.position.rules.create(
                version=2, title=previous.title, accepting=True, validity_days=7, operator=previous.operator,
                training_standard='当前培训要求', assessment_standard='当前考核要求',
            )
            current = self.submit_reentry('current-rule-intake')
            self.assertEqual((current['id'], current['business_cycle'], current['revision'], current['position_version']),
                             (old_intake['id'], self.account.business_cycle, old_intake['revision'] + 1, 2))
            profile = EscortProfile.objects.get(account=self.account)
            self.wechat_callback('bind_wechat', profile)
            local = self.prepare_order_context(self.a, 'sl.esports.club')
            order, round_ = self.offer(local, 'reentry-rule-sl')
            url = f'/api/orders/orders/{order.pk}/grab/'
            request = {'client_request_id': key}

            def denied_without_receipt(message):
                result = self.owner.post(url, request, format='json')
                self.assertEqual((result.status_code, result.data.get('msg')), (400, message))
                self.assertFalse(OrderGrabReceiptProbe.objects.filter(round=round_).exists())
                self.assertFalse(OrderGrabSingleAdmission.objects.filter(round=round_).exists())
                order.refresh_from_db()
                self.assertEqual((order.status, order.provider_account_id), ('PENDING', None))
                emit('grab-denied', store=self.a.slug, account=self.account.pk, cycle=self.account.business_cycle,
                     order=order.pk, round=round_.pk, request=key, http=result.status_code, reason=message,
                     receipts=0, candidates=0)

            denied_without_receipt('首次接单前请从本人微信获取头像')
            self.wechat_callback('sync_avatar', profile)
            self.assertEqual(self.client.post(self.admit, self.admission_body(current, old_exam['id']),
                                              format='json').status_code, 409)
            denied_without_receipt(MISSING_CURRENT_ADMISSION)
            _, exam = self.record_pair('current-rule-exam', reentry=current)
            denied_without_receipt(MISSING_CURRENT_ADMISSION)
            admission = self.accepted(self.client.post(self.admit, self.admission_body(current, exam['id']), format='json'))
            self.assertEqual((admission['account_id'], admission['business_cycle'], admission['assessment_result_id']),
                             (self.account.pk, self.account.business_cycle, exam['id']))
            self.success(self.owner.post('/api/users/escorts/status/', {'status': 'AVAILABLE'}, format='json'))
            self.grab(local, order, round_, key)
            self.assertTrue(RecruitmentResult.objects.filter(pk=old_exam['id'], position_rule=previous, passed=True).exists())
            self.assertTrue(RecruitmentAdmission.objects.filter(pk=self.first_receipt['admission_id'],
                assessment_result_id=self.original_results[1]['id']).exists())

        with store_context(self.b):
            self.assertEqual(OrderGrabSingleAdmission.objects.filter(round=neighbour_round,
                account=neighbour['provider'], receipt__request_key=key, status='ACTIVE').count(), 1)

    def test_grab_waits_for_current_admission_application_link_to_be_restored(self):
        key = 'pilot42-grab-affiliation'
        with store_context(self.b):
            self.host = 'xa.esports.club'
            self.client = APIClient(HTTP_HOST=self.host)
            ReentryFixtures.setUp(self)
            legacy = self.submit(deposit_mode='EARNINGS')
            self.authenticate_admin()
            self.success(self.client.post(f'/api/admin/provider-registrations/{legacy.pk}/approve/', {
                'revision': legacy.revision, 'level_id': self.level.pk, 'identity_confirmed': True,
                'deposit_confirmed': False, 'deposit_paid': 0,
            }, format='json'))
            legacy.refresh_from_db()
            self.account = legacy.account
            self.assertIsNone(legacy.recruitment_rule_id)
            self.assertFalse(RecruitmentAdmission.objects.filter(account=self.account).exists())
            self.owner = APIClient(HTTP_HOST=self.host,
                                   HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.account)[0])
            profile = EscortProfile.objects.get(account=self.account)
            self.wechat_callback('bind_wechat', profile)
            self.wechat_callback('sync_avatar', profile)
            self.success(self.owner.post('/api/users/escorts/status/', {'status': 'AVAILABLE'}, format='json'))
            neighbour = self.prepare_order_context(self.b, self.host)
            neighbour_order, neighbour_round = self.offer(neighbour, 'legacy-affiliation-xa')
            self.grab(neighbour, neighbour_order, neighbour_round, key)

        with store_context(self.a):
            local = self.prepare_store(self.a, 'sl.esports.club')
            order, round_ = self.offer(local, 'recruited-affiliation-sl')
            original = ProviderRegistration.objects.filter(pk=self.original.pk, account=self.account)
            admissions = RecruitmentAdmission.objects.filter(account=self.account).order_by('business_cycle')
            evidence = list(admissions.values_list('pk', 'business_cycle', 'assessment_result_id'))
            self.assertEqual(len(evidence), 2)
            self.assertEqual(evidence[-1][1], self.account.business_cycle)
            self.assertTrue(RecruitmentResult.objects.filter(pk=evidence[0][2], passed=True).exists())
            self.assertEqual(original.update(account=None), 1)

            response = self.owner.post(f'/api/orders/orders/{order.pk}/grab/', {'client_request_id': key}, format='json')
            self.assertEqual((response.status_code, response.data.get('msg')), (400, MISSING_CURRENT_ADMISSION))
            self.assertFalse(OrderGrabReceiptProbe.objects.filter(round=round_).exists())
            self.assertFalse(OrderGrabSingleAdmission.objects.filter(round=round_).exists())
            order.refresh_from_db()
            self.assertEqual((order.status, order.provider_account_id), ('PENDING', None))
            emit('grab-affiliation-denied', store=self.a.slug, account=self.account.pk, cycle=self.account.business_cycle,
                 order=order.pk, round=round_.pk, request=key, http=response.status_code, reason=response.data['msg'],
                 receipts=0, candidates=0)

            self.assertEqual(ProviderRegistration.objects.filter(pk=self.original.pk, account__isnull=True)
                             .update(account=self.account), 1)
            self.grab(local, order, round_, key)
            self.assertEqual(OrderGrabReceiptProbe.objects.filter(round=round_).count(), 1)
            self.assertEqual(OrderGrabSingleAdmission.objects.filter(round=round_).count(), 1)
            self.assertEqual(list(admissions.values_list('pk', 'business_cycle', 'assessment_result_id')), evidence)

        with store_context(self.b):
            self.assertEqual(OrderGrabSingleAdmission.objects.filter(round=neighbour_round,
                account=neighbour['provider'], receipt__request_key=key, status='ACTIVE').count(), 1)

    def test_same_readmitted_provider_enters_then_loses_access_only_in_own_store(self):
        with store_context(self.a):
            local = self.prepare_store(self.a, 'sl.esports.club')
        with store_context(self.b):
            neighbour = self.prepare_store(self.b, 'xa.esports.club')
        self.assertEqual(local['provider'].pk, neighbour['provider'].pk)
        with store_context(self.a):
            session = local['client']._credentials['HTTP_AUTHORIZATION']
            self.grab(local, *self.offer(local, 'sl'), 'pilot42-grab-shenglang')
            self.confirm(local, self.invite(local, 1))
            pending = self.invite(local, 2)
            next_order, next_round = self.offer(local, 'sl-after-ban')
            receipt = self.success(local['admin'].post(f"/api/admin/escorts/{local['profile'].pk}/ban/",
                {'reason': '隔离验收本店陪玩封禁'}, format='json'))
            ban = AccountBan.objects.get(account=local['provider'], status='ACTIVE')
            self.assertEqual(ban.pk, receipt['id'])
            self.assertEqual(ban.operator_account_id, local['admin_actor'])
            self.assertLess(ban.banned_at, min(next_round.deadline, pending.confirmation_deadline))
            self.assertTrue(local['client']._credentials['HTTP_AUTHORIZATION'] == session)
            grab = local['client'].post(f'/api/orders/orders/{next_order.pk}/grab/',
                {'client_request_id': 'pilot42-grab-after-ban'}, format='json')
            confirm = local['client'].post(f'{LIST_URL}{pending.pk}/confirm/',
                {'decision_key': 'pilot42-confirm-after-ban'}, format='json')
            self.assertEqual((grab.status_code, confirm.status_code), (401, 401))
            self.assertFalse(OrderGrabReceiptProbe.objects.filter(round=next_round, actor=local['provider']).exists())
            self.assertFalse(OrderGrabSingleAdmission.objects.filter(round=next_round).exists())
            pending.refresh_from_db()
            self.assertEqual((pending.status, pending.confirmed_at), ('PENDING', None))
            self.assertFalse(ReservationStatusLog.objects.filter(reservation=pending, action='CONFIRM').exists())
            self.assertFalse(ReservationClockReceipt.objects.filter(reservation=pending, action='CONFIRM').exists())
            emit('ban', store=local['store'], account=local['provider'].pk, ban=ban.pk, new_order=next_order.pk,
                 new_round=next_round.pk, new_candidates=0, grab_http=grab.status_code, reservation=pending.pk,
                 reservation_status=pending.status, confirm_http=confirm.status_code, confirm_logs=0,
                 banned_at=ban.banned_at, operator=ban.operator_account_id, same_session=True,
                 grab_request='pilot42-grab-after-ban', confirm_request='pilot42-confirm-after-ban',
                 grab_receipts=0, confirm_clock_receipts=0, reservation_deadline=pending.confirmation_deadline)
        with store_context(self.b):
            self.assertFalse(AccountBan.objects.filter(account=neighbour['provider']).exists())
            self.grab(neighbour, *self.offer(neighbour, 'xa'), 'pilot42-grab-xinan')
            self.confirm(neighbour, self.invite(neighbour, 1))
