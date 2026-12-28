from io import BytesIO
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.test import TestCase, override_settings
from PIL import Image
from rest_framework.test import APIClient

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from orders.tests.factories import make_console_user
from stores.context import resolve_store, store_context
from stores.tests_hosts import xinan_store
from users.models import ProviderRegistration
from users.provider_registration import encrypt_identity
from common.test_pk_alignment import align_store_pks_case


@override_settings(ALLOWED_HOSTS=['admin.esports.club', 'sl.esports.club', 'xa.esports.club'], LEGACY_FORCE_AUTH_COMPAT=False)
@align_store_pks_case
class RegistrationPrivateMediaStoreTests(TestCase):
    databases = {'default', 'store_b'}

    @staticmethod
    def staff(permissions):
        user = make_console_user(permissions)
        account = get_or_create_account_for_legacy_user(user)
        membership = user.admin_membership
        membership.account = account
        membership.save(update_fields=['account'])
        return membership, APIClient(HTTP_HOST='admin.esports.club',
            HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(account)[0])

    def seed(self, store, rgb):
        with store_context(store):
            path = 'provider_registration/1/synthetic-fixture.png'
            with BytesIO() as raw:
                Image.new('RGB', (32, 32), rgb).save(raw, 'PNG')
                self.assertEqual(default_storage.save(path, ContentFile(raw.getvalue())), path)
            form = ProviderRegistration.objects.create(
                username='same-application', phone='13900001001', id_number_hash='b' * 64,
                id_number_ciphertext=encrypt_identity('仅供隔离测试的占位身份材料'), id_number_last4='0000',
                id_front=path,
            )
            membership, reviewer = self.staff(['registration:view'])
            _, other_role = self.staff(['escort:view'])
            return form.pk, membership, reviewer, other_role

    def test_same_document_path_and_application_id_never_cross_store_boundaries(self):
        with TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            self.check_synthetic_documents()

    def check_synthetic_documents(self):
        first, second = resolve_store(), xinan_store()
        first_pk, first_membership, first_reviewer, unauthorized = self.seed(first, (250, 0, 0))
        second_pk, second_membership, second_reviewer, _ = self.seed(second, (0, 0, 250))
        self.assertEqual((first_pk, first_membership.account_id), (second_pk, second_membership.account_id))
        detail = f'/api/admin/provider-registrations/{first_pk}/'
        self.assertEqual(unauthorized.get(detail).status_code, 403)

        def ticket(reviewer):
            response = reviewer.get(detail)
            self.assertEqual(response.status_code, 200, response.data)
            return urlsplit(response.data['data']['id_front_url']).path

        first_ticket, second_ticket = ticket(first_reviewer), ticket(second_reviewer)
        first_host, second_host = APIClient(HTTP_HOST='sl.esports.club'), APIClient(HTTP_HOST='xa.esports.club')
        for browser, own_ticket, color in ((first_host, first_ticket, (250, 0, 0)), (second_host, second_ticket, (0, 0, 250))):
            response = browser.get(own_ticket)
            self.assertEqual(response.status_code, 200)
            self.assertIn('no-store', response['Cache-Control'])
            self.assertEqual(response['Referrer-Policy'], 'no-referrer')
            with Image.open(BytesIO(b''.join(response.streaming_content))) as result:
                self.assertEqual(result.getpixel((0, 0)), color)
        self.assertEqual(first_host.get(second_ticket).status_code, 404)
        self.assertEqual(second_host.get(first_ticket).status_code, 404)

        with store_context(first):
            first_membership.is_active = False
            first_membership.save(update_fields=['is_active'])
        self.assertEqual(first_host.get(first_ticket).status_code, 404)
        unaffected = second_host.get(second_ticket)
        self.assertEqual(unaffected.status_code, 200)
        unaffected.close()
