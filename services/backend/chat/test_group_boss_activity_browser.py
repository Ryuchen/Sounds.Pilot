"""Read the real self-owned group API from the boss web build in Chromium."""

import json
import os
import subprocess
from pathlib import Path
from unittest import skipUnless

from django.conf import settings
from django.db import connections
from django.test import LiveServerTestCase, override_settings

from club_accounts.license_quota import rejoin_if_retired
from club_accounts.models import ClubAccount
from club_accounts.tokens import issue_account_tokens
from engagement.retirement import preview_retirement, retire
from site_messages.models import Message
from stores.context import current_store, resolve_store, store_context
from stores.models import Store

from .group_models import StoreUserGroup
from .store_user_groups import add_group_member, remove_group_member, stage_activity_campaign
from .test_group_campaign_delivery import make_activity
from .test_store_user_groups import make_member, make_staff


@skipUnless(settings.SETTINGS_MODULE == 'config.test_settings' and os.environ.get('PILOT_GROUP_BOSS_BROWSER') == '1',
            'requires the opted-in two-store SQLite and boss browser build')
@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
                   STORE_HOST_BINDINGS={**settings.STORE_HOST_BINDINGS,
                                        'sl.pilot.localhost': 'shenglang', 'xa.pilot.localhost': 'xinan'})
class GroupBossActivityBrowserTests(LiveServerTestCase):
    databases = {'default', 'store_b'}
    host = '127.0.0.1'

    def session(self, account):
        token, refresh = issue_account_tokens(account)
        return {'token': token, 'refresh': refresh,
                'sessionId': f'{current_store().slug}-{account.pk}-{account.business_cycle}',
                'user': {'id': account.pk, 'role': 'customer', 'username': account.username}}

    def join(self, actor, group, account, key):
        return add_group_member(actor, group, account, key).member

    def deliver(self, actor, group, key, title, *, pk=None):
        activity = make_activity(key, title, pk=pk)
        batch = stage_activity_campaign(actor, group, activity, key)
        message = batch.recipients.get().message
        self.assertIsNotNone(message)
        return message

    def run_browser(self, scenes):
        root = Path(settings.BASE_DIR).parent.parent
        index = root / 'fronted/boss/dist/index.html'
        self.assertTrue(index.is_file() and '/boss/assets/' in index.read_text(), 'build boss with PILOT_BASE_PATH=/boss/')
        result = subprocess.run(['node', str(root / 'scripts/scenarios/boss-group-activity-live.cjs')], cwd=root,
            input=json.dumps({'backend': self.live_server_url, 'scenes': scenes,
                              'evidence': os.environ.get('PILOT_GROUP_BOSS_BROWSER_EVIDENCE')}),
            text=True, capture_output=True, timeout=55)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        print(result.stdout.strip(), flush=True)

    def test_owner_view_on_two_storefronts_with_login_change_and_membership_updates(self):
        for alias in self.databases:
            connection = connections[alias]
            self.assertEqual(connection.vendor, 'sqlite')
            self.assertTrue(connection.creation.is_in_memory_db(connection.settings_dict['NAME']))
        first = resolve_store('shenglang')
        second = Store.objects.create(slug='xinan', name='兴安电竞', database_alias='store_b',
                                      status=Store.Status.ACTIVE, entity_prefix='XA')
        with store_context(first):
            actor, owner = make_staff(), make_member()
            left = StoreUserGroup.objects.create(pk=7103, name='声浪合成群', campaigns_enabled=True)
            paused = StoreUserGroup.objects.create(name='待停用的合成群', campaigns_enabled=True)
            original = self.join(actor, left, owner, 'join-before-exit')
            self.join(actor, paused, owner, 'join-before-pause')
            first_message = self.deliver(actor, left, 'first-activity', '声浪合成活动', pk=7203)
            self.deliver(actor, paused, 'pause-activity', '群停用前收到的活动')
            first_session = self.session(owner)
            outsider = ClubAccount.objects.create_account(username='browser-empty-boss', account_type='BOSS')
            outsider_session = self.session(outsider)

            returning = ClubAccount.objects.create_account(username='browser-returning-boss', account_type='BOSS')
            former_group = StoreUserGroup.objects.create(name='重入前的合成群', campaigns_enabled=True)
            self.join(actor, former_group, returning, 'join-before-retire')
            self.deliver(actor, former_group, 'previous-activity', '旧周期已收到的合成活动')
            preview = preview_retirement(returning, actor)
            retired = retire(returning, actor, '隔离浏览器退店重入', preview['confirmation_token'])
            returning_session = self.session(rejoin_if_retired(retired))

        desktop = {'width': 1366, 'height': 1024}
        mobile = {'width': 390, 'height': 844}
        a = {'host': 'sl.pilot.localhost', 'viewport': desktop, 'session': first_session}

        with store_context(second):
            second_actor, second_owner = make_staff(), make_member()
            group = StoreUserGroup.objects.create(pk=7103, name='兴安合成群', campaigns_enabled=True)
            self.join(second_actor, group, second_owner, 'join-before-exit')
            second_message = self.deliver(second_actor, group, 'first-activity', '兴安合成活动', pk=7203)
            self.assertEqual(second_message.pk, first_message.pk)
            b = {'host': 'xa.pilot.localhost', 'viewport': mobile, 'session': self.session(second_owner)}

        self.run_browser([
            {**a, 'groups': ['待停用的合成群', '声浪合成群'], 'activities': ['群停用前收到的活动', '声浪合成活动'],
             'switchTo': outsider_session, 'hidden': ['兴安合成活动', '旧周期已收到的合成活动'], 'screenshot': 'groups-desktop'},
            {**b, 'groups': ['兴安合成群'], 'activities': ['兴安合成活动'], 'wrongToken': first_session['token'],
             'hidden': ['声浪合成群', '声浪合成活动'], 'screenshot': 'groups-mobile'},
        ])

        with store_context(first):
            remove_group_member(actor, left, original, 'exit-group-in-browser')
            StoreUserGroup.objects.filter(pk=paused.pk).update(campaigns_enabled=False)
            forbidden = ClubAccount.objects.create_account(username='browser-read-disabled-boss', account_type='BOSS',
                                                           can_view=False)
            forbidden_session = self.session(forbidden)
            paging = ClubAccount.objects.create_account(username='browser-group-pages', account_type='BOSS')
            group_names = [f'合成分页群 {number:02d}' for number in range(21, 0, -1)]
            for name in reversed(group_names):
                page_group = StoreUserGroup.objects.create(name=name, campaigns_enabled=True)
                self.join(actor, page_group, paging, f'join-page-{page_group.pk}')
            paging_session = self.session(paging)
        Store.objects.filter(pk=second.pk).update(status=Store.Status.DISABLED)
        self.run_browser([
            {**a, 'groups': [], 'activities': ['群停用前收到的活动', '声浪合成活动'],
             'hidden': ['待停用的合成群', '声浪合成群'], 'screenshot': 'groups-after-exit'},
            {**a, 'session': returning_session, 'groups': [], 'activities': ['旧周期已收到的合成活动'],
             'previous': 1, 'hidden': ['重入前的合成群'], 'screenshot': 'group-history'},
            {**a, 'session': forbidden_session, 'forbidden': True, 'screenshot': 'group-pending-check'},
            {**a, 'session': paging_session, 'groups': group_names[:20], 'activities': [], 'nextGroups': group_names[20:]},
            {**b, 'disabled': True},
        ])
        for store in (first, second):
            with store_context(store):
                self.assertFalse(Message.objects.filter(is_read=True).exists())
