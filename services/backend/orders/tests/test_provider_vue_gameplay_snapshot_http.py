from common.fronted_test_support import fronted_root
"""The real order's frozen gameplay is visible before and after acceptance."""
import json
import shutil
import subprocess
import time
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.test import LiveServerTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from orders.models import Gameplay
from orders.tests.factories import make_console_user, make_provider, make_service, make_user, make_wallet


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
                   CELERY_TASK_ALWAYS_EAGER=False, GRAB_POOL_ENTRY_SNAPSHOT_ENABLED=True,
                   GRAB_SINGLE_WINDOW_ENABLED=True, GRAB_DB_CLOCK_TRUSTED_FOR_TESTS_ONLY=True,
                   PRESTART_SCOPE_SNAPSHOT_ENABLED=True, REFUND_DEPOSIT_DEFICIT_ENFORCE_ENABLED=True)
class ProviderVueGameplaySnapshotHTTPTest(LiveServerTestCase):
    def setUp(self):
        from console.grab_config import save_grab_window
        from console.capacity_config import save_capacity
        from engagement.services import config as membership_config
        from orders.grab_config import current_rules
        from orders.capacity import current_capacity_rules
        from wallet.models import SystemConfig
        membership_config()
        save_grab_window(1, current_rules()['version'], lambda *args: None)
        save_capacity(3, current_capacity_rules()['version'], lambda *args: None)
        for tier in ('BLACK', 'GOLD', 'SILVER', 'BRONZE', 'NONE'):
            SystemConfig.objects.update_or_create(key='provider_pass_delay_seconds_' + tier, defaults={'value': '0'})
        self.enterContext(patch('club_accounts.provider_lifecycle.lock_provider_operations'))

    def test_public_pool_and_assigned_order_keep_real_draw_and_rules(self):
        root = fronted_root('provider')
        if not root or not shutil.which('node'):
            self.skipTest('Requires the current React source and Node')
        boss = make_user()
        provider = make_provider(deposit_mode='EARNINGS', pass_tier='BLACK', pass_expires_at=timezone.now()+timedelta(days=7))
        staff = make_console_user(['order:view','service:view','service:edit'])
        accounts = [get_or_create_account_for_legacy_user(user) for user in (boss,provider,staff)]
        accounts[1].openid = 'vue-gameplay-provider'; accounts[1].is_openid_bound = True
        accounts[1].save(update_fields=['openid', 'is_openid_bound'])
        provider.escort_profile.account = accounts[1]
        provider.escort_profile.wechat_avatar_verified_at = timezone.now()
        provider.escort_profile.save(update_fields=['account', 'wechat_avatar_verified_at'])
        staff.admin_membership.account = accounts[2]; staff.admin_membership.save(update_fields=['account'])
        make_wallet(boss,balance=50000)
        from engagement.models import PointFundingLot
        PointFundingLot.objects.create(account=accounts[0], source_key='vue-gameplay-principal',
            kind=PointFundingLot.Kind.PREPAID, remaining=50000)
        game = Gameplay.objects.create(name='隔离转盘玩法',code='qa-vue-gameplay',kind='ROULETTE',rules='隔离原始规则')
        service = make_service(name='隔离转盘套餐',price=10000,gameplay=game,platform='MOBILE',security_level='CONFIDENTIAL',
            roulette_pool=[{'name':'隔离目标甲','description':'完成甲目标','weight':1}, {'name':'隔离目标乙','description':'完成乙目标','weight':1}])
        provider.escort_profile.service_items.add(service)
        clients=[APIClient() for _ in accounts]
        for client,account in zip(clients,accounts): client.credentials(HTTP_AUTHORIZATION='Bearer '+issue_account_tokens(account)[0])
        def ok(response):
            self.assertEqual(response.data['code'],0,response.data)
            return response.data['data']
        order=ok(clients[0].post('/api/orders/create/',{'service_id':service.pk,'dispatch_route':'PUBLIC',
            'dispatch_mode':'AUTO_GRAB','client_request_id':'vue-gameplay-snapshot'},format='json'))
        self.assertIn(order['roulette_result']['name'], ('隔离目标甲','隔离目标乙'))
        fulfillment=order['fulfillment']; rules=order['gameplay_snapshot']['rules']
        self.assertIn(order['roulette_result']['name'],fulfillment); self.assertEqual(rules,'隔离原始规则')
        pool=ok(clients[1].get('/api/orders/orders/',{'status':'pending'}))
        pool_order=next(row for row in pool if row['id']==order['id'])
        self.assertEqual((pool_order['fulfillment'],pool_order['gameplay_snapshot']['rules']),(fulfillment,rules))
        repo=Path(settings.BASE_DIR).parent.parent
        def browser(row,mode,account=None):
            account = account or accounts[1]
            run=subprocess.run(['node',str(repo/'scripts/scenarios/provider-vue-gameplay-snapshot-375.cjs')],
                input=json.dumps({'root':root,'base':self.live_server_url,'orderId':row['id'],'orderNo':row['order_no'],
                    'token':issue_account_tokens(account)[0],'id':account.pk,'fulfillment':fulfillment if mode!='empty' else '',
                    'rules':rules if mode!='empty' else '', 'pool':mode=='pool'}),text=True,encoding='utf-8',capture_output=True,timeout=40,cwd=repo)
            self.assertEqual(run.returncode,0,run.stdout+run.stderr)
        browser(order,'pool')
        ok(clients[1].post(f"/api/orders/orders/{order['id']}/grab/",{},format='json'))
        time.sleep(1.05)
        from orders.grab_single_flow import resolve
        self.assertEqual(resolve(order['id']), 'ASSIGNED')
        changed=clients[2].patch(f'/api/admin/service-items/{service.pk}/',{'rules':'隔离已修改规则'},format='json')
        self.assertEqual(changed.status_code,200,changed.data)
        for client,path in ((clients[0],f"/api/orders/orders/{order['id']}/"),
                            (clients[1],f"/api/orders/orders/{order['id']}/"),
                            (clients[2],f"/api/admin/orders/{order['id']}/")):
            detail=ok(client.get(path))
            self.assertEqual(detail['gameplay_snapshot']['rules'],rules)
            self.assertEqual(detail['roulette_result'],order['roulette_result'])
        browser(order,'assigned')
        plain=make_service(name='隔离普通服务',price=10000)
        fresh=make_provider(deposit_mode='EARNINGS')
        fresh_account=get_or_create_account_for_legacy_user(fresh)
        fresh.escort_profile.account=fresh_account
        fresh.escort_profile.service_items.add(plain)
        fresh.escort_profile.save(update_fields=['account'])
        ordinary=ok(clients[0].post('/api/orders/create/',{'service_id':plain.pk,'provider_id':fresh_account.pk,
            'client_request_id':'vue-empty-gameplay'},format='json'))
        self.assertFalse(ordinary['gameplay_snapshot'])
        browser(ordinary,'empty',fresh_account)
