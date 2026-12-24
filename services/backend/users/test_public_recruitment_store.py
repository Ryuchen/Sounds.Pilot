"""Public recruitment uses the active version in the requested store."""
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from PIL import Image
from rest_framework.test import APIClient

from club_accounts.services import get_or_create_account_for_legacy_user
from orders.tests.factories import make_console_user
from stores.context import resolve_store, store_context
from stores.tests_hosts import xinan_store
from users.models import ProviderRegistration
from users.recruitment_models import RecruitmentPosition


@override_settings(STORE_DATABASE_ALIASES=('store_b',),
                   PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class PublicRecruitmentStoreTests(TestCase):
    databases = {'default', 'store_b'}
    url = '/api/provider-registration/'

    def seed(self, store, title, paused=False):
        with store_context(store):
            operator = get_or_create_account_for_legacy_user(make_console_user(['recruitment:config']))
            position = RecruitmentPosition.objects.create(code='pilot-coach')
            terms = {'title': title, 'training_standard': '训练规则', 'assessment_standard': '考核规则',
                     'validity_days': 30, 'operator': operator}
            rule = position.rules.create(version=1, accepting=True, **terms)
            if paused:
                position.rules.create(version=2, accepting=False, **terms)
            return rule.pk

    @staticmethod
    def payload():
        with BytesIO() as data:
            Image.new('RGB', (40, 40), '#616c76').save(data, 'PNG')
            picture = data.getvalue()
        return {'username': 'pilot_coach', 'password': 'test-password-only', 'phone': '13900001001',
                'real_name': '测试用名', 'id_number': '110101199001010015', 'display_name': '测试昵称',
                'deposit_mode': 'EARNINGS', 'position_code': 'pilot-coach',
                'expected_position_version': 1, 'client_request_id': 'same-recruitment-pilot',
                **{name: SimpleUploadedFile(name + '.png', picture, content_type='image/png')
                   for name in ('id_front', 'id_back')}}

    def test_paused_store_does_not_inherit_public_opening_from_other_store(self):
        shenglang, xingan = resolve_store(), xinan_store()
        self.assertEqual(self.seed(shenglang, '声浪教练'), self.seed(xingan, '兴安教练', paused=True))
        first = APIClient(HTTP_HOST='sl.esports.club')
        second = APIClient(HTTP_HOST='xa.esports.club')

        for client, expected in ((first, [{'code': 'pilot-coach', 'title': '声浪教练', 'version': 1}]),
                                 (second, [])):
            response = client.get(self.url + 'rules/')
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data['data']['recruitment_positions'], expected)

        with TemporaryDirectory(prefix='pilot-public-recruitment-') as media, override_settings(MEDIA_ROOT=media):
            refused = second.post(self.url, self.payload(), format='multipart')
            self.assertEqual(refused.status_code, 409, refused.data)
            self.assertEqual(list(Path(media).rglob('*.png')), [])
            accepted = first.post(self.url, self.payload(), format='multipart')
            self.assertEqual(accepted.status_code, 201, accepted.data)
            self.assertEqual(accepted.data['data']['recruitment'], {'position_code': 'pilot-coach', 'version': 1})
            self.assertEqual(accepted['Cache-Control'], 'no-store')
            with store_context(shenglang):
                self.assertEqual(ProviderRegistration.objects.get().recruitment_rule.title, '声浪教练')
            with store_context(xingan):
                self.assertFalse(ProviderRegistration.objects.exists())
