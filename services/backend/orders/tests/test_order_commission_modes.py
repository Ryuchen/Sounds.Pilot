"""Whole-order fixed commissions: configuration, official purchase and snapshots."""

from datetime import timedelta

from django.db.models import Sum
from django.utils import timezone
from django.test import override_settings
from rest_framework.test import APIClient, APITestCase

from club_accounts.services import get_or_create_account_for_legacy_user, link_legacy_relations
from club_accounts.tokens import issue_account_tokens
from console.serializers import AdminServiceItemSerializer
from engagement.models import ClubOperationConfig, PointFundingLot
from engagement.services import config as membership_config
from orders.commission import FIXED_KEY, TYPE_KEY, fixed_specs, global_config, quote, resolve
from orders.models import GameCategory, Order
from orders.pricing import club_provider_specs
from orders.settlement import build_provider_shares
from orders.tests.factories import (make_user, make_superuser, make_provider, make_service,
    make_wallet, make_promotion, make_boss_type, make_escort_level)
from users.models import EscortProfile, ProviderQualification
from wallet.models import COMMISSION_RATE_KEY, SystemConfig, Transaction


class OrderCommissionModeTest(APITestCase):
    def setUp(self):
        membership_config()
        self.admin = make_superuser()
        self.boss = make_user()
        self.providers = [make_provider(deposit_mode='EARNINGS') for _ in range(3)]
        for user in [self.admin,self.boss,*self.providers]:
            account = get_or_create_account_for_legacy_user(user)
            link_legacy_relations(user,account)
        self.boss_account = get_or_create_account_for_legacy_user(self.boss)
        self.wallet = make_wallet(self.boss,1000000)
        self.wallet.account = self.boss_account
        self.wallet.save(update_fields=['account'])
        ClubOperationConfig.objects.get_or_create(pk=1)
        PointFundingLot.objects.create(account=self.boss_account, source_key='commission-mode-prepaid',
            kind=PointFundingLot.Kind.PREPAID, remaining=1000000)
        self.game = GameCategory.objects.create(name='真实档位服务测试')
        self.service = make_service(price=5000,billing_provider_count=2,fulfillment_provider_count=2,
            game_category=self.game,provider_kind='GUARD',provider_grade='MASTER',
            platform='PC',security_level='CONFIDENTIAL',commission_policy='REGULAR')
        for user in self.providers:
            profile = EscortProfile.objects.get(user=user)
            profile.account = get_or_create_account_for_legacy_user(user)
            profile.level = make_escort_level(commission_rate=15)
            profile.save(update_fields=['account','level'])
            profile.service_items.add(self.service)
            ProviderQualification.objects.create(
                profile=profile,game_category=self.game,provider_kind='GUARD',platform='PC',security_level='CONFIDENTIAL',grade='LEGEND')
        self.client.force_authenticate(self.admin)

    def configure(self,mode='FIXED',fixed=1001,rate=None,enabled=True):
        data = {'commission_override':enabled,'commission_type':mode,'commission_fixed':fixed}
        if rate is not None: data['commission_rate'] = rate
        serializer = AdminServiceItemSerializer(self.service,data=data,partial=True)
        self.assertTrue(serializer.is_valid(),serializer.errors)
        self.service = serializer.save()

    def dispatch(self,**extra):
        payload = {'service_id':self.service.pk,
            'provider_ids':[get_or_create_account_for_legacy_user(user).pk for user in self.providers[:2]],
            'client_request_id':f'isolated-order-{Order.objects.count()}'}
        payload.update(extra)
        response = self.boss_client().post('/api/orders/create/',payload,format='json')
        self.assertEqual(response.data['code'],0,response.data)
        return Order.objects.get(pk=response.data['data']['id'])

    def boss_client(self):
        client = APIClient()
        token, _ = issue_account_tokens(self.boss_account)
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + token)
        return client

    def test_scoped_fixed_once_odd_shares_quote_inviter_and_multiple_units(self):
        self.configure()
        inviter = make_user()
        self.boss_account.inviter = get_or_create_account_for_legacy_user(inviter)
        self.boss_account.inviter_commission_rate = 50
        self.boss_account.save(update_fields=['inviter','inviter_commission_rate'])
        data = self.client.get('/api/admin/orders/dispatch-quote/',{
            'customer_id':self.boss_account.pk,'service_id':self.service.pk,'game_rounds':3}).data['data']
        self.assertEqual((data['amount'],data['commission_type'],data['commission_fixed_total']),(30000,'FIXED',1001))
        self.assertEqual(data['commission_fixed_shares'],[501,500])
        self.assertEqual([row['provider_income'] for row in data['provider_shares']],[14499,14500])
        order = self.dispatch(game_rounds=3)
        self.assertEqual((order.commission_type,order.commission_fixed,order.provider_income,order.inviter_commission,order.shop_income),('FIXED',1001,28999,500,501))
        self.assertEqual(list(order.providers.order_by('pk').values_list('commission_fixed',flat=True)),[501,500])

    def test_fixed_zero_overrides_scope_and_percent_explicit_uses_custom_rate(self):
        self.configure(fixed=0)
        self.assertEqual(quote(self.service,10002)['commission_fixed_total'],0)
        self.assertEqual([s['commission_fixed'] for s in club_provider_specs(self.service,[None,None],10002)],[0,0])
        self.configure(mode='PERCENT',rate=17)
        order = self.dispatch()
        self.assertEqual(list(order.providers.values_list('commission_rate',flat=True)),[17,17])
        self.assertEqual(order.provider_income,8300)
        self.assertTrue(order.commission_override)

    def test_off_preserves_automatic_and_global_fixed_cannot_change_qualified_service(self):
        self.configure(fixed=1001)
        serializer = AdminServiceItemSerializer(self.service,data={'commission_override':False},partial=True)
        self.assertTrue(serializer.is_valid(),serializer.errors);self.service=serializer.save()
        SystemConfig.objects.create(key=TYPE_KEY,value='FIXED')
        SystemConfig.objects.create(key=FIXED_KEY,value='9')
        plan = quote(self.service,10002)
        self.assertEqual((plan['commission_type'],plan['commission_rate'],plan['commission_fixed_total']),('PERCENT',25,None))
        self.assertTrue(plan['commission_locked'])
        self.assertEqual(self.service.commission_fixed,1001)
        self.assertEqual(self.dispatch().provider_income,7500)

    def test_dispatch_rejects_every_per_order_override_without_money_movement(self):
        before = list(Transaction.objects.values_list('pk', 'amount'))
        count = Order.objects.count()
        base = {'customer_id': self.boss_account.pk, 'service_id': self.service.pk,
                'escort_mode': 'DOUBLE', 'providers': [
                    {'provider_id': get_or_create_account_for_legacy_user(user).pk} for user in self.providers[:2]]}
        for extra in (
            {'commission_type': 'FIXED', 'commission_fixed': 7},
            {'commission_type': 'PERCENT', 'commission_rate': 10},
            {'commission_type': 'AUTO', 'commission_rate': 0},
            {'commission_fixed_total': 0},
            {'providers': [{'provider_id': self.providers[0].pk, 'commission_rate': 10},
                           {'provider_id': self.providers[1].pk}]},
            {'providers': [{'provider_id': self.providers[0].pk, 'commission_type': 'FIXED', 'commission_fixed': 0},
                           {'provider_id': self.providers[1].pk}]},
        ):
            with self.subTest(extra=extra):
                response = self.client.post('/api/admin/orders/dispatch/', {**base, **extra}, format='json')
                self.assertEqual(response.status_code, 400, response.data)
                self.assertIn('不允许修改单笔订单抽成', response.data['msg'])
        self.assertEqual(Order.objects.count(), count)
        self.assertEqual(list(Transaction.objects.values_list('pk', 'amount')), before)

    def test_quotes_reject_per_order_override_and_allow_automatic(self):
        for path, params in (
            ('/api/admin/orders/dispatch-quote/', {'customer_id': self.boss_account.pk, 'service_id': self.service.pk}),
            ('/api/admin/orders/suggest-commission/', {'service_id': self.service.pk, 'provider_id': self.providers[0].pk}),
        ):
            for override in ({'commission_type': 'FIXED', 'commission_fixed': 7},
                             {'commission_type': 'AUTO', 'commission_rate': 0}):
                with self.subTest(path=path, override=override):
                    response = self.client.get(path, {**params, **override})
                    self.assertEqual(response.status_code, 400, response.data)
            self.assertEqual(self.client.get(path, {**params, 'commission_type': 'AUTO'}).data['code'], 0)

    def test_global_fixed_ordinary_precedes_level_but_keeps_legacy_report_percent(self):
        plain = make_service(commission_policy='FUN')
        SystemConfig.objects.update_or_create(key=COMMISSION_RATE_KEY,defaults={'value':'31'})
        response = self.client.put('/api/admin/config/commission',{'commission_type':'FIXED','commission_fixed':37},format='json')
        self.assertEqual(response.data['code'],0,response.data)
        self.assertEqual(global_config(),{'commission_type':'FIXED','commission_fixed':37,'commission_rate':31})
        self.assertEqual(resolve(plain,10000,profile=self.providers[0].escort_profile)['commission_fixed'],37)
        from wallet.models import get_commission_rate
        self.assertEqual(get_commission_rate(),31)

    def test_promotion_fixed_overrides_service_and_old_percent_keeps_old_scope(self):
        self.configure(fixed=1001)
        promo = make_promotion(commission_type='FIXED',commission_fixed=13)
        self.assertEqual(resolve(self.service,10002,promotion=promo)['commission_fixed'],13)
        promo.commission_type='PERCENT';promo.commission_rate=3
        self.service.commission_override=False
        self.assertEqual(resolve(self.service,10002,promotion=promo)['commission_rate'],25)

    def test_discounted_paid_cap_and_single_raw_total_never_overdraws_a_slot(self):
        self.configure(fixed=999999)
        self.boss_account.boss_type=make_boss_type(discount_rate=50)
        self.boss_account.save(update_fields=['boss_type'])
        order = self.dispatch()
        self.assertEqual((order.amount,order.commission_fixed,order.provider_income),(5000,5000,0))
        self.assertEqual(list(order.providers.order_by('pk').values_list('commission_fixed',flat=True)),[2500,2500])
        for amount,total,expected in ((1,1,[1,0]),(3,1,[1,0]),(3,2,[1,1]),(0,0,[0,0])):
            shares=build_provider_shares(amount,fixed_specs(amount,2,total))
            self.assertEqual([s.commission_fixed for s in shares],expected)
            self.assertEqual(sum(s.provider_income+s.commission_fixed for s in shares),amount)

    def test_pending_fixed_and_custom_percent_survive_settings_change_and_assignment(self):
        self.service.billing_provider_count=1;self.service.fulfillment_provider_count=1;self.service.save(update_fields=['billing_provider_count','fulfillment_provider_count'])
        provider_account = get_or_create_account_for_legacy_user(self.providers[0])
        for mode,fixed,rate,expected in [('FIXED',101,None,4899),('PERCENT',0,13,4350)]:
            with self.subTest(mode=mode):
                self.configure(mode=mode,fixed=fixed,rate=rate)
                response=self.boss_client().post('/api/orders/create/',{'service_id':self.service.pk,'game_rounds':1,
                    'provider_id':provider_account.pk,'client_request_id':f'pending-{mode}'},format='json')
                self.assertEqual(response.data['code'],0,response.data)
                order=Order.objects.get(pk=response.data['data']['id'])
                self.assertEqual(order.providers.get().provider_income, expected)
                self.service.commission_fixed=4000;self.service.commission_rate=99;self.service.save()
                SystemConfig.objects.update_or_create(key=TYPE_KEY,defaults={'value':'FIXED'})
                SystemConfig.objects.update_or_create(key=FIXED_KEY,defaults={'value':'4000'})
                order.refresh_from_db();self.assertEqual(order.providers.get().provider_income,expected)
                Order.objects.filter(pk=order.pk).update(status='COMPLETED')
                EscortProfile.objects.filter(user=self.providers[0]).update(status='AVAILABLE')

    def test_old_order_never_adopts_new_global_fixed(self):
        plain=make_service(commission_policy='REGULAR')
        order=Order.objects.create(customer=self.boss,customer_account=self.boss_account,service=plain,amount=10000,commission_rate=20)
        SystemConfig.objects.create(key=TYPE_KEY,value='FIXED')
        SystemConfig.objects.create(key=FIXED_KEY,value='9999')
        profile=EscortProfile.objects.select_related('level').get(user=self.providers[0])
        self.assertEqual(club_provider_specs(order,[profile],10000),[{'commission_type':'PERCENT','commission_rate':15}])

    def test_experience_and_companion_auto_unchanged_until_explicit_service_opt_in(self):
        for fields,old_type,old_value in [({'commission_policy':'EXPERIENCE'},'FIXED',300),
                ({'commission_policy':'COMPANION'},'PERCENT',20),({'experience_kind':'NEW_VALUE'},'PERCENT',0)]:
            service=make_service(**fields)
            original=resolve(service,5000)
            self.assertEqual((original['commission_type'],original['commission_fixed'] if old_type=='FIXED' else original['commission_rate']),(old_type,old_value))
            service.commission_override=True;service.commission_type='FIXED';service.commission_fixed=51
            self.assertEqual(resolve(service,5000)['commission_fixed'],51)
            service.commission_type='PERCENT';service.commission_rate=7
            self.assertEqual(resolve(service,5000)['commission_rate'],7)

    def test_invalid_configuration_and_fixed_request_rejected_before_wallet_write(self):
        for data in ({'commission_override':True,'commission_type':'PERCENT','commission_rate':None},
                     {'commission_override':True,'commission_type':'FIXED','commission_fixed':-1}):
            serializer=AdminServiceItemSerializer(self.service,data=data,partial=True)
            self.assertFalse(serializer.is_valid())
        before=list(Transaction.objects.values_list('pk','amount'))
        for fixed in (-1,1.5,True,'2.5',2147483648):
            response=self.client.post('/api/admin/orders/dispatch/',{
                'customer_id':self.boss_account.pk,'service_id':self.service.pk,'escort_mode':'DOUBLE',
                'commission_type':'FIXED','commission_fixed':fixed,
                'providers':[{'provider_id':user.pk} for user in self.providers[:2]]},format='json')
            self.assertEqual(response.data['code'],400,response.data)
        self.assertEqual(list(Transaction.objects.values_list('pk','amount')),before)

    def test_legacy_double_slot_fixed_is_no_longer_accepted(self):
        plain=make_service(price=5000,billing_provider_count=2,fulfillment_provider_count=2)
        self.service=plain
        response=self.client.post('/api/admin/orders/dispatch/', {'customer_id':self.boss_account.pk,
            'service_id':plain.pk,'escort_mode':'DOUBLE',
            'providers':[{'provider_id':self.providers[0].pk,'commission_type':'FIXED','commission_fixed':700},
                         {'provider_id':self.providers[1].pk,'commission_type':'FIXED','commission_fixed':900}]}, format='json')
        self.assertEqual(response.status_code, 400)


from orders.tests import test_reservation_api as reservations


class CommissionReservationTest(reservations.ReservationApiTestBase):
    def test_official_reservation_conversion_keeps_fixed_split_and_snapshot(self):
        reservations.prepare_reservation_payment(self.boss_account)
        self.service.commission_override=True
        self.service.commission_type='FIXED'
        self.service.commission_fixed=321
        self.service.save()
        reservation=self.create_reservation_via_api()
        self.client.force_authenticate(self.provider)
        result=self.client.post(f'/api/orders/reservations/{reservation.pk}/confirm/',{})
        self.assertEqual(result.data['code'],0,result.data)
        self.client.force_authenticate(self.boss)
        result=self.client.post(f'/api/orders/reservations/{reservation.pk}/convert/',{'client_request_id':'commission-reservation'})
        self.assertEqual(result.data['code'],0,result.data)
        order=Order.objects.get(pk=result.data['data']['order']['id'])
        self.assertEqual((order.commission_type,order.commission_fixed,order.provider_income,order.shop_income),('FIXED',321,1679,321))
        self.assertEqual((order.providers.get().commission_fixed,order.providers.get().provider_income),(321,1679))


from orders.tests import test_transferred_team_refunds as transferred


@override_settings(ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',LEGACY_FORCE_AUTH_COMPAT=False,
                   REQUIRE_ORDER_EVIDENCE_IMAGES=True, PRESTART_HANDOFF_ENABLED=True)
class CommissionSettlementTest(transferred.TransferredFixtures,APITestCase):
    def setUp(self):
        super().setUp()
        EscortProfile.objects.filter(user__in=[self.provider, self.other, self.new]).update(deposit_mode='EARNINGS')
        ClubOperationConfig.objects.get_or_create(pk=1)

    def test_official_dispatch_transfer_approval_and_refund_never_charge_fixed_twice(self):
        service=make_service(price=5000,billing_provider_count=2,fulfillment_provider_count=2,commission_override=True,
            commission_type='FIXED',commission_fixed=1001)
        data=self.ok(self.customer.post('/api/orders/create/',{
            'service_id':service.pk,
            'provider_ids':[self.provider_account.pk,self.other_account.pk],
            'client_request_id':'whole-fixed-official-dispatch'},format='json'))
        order=Order.objects.get(pk=data['id'])
        self.assertEqual((order.commission_fixed,order.provider_income,order.shop_income),(1001,8999,1001))
        Order.objects.filter(pk=order.pk).update(income_hold_hours=72)
        # 服务开始前改派合法承接原固定抽成份额，接替陪玩不重复计整单固定额。
        self.ok(self.transfer(order, commands=[{
            'old_provider_id': self.provider_account.pk, 'new_provider_id': self.new_account.pk,
            'split_type': 'PERCENT', 'split_value': 0, 'penalty_amount': 0}]))
        order.refresh_from_db()
        self.assertEqual(list(order.providers.order_by('pk').values_list('provider_income',flat=True)),[0,4500,4499])
        self.assertEqual(list(order.providers.order_by('pk').values_list('commission_fixed',flat=True)),[0,500,501])
        from orders.tests.test_release_flow import screenshot
        for user in (self.other, self.new):
            self.ok(self.client_for(self.accounts[user.pk]).post(
                f'/api/orders/orders/{order.pk}/start/', {'entry_image': screenshot()}, format='multipart'))
        for user in (self.other, self.new):
            self.ok(self.client_for(self.accounts[user.pk]).post(
                f'/api/orders/orders/{order.pk}/complete/',
                {'completion_image': screenshot()}, format='multipart'))
        order.refresh_from_db()
        from orders.services import required_report_providers
        required = required_report_providers(order)
        reports = list(order.provider_reports.filter(provider_id__in=required).order_by('pk'))
        self.assertEqual({row.provider_id for row in reports}, required)
        for report in reports:
            client = self.client_for(self.accounts[report.provider_id])
            for kind in ('ENTRY', 'COMPLETION', 'RESULT'):
                self.ok(client.post(f'/api/wallet/reports/{report.pk}/images/',
                    {'kind': kind, 'image': screenshot()}, format='multipart'))
            self.ok(client.post(f'/api/wallet/reports/{report.pk}/submit/', {}, format='json'))
        for report in reports:
            self.ok(self.admin.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json'))
        from engagement.confirmation import process_order
        from orders.tests.test_release_flow import settlement_time
        with settlement_time(timezone.now()+timedelta(hours=73)):
            process_order(order.pk)
        order.refresh_from_db()
        self.assertIsNotNone(order.settled_at)
        self.assertEqual(list(self.credits(order).values_list('amount',flat=True)),[4500,4499,1001])
        self.ok(self.pay_refund(order,2500))
        self.assertEqual(self.recovered(order),[1125,1125,250])
        self.ok(self.pay_refund(order))
        self.assertEqual(self.recovered(order),[4500,4499,1001])
        self.assertEqual(order.providers.aggregate(value=Sum('commission_fixed'))['value'],1001)
