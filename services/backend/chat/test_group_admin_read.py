from django.db import connections
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from club_accounts.license_quota import rejoin_if_retired
from club_accounts.models import ClubAccount
from engagement.retirement import preview_retirement, retire
from stores.context import store_context
from stores.models import Store

from .group_models import StoreUserGroup
from .test_group_admin_entry import ADMIN, GroupAuthorityCase, account_identity


GROUP_ID = 7103
MEMBERS = f'{ADMIN}{GROUP_ID}/members/'


class StoreGroupAdminReadTests(GroupAuthorityCase):
    databases = GroupAuthorityCase.databases | {'store_b'}

    def lookup_boss(self, client, boss):
        response = client.get(MEMBERS, {'account_no': boss.account_no})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response['Cache-Control'], 'private, no-store')
        identity = {'account_id': boss.pk, **account_identity(boss)}
        result = response.json()
        self.assertEqual(result, {'code': 0, 'data': identity})
        return result['data']

    def read_page(self, client, url, **params):
        response = client.get(url, params)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response['Cache-Control'], 'private, no-store')
        data = response.json()
        self.assertEqual(data['code'], 0)
        self.assertEqual(set(data['data']), {'list', 'total', 'page', 'page_size'})
        return data['data']

    def test_equal_ids_paginate_local_groups_and_members_without_writing(self):
        second = Store.objects.create(slug='xinan', name='合成兴安', database_alias='store_b',
                                      status=Store.Status.ACTIVE, initialized_at=timezone.now())
        operators = []
        for store, host in ((self.store, 'sl.esports.club'), (second, 'xa.esports.club')):
            superuser, employee, operator, boss, _ = self.staff_fixture(store, host)
            self.access(store, 'same-open')
            self.grant(superuser, employee, 'same-grant')
            with store_context(store):
                group = StoreUserGroup.objects.create(pk=GROUP_ID, name=f'{store.name}活动群')
                extra_group = StoreUserGroup.objects.create(pk=7104, name=f'{store.name}另一个群')
                other_boss = ClubAccount.objects.create_account(
                    pk=7108, username='group-admin-read-other-boss', account_type=ClubAccount.AccountType.BOSS,
                )
            member_rows = []
            for index, owner in enumerate((boss, other_boss), start=1):
                receipt = self.add_member(operator, group.pk, owner, f'join-{index}')
                member_rows.append({'member_id': receipt['member_id'], 'account_id': owner.pk,
                                    **account_identity(owner)})
            self.add_member(operator, extra_group.pk, boss, 'join-extra-group')
            operators.append(operator)

            with CaptureQueriesContext(connections[store.database_alias]) as captured:
                self.assertEqual(self.read_page(operator, ADMIN, page=1, page_size=1), {
                    'list': [{'id': extra_group.pk, 'name': extra_group.name}],
                    'total': 2, 'page': 1, 'page_size': 1,
                })
                self.assertEqual(self.read_page(operator, ADMIN, page=2, page_size=1), {
                    'list': [{'id': group.pk, 'name': group.name}],
                    'total': 2, 'page': 2, 'page_size': 1,
                })
                for page, member in enumerate(member_rows, start=1):
                    self.assertEqual(self.read_page(operator, MEMBERS, page=page, page_size=1), {
                        'list': [member], 'total': 2, 'page': page, 'page_size': 1,
                    })
                selected = operator.get(MEMBERS, {'account_id': boss.pk})
                self.assertEqual(selected.status_code, 200, selected.content)
                self.assertEqual(selected.json()['data'], member_rows[0])
                self.lookup_boss(operator, boss)

            self.assertTrue(any('LIMIT 1' in row['sql'] and 'chat_storeusergroupmember' in row['sql']
                                for row in captured.captured_queries))
            self.assertFalse(any(row['sql'].lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE', 'REPLACE'))
                                 for row in captured.captured_queries))

        with store_context(second):
            foreign_group = StoreUserGroup.objects.create(pk=7115, name='只属于兴安的群')
        self.assertEqual(operators[0].get(f'{ADMIN}{foreign_group.pk}/members/').status_code, 404)
        for url in (ADMIN, MEMBERS):
            self.assertEqual(operators[0].get(url, HTTP_HOST='xa.esports.club').status_code, 401)
            self.assertEqual(operators[0].get(url, {'store': 'xinan'}).status_code, 400)

    def test_current_group_grant_and_open_store_are_required_on_every_read(self):
        superuser, employee, operator, boss, boss_client = self.staff_fixture(self.store, 'sl.esports.club')
        self.access(self.store, 'open-store')
        with store_context(self.store):
            StoreUserGroup.objects.create(pk=GROUP_ID, name='授权核对群')

        for client in (superuser, operator, boss_client):
            for url in (ADMIN, MEMBERS):
                self.assertEqual(client.get(url).status_code, 403)

        self.grant(superuser, employee, 'grant-read')
        self.add_member(operator, GROUP_ID, boss, 'join-boss')
        self.assertEqual(self.read_page(operator, ADMIN)['total'], 1)
        self.assertEqual(self.read_page(operator, MEMBERS)['total'], 1)
        self.grant(superuser, employee, 'revoke-read', enabled=False)
        for url in (ADMIN, MEMBERS):
            self.assertEqual(operator.get(url).status_code, 403)

        self.grant(superuser, employee, 'grant-again')
        self.assertEqual(self.read_page(operator, MEMBERS)['total'], 1)
        self.access(self.store, 'pause-store', enabled=False)
        for url in (ADMIN, MEMBERS):
            self.assertEqual(operator.get(url).status_code, 403)

    def test_retirement_reentry_and_removal_preserve_current_admissions_only(self):
        superuser, employee, operator, boss, _ = self.staff_fixture(self.store, 'sl.esports.club')
        self.access(self.store, 'open-store')
        self.grant(superuser, employee, 'grant-read')
        with store_context(self.store):
            StoreUserGroup.objects.create(pk=GROUP_ID, name='入群周期核对群')
        original_identity = self.lookup_boss(operator, boss)
        original = self.post(operator, MEMBERS, 'original-join', **original_identity)
        original_cycle = boss.business_cycle
        self.assertEqual(self.read_page(operator, MEMBERS)['list'], [{
            'member_id': original['member_id'], 'account_id': boss.pk, **account_identity(boss),
        }])

        with store_context(self.store):
            preview = preview_retirement(boss, employee)
            retired = retire(boss, employee, '合成名册退店', preview['confirmation_token'])
        self.assertEqual(self.read_page(operator, MEMBERS)['list'], [])
        self.assertEqual(operator.get(MEMBERS, {'account_no': boss.account_no}).status_code, 404)

        with store_context(self.store):
            rejoined = rejoin_if_retired(retired)
        self.assertGreater(rejoined.business_cycle, original_cycle)
        self.assertEqual(self.read_page(operator, MEMBERS)['total'], 0)
        self.post(operator, MEMBERS, 'stale-join', status=409, **original_identity)
        current_identity = self.lookup_boss(operator, rejoined)
        current = self.post(operator, MEMBERS, 'current-join', **current_identity)
        self.assertNotEqual(current['member_id'], original['member_id'])
        self.assertEqual(self.read_page(operator, MEMBERS)['list'], [{
            'member_id': current['member_id'], 'account_id': boss.pk, **account_identity(rejoined),
        }])

        self.post(operator, f"{MEMBERS}{current['member_id']}/remove/", 'remove-current-admission')
        self.assertEqual(self.read_page(operator, MEMBERS)['total'], 0)

    def test_exact_lookup_uses_the_logged_in_store_for_the_same_boss_and_group_numbers(self):
        second = Store.objects.create(slug='xinan', name='合成兴安', database_alias='store_b',
                                      status=Store.Status.ACTIVE, initialized_at=timezone.now())
        shared_number = 'PILOT-GROUP-LOOKUP'
        fixtures = []
        for store, host, cycle in ((self.store, 'sl.esports.club', 1), (second, 'xa.esports.club', 2)):
            superuser, employee, operator, boss, _ = self.staff_fixture(store, host)
            self.access(store, 'same-open')
            self.grant(superuser, employee, 'same-grant')
            with store_context(store):
                ClubAccount.objects.filter(pk=boss.pk).update(account_no=shared_number, business_cycle=cycle)
                boss.refresh_from_db()
                StoreUserGroup.objects.create(pk=GROUP_ID, name=f'{store.name}核对群')
            fixtures.append((operator, boss))

        for operator, boss in fixtures:
            self.lookup_boss(operator, boss)

        operator, boss = fixtures[0]
        query = {'account_no': boss.account_no}
        self.assertEqual(operator.get(MEMBERS, query, HTTP_HOST='xa.esports.club').status_code, 401)
        self.assertEqual(operator.get(MEMBERS, {**query, 'store': 'xinan'}).status_code, 400)

    def test_number_lookup_requires_current_group_grant_and_matches_the_full_buyer_number(self):
        superuser, employee, operator, boss, _ = self.staff_fixture(self.store, 'sl.esports.club')
        self.access(self.store, 'open-store')
        with store_context(self.store):
            StoreUserGroup.objects.create(pk=GROUP_ID, name='精确核对群')
        query = {'account_no': boss.account_no}
        self.assertEqual(operator.get(MEMBERS, query).status_code, 403)
        self.grant(superuser, employee, 'grant-lookup')
        self.assertEqual(operator.get('/api/admin/users/').status_code, 403)
        self.lookup_boss(operator, boss)

        for number in (boss.account_no[:-1], boss.account_no.lower(), employee.account_no):
            self.assertEqual(operator.get(MEMBERS, {'account_no': number}).status_code, 404)
        for params in (
            {'account_no': ''},
            {'account_no': [boss.account_no, boss.account_no]},
            {'account_id': boss.pk, **query},
        ):
            self.assertEqual(operator.get(MEMBERS, params).status_code, 400)

        self.grant(superuser, employee, 'revoke-lookup', enabled=False)
        self.assertEqual(operator.get(MEMBERS, query).status_code, 403)
