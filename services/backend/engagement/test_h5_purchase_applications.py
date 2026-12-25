"""Annual boss H5 purchase applications through the actual store APIs."""

from unittest.mock import patch

from django.db import DatabaseError, connections
from django.test import override_settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from club_accounts.models import ClubAccount
from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from console.models import AdminRole
from orders.tests.factories import make_user
from stores import h5_contracts
from stores.context import store_context
from stores.models import (
    StoreH5Authorization, StoreH5Contract, StoreH5ContractRequest, StoreH5PaymentReceipt,
    StoreH5PurchaseApplication, StoreLicenseCode, StoreLicenseContract, StoreLicenseReceipt,
)
from wallet.models import Transaction

from .models import H5BrandChange
from .test_h5_branding import H5ModulesAPITestCase, MODULES, PUBLISH

APPLICATIONS = MODULES + 'requests/'
WRITER = ('module:view', 'module:manage')
READER = ('module:view',)


@override_settings(KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False)
class H5AnnualPurchaseApplicationAPITests(H5ModulesAPITestCase):
    def module(self, client):
        response = client.get(MODULES)
        result = self.ok(response)
        self.assertEqual(response['Cache-Control'], 'no-store')
        return result

    def payload(self, client, key, note='本店希望购买一年老板端 H5'):
        return {'client_request_id': key, 'expected_version': self.module(client)['version'],
                'kind': 'PURCHASE', 'note': note}

    def submit(self, client, payload, **headers):
        return client.post(APPLICATIONS, payload, format='json', **headers)

    def saved_application(self, module, slug, body):
        self.assertEqual(module['store_slug'], slug)
        self.assertEqual(module['version'], body['expected_version'])
        matches = [row for row in module['requests'] if row['client_request_id'] == body['client_request_id']]
        self.assertEqual(len(matches), 1)
        saved = matches[0]
        self.assertEqual((saved['kind'], saved['status'], saved['note']), ('PURCHASE', 'SUBMITTED', body['note'].strip()))
        self.assertIsInstance(saved['id'], str)
        self.assertTrue(saved['id'])
        recorded_at = parse_datetime(saved['created_at'])
        self.assertIsNotNone(recorded_at)
        self.assertTrue(timezone.is_aware(recorded_at))
        self.assertSetEqual(set(saved), {'id', 'client_request_id', 'kind', 'status', 'created_at', 'note'})
        return saved

    def read_original(self, client, slug, key, saved):
        response = client.get(f'{MODULES}receipts/{key}/')
        self.assertEqual(self.ok(response), {
            'store_slug': slug, 'client_request_id': key, 'status': 'APPLIED', 'result': saved,
        })
        self.assertEqual(response['Cache-Control'], 'no-store')

    def commercial_facts(self):
        models = (StoreH5Contract, StoreH5PaymentReceipt, StoreH5Authorization, StoreH5ContractRequest,
                  StoreLicenseContract, StoreLicenseCode, StoreLicenseReceipt)
        control = [list(model.objects.order_by('pk').values()) for model in models]
        wallets = []
        for store in (self.first, self.second):
            with store_context(store):
                wallets.append(list(Transaction.objects.order_by('pk').values()))
        return control, wallets

    def test_existing_read_boundary_uses_real_store_and_roles(self):
        first = self.staff_client(self.first, READER)
        second = self.staff_client(self.second, READER)
        forbidden = self.staff_client(self.first, ('order:view',))
        with store_context(self.first):
            boss = get_or_create_account_for_legacy_user(make_user())
            token = issue_account_tokens(boss)[0]
        customer = APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + token)
        anonymous = APIClient(HTTP_HOST='admin.esports.club')
        key = 'qa-existing-read-no-purchase'
        route = f'{MODULES}receipts/{key}/'
        for client, slug in ((first, 'shenglang'), (second, 'xinan')):
            module = self.module(client)
            self.assertEqual(module['store_slug'], slug)
            self.assertNotIn('REQUEST_PURCHASE', module['allowed_actions'])
            self.assertEqual(self.receipt(client, key), {
                'store_slug': slug, 'client_request_id': key, 'status': 'NOT_FOUND',
            })
        for client, status in ((forbidden, 403), (customer, 401), (anonymous, 401), (self.platform, 401)):
            with self.subTest(status=status, client=client):
                self.assertEqual(client.get(MODULES).status_code, status)
                self.assertEqual(client.get(route).status_code, status)
        self.assertEqual(first.get(route + '?store=xinan').status_code, 400)
        self.assertEqual(first.get(route, HTTP_X_STORE_SLUG='xinan').status_code, 400)
        self.assertEqual(first.get(route, HTTP_HOST='xa.esports.club').status_code, 401)

    def test_same_number_is_local_and_replays_without_commercial_changes(self):
        first = self.staff_client(self.first, WRITER)
        first_peer = self.staff_client(self.first, WRITER)
        second = self.staff_client(self.second, WRITER)
        funding = self.open(self.second, 'annual-purchase-prior-contract')
        key = funding['client_request_id']
        first_body = self.payload(first, key, '  声浪年度购买意向  ')
        second_body = self.payload(second, key, '兴安年度购买意向')
        before = self.commercial_facts()
        first_h5, second_h5 = self.module(first)['h5'], self.module(second)['h5']
        self.assertEqual((first_h5['status'], second_h5['status']), ('NOT_PURCHASED', 'ACTIVE'))
        self.assertEqual(self.receipt(second, key)['status'], 'NOT_FOUND')

        response = self.submit(first, first_body)
        result = self.ok(response)
        self.assertEqual(response['Cache-Control'], 'no-store')
        self.assertIn('REQUEST_PURCHASE', result['allowed_actions'])
        self.assertNotIn('SAVE_BRANDING', result['allowed_actions'])
        first_item = self.saved_application(result, 'shenglang', first_body)
        self.read_original(first, 'shenglang', key, first_item)
        self.assertEqual(self.receipt(second, key)['status'], 'NOT_FOUND')
        self.assertEqual(self.module(second)['requests'], [])
        self.assertEqual(first.get(f'{MODULES}receipts/{key}/?store=xinan').status_code, 400)

        second_result = self.ok(self.submit(second, second_body))
        second_item = self.saved_application(second_result, 'xinan', second_body)
        self.assertNotEqual(first_item['id'], second_item['id'])
        self.read_original(second, 'xinan', key, second_item)
        self.read_original(first, 'shenglang', key, first_item)
        self.assertEqual(self.ok(self.platform.get(self.platform_path(self.second) + f'/receipts/{key}')), funding)

        exact = self.ok(self.submit(first, {**first_body, 'note': first_body['note'].strip()}))
        self.assertEqual(exact['requests'], [first_item])
        for client, body in ((first, {**first_body, 'note': '改过的备注'}), (first_peer, first_body)):
            conflict = self.submit(client, body)
            self.assertEqual(conflict.status_code, 409)
            self.assertEqual(conflict.data['errorCode'], 'REQUEST_ID_CONFLICT')
        self.read_original(first, 'shenglang', key, first_item)
        self.assertEqual((self.module(first)['h5'], self.module(second)['h5']), (first_h5, second_h5))
        self.assertEqual((self.module(first)['requests'], self.module(second)['requests']), ([first_item], [second_item]))
        self.assertEqual(self.commercial_facts(), before)
        rows = StoreH5PurchaseApplication.objects.filter(client_request_id=key)
        self.assertEqual(rows.count(), 2)
        for store, client, item in ((self.first, first, first_item), (self.second, second, second_item)):
            claims = AccessToken(client.defaults['HTTP_AUTHORIZATION'].removeprefix('Bearer '))
            with store_context(store):
                actor_no = ClubAccount.objects.get(pk=claims['account_id']).account_no
            row = rows.get(store=store)
            self.assertEqual((str(row.pk), row.actor_account_no, row.outcome), (item['id'], actor_no, 'APPLIED'))
        table = StoreH5PurchaseApplication._meta.db_table
        self.assertIn(table, connections['default'].introspection.table_names())
        for alias in self.databases - {'default'}:
            self.assertNotIn(table, connections[alias].introspection.table_names())

    def test_write_permission_is_required_even_to_replay(self):
        writer = self.staff_client(self.first, WRITER)
        viewer = self.staff_client(self.first, READER)
        body = self.payload(writer, 'qa-purchase-role')
        self.assertEqual(self.submit(viewer, body).status_code, 403)
        self.assertEqual(self.receipt(viewer, body['client_request_id'])['status'], 'NOT_FOUND')
        self.assertEqual(self.submit(writer, body, HTTP_X_STORE_SLUG='xinan').status_code, 400)
        self.assertEqual(self.submit(writer, body, HTTP_HOST='xa.esports.club').status_code, 401)
        self.assertEqual(self.submit(self.platform, body).status_code, 401)

        saved = self.saved_application(self.ok(self.submit(writer, body)), 'shenglang', body)
        with store_context(self.first):
            updated = AdminRole.objects.filter(permissions=list(WRITER)).update(permissions=list(READER))
            self.assertEqual(updated, 1)
        self.assertNotIn('REQUEST_PURCHASE', self.module(writer)['allowed_actions'])
        self.assertEqual(self.submit(writer, body).status_code, 403)
        self.read_original(writer, 'shenglang', body['client_request_id'], saved)

    def test_version_conflict_has_terminal_receipt_without_application(self):
        writer = self.staff_client(self.first, WRITER)
        body = self.payload(writer, 'qa-purchase-version-conflict')
        stale = {**body, 'expected_version': str(int(body['expected_version']) + 1)}
        before = self.commercial_facts()
        conflict = self.submit(writer, stale)
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.data['errorCode'], 'H5_PURCHASE_VERSION_CONFLICT')
        key = stale['client_request_id']
        rejected = self.receipt(writer, key)
        self.assertEqual((rejected['store_slug'], rejected['client_request_id'], rejected['status']),
                         ('shenglang', key, 'REJECTED'))
        self.assertIsInstance(rejected['message'], str)
        self.assertTrue(rejected['message'])
        self.assertEqual(self.submit(writer, stale).status_code, 409)
        self.assertEqual(self.receipt(writer, key), rejected)
        self.assertEqual(self.module(writer)['requests'], [])
        self.assertEqual(self.commercial_facts(), before)

    def test_committed_receipt_survives_response_failure_and_new_brand_version(self):
        self.open(self.first)
        writer = self.staff_client(self.first, WRITER)
        body = self.payload(writer, 'qa-purchase-unavailable-response')
        before = self.commercial_facts()
        with patch('engagement.h5_branding.module_contract', side_effect=DatabaseError('synthetic read failure')):
            response = self.submit(writer, body)
        self.assertEqual((response.status_code, response.data['errorCode']), (503, 'H5_MODULE_UNAVAILABLE'))
        key = body['client_request_id']
        receipt = self.receipt(writer, key)
        self.assertEqual(receipt['status'], 'APPLIED')
        self.assertEqual(self.saved_application(self.module(writer), 'shenglang', body), receipt['result'])

        self.ok(self.staff.post(PUBLISH, self.body('qa-brand-after-purchase'), format='json'))
        replay = self.ok(self.submit(writer, body))
        self.assertEqual(replay['version'], '1')
        self.assertEqual(replay['requests'], [receipt['result']])
        self.read_original(writer, 'shenglang', key, receipt['result'])
        self.assertEqual(self.commercial_facts(), before)

    def test_first_operation_keeps_the_receipt_in_both_submission_orders(self):
        self.open(self.first)
        before = self.commercial_facts()
        brand_key = 'qa-h5-brand-first'
        brand_body = self.body(brand_key)
        published = self.ok(self.staff.post(PUBLISH, brand_body, format='json'))
        brand_receipt = self.receipt(self.staff, brand_key)
        self.assertEqual((brand_receipt['status'], brand_receipt['result']['branding']),
                         ('APPLIED', brand_body['branding']))
        conflict = self.submit(self.staff, self.payload(self.staff, brand_key.upper()))
        self.assertEqual((conflict.status_code, conflict.data['errorCode']), (409, 'REQUEST_ID_CONFLICT'))
        self.assertEqual(self.receipt(self.staff, brand_key), brand_receipt)
        self.assertEqual(self.ok(self.staff.post(PUBLISH, brand_body, format='json'))['version'], published['version'])
        self.assertFalse(StoreH5PurchaseApplication.objects.exists())

        purchase_key = 'qa-h5-purchase-first'
        purchase_body = self.payload(self.staff, purchase_key)
        saved = self.saved_application(self.ok(self.submit(self.staff, purchase_body)), 'shenglang', purchase_body)
        conflict = self.staff.post(PUBLISH, self.body(purchase_key.upper(), published['version']), format='json')
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.data['errorCode'], 'REQUEST_ID_CONFLICT')
        self.read_original(self.staff, 'shenglang', purchase_key, saved)
        self.assertEqual(self.ok(self.submit(self.staff, purchase_body))['requests'], [saved])
        current = self.module(self.staff)
        self.assertEqual((current['version'], current['branding']), (published['version'], brand_body['branding']))
        self.assertEqual(StoreH5PurchaseApplication.objects.count(), 1)
        with store_context(self.first):
            self.assertEqual(list(H5BrandChange.objects.values_list('client_request_id', flat=True)), [brand_key])
        self.assertEqual(self.commercial_facts(), before)

    def test_purchase_rechecks_live_permissions_and_token_cycle_after_store_lock(self):
        select_store = h5_contracts.platform_store
        before = self.commercial_facts()
        for change in ('permission', 'cycle'):
            with self.subTest(change=change):
                writer = self.staff_client(self.first, WRITER)
                body = self.payload(writer, 'qa-h5-authority-change-' + change)
                claims = AccessToken(writer.defaults['HTTP_AUTHORIZATION'].removeprefix('Bearer '))

                def apply_change(kind=change):
                    if kind == 'permission':
                        actor = ClubAccount.objects.get(pk=claims['account_id'])
                        actor.admin_membership.roles.update(permissions=list(READER))
                    else:
                        account = ClubAccount.objects.get(pk=claims['account_id'])
                        ClubAccount.objects.filter(pk=account.pk).update(business_cycle=account.business_cycle + 1)

                def change_authority(store_slug, *, lock=False):
                    locked = select_store(store_slug, lock=lock)
                    if lock:
                        apply_change()
                    return locked

                with patch.object(h5_contracts, 'platform_store', side_effect=change_authority):
                    denied = self.submit(writer, body)
                self.assertEqual(denied.status_code, 403)
                # 共享内存 SQLite 下锁内注入的变更随被拒事务一并回滚；事务外重放同一变更，
                # 模拟独立事务已提交的权限撤销或周期变化，验证常规重试仍被拒绝。
                apply_change()
                self.assertEqual(self.submit(writer, body).status_code, 403)
                self.assertEqual(self.receipt(writer, body['client_request_id'])['status'], 'NOT_FOUND')
        self.assertFalse(StoreH5PurchaseApplication.objects.exists())
        self.assertEqual(self.commercial_facts(), before)

    def test_purchase_rejects_fields_for_other_actions_and_empty_notes(self):
        writer = self.staff_client(self.first, WRITER)
        body = self.payload(writer, 'qa-invalid-purchase')
        before = self.commercial_facts()
        for update in ({'kind': 'CUSTOMIZATION'}, {'branding': {}}, {'store_slug': 'xinan'},
                       {'amount_due_fen': 1}, {'starts_at': self.now.isoformat()},
                       {'expected_version': 0}, {'note': '　 '}, {'note': '续' * 2001}):
            with self.subTest(fields=tuple(update)):
                self.assertEqual(self.submit(writer, {**body, **update}).status_code, 400)
        self.assertEqual(self.receipt(writer, body['client_request_id'])['status'], 'NOT_FOUND')
        self.assertEqual(self.module(writer)['requests'], [])
        self.assertEqual(self.commercial_facts(), before)
