"""Real paid-order audition linkage with private audio in isolated storage."""
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITransactionTestCase

from common import integration_gates
from club_accounts.services import get_or_create_account_for_legacy_user
from orders.models import Order, OrderApplication
from orders.tests import test_release_flow as release_flow
from orders.tests.factories import make_provider, make_user
from orders.tests.test_reservation_api import LIST_URL, iso, slot
from users.test_voice_recordings import audio_file


@override_settings(ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
                   REQUIRE_RECHARGE_PROOF=True, LEGACY_FORCE_AUTH_COMPAT=False,
                   KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False,
                   CHANNEL_LAYERS={'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}})
class AuditionRecordingTests(APITransactionTestCase):
    setUp = release_flow.ReleaseFlowTest.setUp
    login = release_flow.ReleaseFlowTest.login
    ok = release_flow.ReleaseFlowTest.ok
    recharge = release_flow.ReleaseFlowTest.recharge

    def prepare(self, user):
        account = get_or_create_account_for_legacy_user(user)
        account.openid = f'audition-voice-{account.pk}'
        account.is_openid_bound = True
        account.save(update_fields=['openid', 'is_openid_bound'])
        profile = user.escort_profile
        profile.account = account
        profile.pass_tier = 'BLACK'
        profile.pass_expires_at = timezone.now() + timedelta(days=1)
        profile.save(update_fields=['account', 'pass_tier', 'pass_expires_at'])
        self.accounts[user.pk] = account
        return account

    def upload(self, user, title):
        self.login(user)
        return self.ok(self.client.post('/api/users/recordings/', {'audio': audio_file(), 'title': title, 'client_request_id': uuid4().hex}, format='multipart'))

    def order(self, count=1):
        self.service.billing_provider_count = count
        self.service.fulfillment_provider_count = count
        self.service.save(update_fields=['billing_provider_count', 'fulfillment_provider_count'])
        self.ok(self.recharge())
        self.login(self.boss)
        return self.ok(self.client.post('/api/orders/create/', {'service_id': self.service.pk,
            'dispatch_mode': 'BOSS_SELECT', 'support_contact_id': self.card.pk,
            'client_request_id': f'voice-order-{count}'}, format='json'))

    def test_single_application_requires_owned_recording_and_boss_can_listen(self):
        self.prepare(self.provider)
        own = self.upload(self.provider, '本人试音')
        other = make_provider(deposit_paid=40000, wechat_avatar_legacy_exempt=True)
        self.prepare(other)
        foreign = self.upload(other, '他人录音')
        order = self.order()
        from types import SimpleNamespace
        from common.private_media import private_media_url
        from users.models import VoiceRecording
        self.assertEqual(private_media_url(SimpleNamespace(account=self.accounts[self.boss.pk]),
            VoiceRecording.objects.get(pk=own['id']).audio), '')
        self.login(self.provider)
        path = f"/api/orders/orders/{order['id']}/grab/"
        self.assertNotEqual(self.client.post(path, {}, format='json').data['code'], 0)
        self.assertNotEqual(self.client.post(path, {'recording_id': foreign['id']}, format='json').data['code'], 0)
        self.assertFalse(OrderApplication.objects.filter(order_id=order['id']).exists())
        self.ok(self.client.post(path, {'recording_id': own['id']}, format='json'))
        self.assertEqual(self.client.delete(f"/api/users/recordings/{own['id']}/").data['code'], 0)
        self.login(self.boss)
        current = self.ok(self.client.get(f"/api/orders/orders/{order['id']}/"))
        application = current['applications'][0]
        self.assertTrue(application['ready'])
        recorded = application['members'][0]['recording']
        self.assertEqual(recorded['title'], '本人试音')
        self.assertEqual(private_media_url(SimpleNamespace(account=self.accounts[self.boss.pk]),
            VoiceRecording.objects.get(pk=foreign['id']).audio), '')
        url = urlsplit(recorded['audio_url'])
        response = self.client.get(url.path + ('?' + url.query if url.query else ''))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(b''.join(response.streaming_content).startswith(b'RIFF'))
        self.ok(self.client.post(f"/api/orders/orders/{order['id']}/applications/{application['id']}/select/", {}, format='json'))
        stranger = make_user()
        self.accounts[stranger.pk] = get_or_create_account_for_legacy_user(stranger)
        self.login(stranger)
        self.assertNotEqual(self.client.get(f"/api/orders/orders/{order['id']}/").data['code'], 0)

    @integration_gates.ordinary_settlement
    def test_double_team_each_member_confirms_own_recording(self):
        self.prepare(self.provider)
        partner = make_provider(deposit_paid=40000, wechat_avatar_legacy_exempt=True)
        partner_account = self.prepare(partner)
        first = self.upload(self.provider, '甲试音')
        second = self.upload(partner, '乙试音')
        order = self.order(2)
        self.login(self.provider)
        pool = self.ok(self.client.get('/api/orders/orders/', {'status': 'pending'}))
        pool_by_id = {item['id']: item for item in pool}
        self.assertIn(order['id'], pool_by_id)
        self.assertIn('GRAB', pool_by_id[order['id']]['allowed_actions'])
        detail = self.ok(self.client.get(f"/api/orders/orders/{order['id']}/"))
        self.assertEqual(detail['escort_mode'], 'DOUBLE')
        self.assertEqual(detail['required_team_size'], 2)
        self.assertTrue(detail['audition_recordings_required'])
        self.assertIn('GRAB', detail['allowed_actions'])
        grab = f"/api/orders/orders/{order['id']}/grab/"
        team = {'team_size': 2, 'partner_id': partner_account.pk}
        self.assertNotEqual(self.client.post(grab, team, format='json').data['code'], 0)
        self.assertFalse(OrderApplication.objects.filter(order_id=order['id']).exists())
        self.ok(self.client.post(grab, {**team, 'recording_id': first['id']}, format='json'))
        application = OrderApplication.objects.get(order_id=order['id'])
        self.login(partner)
        pool = self.ok(self.client.get('/api/orders/orders/', {'status': 'pending'}))
        item = next(item for item in pool if item['id'] == order['id'])
        self.assertTrue(any(row['id'] == application.pk and row['is_partner'] for row in item['my_applications']))
        endpoint = f"/api/orders/orders/{order['id']}/applications/{application.pk}/action/"
        self.assertNotEqual(self.client.post(endpoint, {'action': 'SUBMIT_VOICE', 'recording_id': second['id']}, format='json').data['code'], 0)
        application.refresh_from_db()
        self.assertFalse(application.partner_confirmed)
        self.assertNotEqual(self.client.post(endpoint, {'action': 'CONFIRM_TEAM', 'recording_id': first['id']}, format='json').data['code'], 0)
        self.ok(self.client.post(endpoint, {'action': 'CONFIRM_TEAM', 'recording_id': second['id']}, format='json'))
        self.login(self.boss)
        item = self.ok(self.client.get(f"/api/orders/orders/{order['id']}/"))['applications'][0]
        self.assertTrue(item['ready'])
        self.assertEqual([member['recording']['title'] for member in item['members']], ['甲试音', '乙试音'])

    def test_unavailable_recording_cannot_be_submitted_or_selected(self):
        from pathlib import Path
        from users.models import VoiceRecording
        self.prepare(self.provider)
        recording = self.upload(self.provider, '本人试音')
        file_path = Path(VoiceRecording.objects.get(pk=recording['id']).audio.path)
        content = file_path.read_bytes()
        order = self.order()
        grab = f"/api/orders/orders/{order['id']}/grab/"
        self.login(self.provider)
        file_path.write_bytes(content[:20])
        listing = self.ok(self.client.get('/api/users/recordings/'))['list']
        self.assertFalse(next(row for row in listing if row['id'] == recording['id'])['available'])
        self.assertNotEqual(self.client.post(grab, {'recording_id': recording['id']}, format='json').data['code'], 0)
        self.assertFalse(OrderApplication.objects.filter(order_id=order['id']).exists())
        file_path.write_bytes(content)
        self.ok(self.client.post(grab, {'recording_id': recording['id']}, format='json'))
        application = OrderApplication.objects.get(order_id=order['id'])
        self.login(self.boss)
        listing = self.ok(self.client.get(f"/api/orders/orders/{order['id']}/"))['applications'][0]
        self.assertTrue(listing['ready'])
        path = urlsplit(listing['members'][0]['recording']['audio_url']).path
        ticket = path.rstrip('/').rsplit('/', 1)[-1]
        file_path.unlink()
        listing = self.ok(self.client.get(f"/api/orders/orders/{order['id']}/"))['applications'][0]
        self.assertFalse(listing['ready'])
        self.assertIsNone(listing['members'][0]['recording'])
        self.assertEqual(self.client.post('/api/media/renew/', {'ticket': ticket}, format='json').status_code, 404)
        self.assertIn('录音暂不可用', listing['not_ready_reason'])
        select = f"/api/orders/orders/{order['id']}/applications/{application.pk}/select/"
        self.assertNotEqual(self.client.post(select, {}, format='json').data['code'], 0)
        application.refresh_from_db()
        self.assertEqual(application.status, 'PENDING')
        self.login(self.provider)
        detail = self.ok(self.client.get(f"/api/orders/orders/{order['id']}/applications/{application.pk}/mine/"))
        self.assertTrue(detail['application']['my_recording_unavailable'])
        file_path.write_bytes(content)
        self.login(self.boss)
        self.ok(self.client.post(select, {}, format='json'))

    def test_submitted_audio_must_match_the_uploaded_snapshot(self):
        from pathlib import Path
        from users.models import VoiceRecording

        self.prepare(self.provider)
        uploaded = self.upload(self.provider, '原始试音')
        file_path = Path(VoiceRecording.objects.get(pk=uploaded['id']).audio.path)
        original = file_path.read_bytes()
        order = self.order()
        self.login(self.provider)
        grab = f"/api/orders/orders/{order['id']}/grab/"
        application_params = {'recording_id': uploaded['id']}
        replacement = original[:-1] + b'\x01'
        self.assertNotEqual(original, replacement)
        file_path.write_bytes(replacement)
        self.assertNotEqual(self.client.post(grab, application_params, format='json').data['code'], 0)
        self.assertFalse(OrderApplication.objects.filter(order_id=order['id']).exists())

        file_path.write_bytes(original)
        self.ok(self.client.post(grab, application_params, format='json'))
        application = OrderApplication.objects.get(order_id=order['id'])
        self.login(self.boss)
        detail = self.ok(self.client.get(f"/api/orders/orders/{order['id']}/"))
        path = urlsplit(detail['applications'][0]['members'][0]['recording']['audio_url']).path
        ticket = path.rstrip('/').rsplit('/', 1)[-1]
        select = f"/api/orders/orders/{order['id']}/applications/{application.pk}/select/"
        for content in (original[:20], replacement):
            with self.subTest(size=len(content)):
                file_path.write_bytes(content)
                current = self.ok(self.client.get(f"/api/orders/orders/{order['id']}/"))
                self.assertIsNone(current['applications'][0]['members'][0]['recording'])
                self.assertEqual(self.client.get(path).status_code, 404)
                self.assertEqual(self.client.head(path).status_code, 404)
                self.assertEqual(self.client.get(path, HTTP_RANGE='bytes=0-43').status_code, 404)
                self.assertEqual(self.client.post('/api/media/renew/', {'ticket': ticket}, format='json').status_code, 404)
                self.assertNotEqual(self.client.post(select, {}, format='json').data['code'], 0)
                application.refresh_from_db()
                self.assertEqual(application.status, 'PENDING')

        file_path.write_bytes(original)
        audio = self.client.get(path, HTTP_RANGE='bytes=44-53')
        self.assertEqual(audio.status_code, 206)
        self.assertEqual(b''.join(audio.streaming_content), original[44:54])
        self.ok(self.client.post(select, {}, format='json'))

    @override_settings(PROVIDER_WECHAT_GATE_ENABLED=True)
    def test_paid_audition_read_and_renew_recheck_current_access_after_reservation(self):
        provider = self.prepare(self.provider)
        recording = self.upload(self.provider, '预约前试音')
        order = self.order()
        detail = f"/api/orders/orders/{order['id']}/"
        self.login(self.provider)
        self.ok(self.client.post(detail + 'grab/', {'recording_id': recording['id']}, format='json'))
        self.login(self.boss)
        application = self.ok(self.client.get(detail))['applications'][0]
        audio = urlsplit(application['members'][0]['recording']['audio_url']).path
        refresh_audio = {'ticket': audio.rstrip('/').rsplit('/', 1)[-1]}
        self.ok(self.client.post('/api/media/renew/', refresh_audio, format='json'))

        from console.reservation_deadlines import save_deadlines
        save_deadlines(30, 60, 0, lambda *_: None)
        reservation = self.ok(self.client.post(LIST_URL, {
            'provider_account_id': provider.pk, 'service_id': self.service.pk,
            'start_time': iso(slot(hour=10)), 'end_time': iso(slot(hour=12)), 'game_rounds': 2,
        }, format='json'))
        self.assertEqual(reservation['status'], 'PENDING')
        self.login(self.provider)
        self.assertEqual(self.ok(self.client.post(
            f"{LIST_URL}{reservation['id']}/confirm/", {}, format='json'))['status'], 'CONFIRMED')
        self.login(self.boss)

        profile = self.provider.escort_profile
        profile.is_verified = False
        profile.save(update_fields=['is_verified'])
        current = self.ok(self.client.get(detail))['applications'][0]
        self.assertEqual(current['id'], application['id'])
        self.assertFalse(current['ready'])
        with self.subTest(revocation='provider qualification'):
            self.assertEqual((current['members'][0]['recording'] is None,
                              self.client.post('/api/media/renew/', refresh_audio, format='json').status_code,
                              self.client.get(audio, HTTP_RANGE='bytes=0-3').status_code), (True, 404, 404))
        self.login(self.provider)
        invitation = f"{detail}applications/{application['id']}/mine/"
        self.assertEqual(self.ok(self.client.get(invitation))['application']['id'], application['id'])
        provider.can_view = False
        provider.save(update_fields=['can_view'])
        invited = self.ok(self.client.get(invitation))['application']
        self.assertEqual(invited['id'], application['id'])
        self.assertIsNone(invited['members'][0]['recording'])
        provider.can_view = True
        provider.save(update_fields=['can_view'])

        profile.is_verified = True
        profile.save(update_fields=['is_verified'])
        self.login(self.boss)
        provider.is_openid_bound = False
        provider.save(update_fields=['is_openid_bound'])
        current = self.ok(self.client.get(detail))['applications'][0]
        self.assertFalse(current['ready'])
        self.assertIsNone(current['members'][0]['recording'])
        self.assertEqual(self.client.post('/api/media/renew/', refresh_audio, format='json').status_code, 404)
        provider.is_openid_bound = True
        provider.save(update_fields=['is_openid_bound'])
        self.ok(self.client.post('/api/media/renew/', refresh_audio, format='json'))
        boss = self.accounts[self.boss.pk]
        boss.can_view = False
        boss.save(update_fields=['can_view'])
        current = self.ok(self.client.get(detail))['applications'][0]
        self.assertEqual(current['id'], application['id'])
        with self.subTest(revocation='buyer view permission'):
            self.assertEqual((current['members'][0]['recording'] is None,
                              self.client.post('/api/media/renew/', refresh_audio, format='json').status_code,
                              self.client.get(audio, HTTP_RANGE='bytes=0-3').status_code), (True, 404, 404))
        self.assertEqual(OrderApplication.objects.get(pk=application['id']).status, 'PENDING')

    def test_reused_recording_keeps_the_two_application_grants_separate(self):
        from types import SimpleNamespace
        from django.core import signing

        from common.private_media import SALT, private_media_url
        from users.models import ProviderRegistration, RecruitmentAdmission, RecruitmentPosition, RecruitmentResult

        provider = self.prepare(self.provider)
        recording = self.upload(self.provider, '两单共用试音')
        selected = self.order()
        pending = self.ok(self.client.post('/api/orders/create/', {'service_id': self.service.pk,
            'dispatch_mode': 'BOSS_SELECT', 'support_contact_id': self.card.pk,
            'client_request_id': 'voice-order-other'}, format='json'))
        self.login(self.provider)
        paths = [f"/api/orders/orders/{order['id']}/" for order in (selected, pending)]
        for path in paths:
            self.ok(self.client.post(path + 'grab/', {'recording_id': recording['id']}, format='json'))
        selected_application, pending_application = [OrderApplication.objects.get(order_id=order['id'])
                                                       for order in (selected, pending)]
        self.login(self.boss)

        def audio(path):
            return self.ok(self.client.get(path))['applications'][0]['members'][0]['recording']

        def check_ticket(path, status):
            ticket = path.rstrip('/').rsplit('/', 1)[-1]
            renewed = self.client.post('/api/media/renew/', {'ticket': ticket}, format='json')
            self.assertEqual(renewed.status_code, 200 if status == 206 else status)
            self.assertEqual(self.client.get(path, HTTP_RANGE='bytes=0-3').status_code, status)
            if status == 206:
                renewed_path = urlsplit(renewed.data['data']['url']).path
                self.assertEqual(self.client.get(renewed_path, HTTP_RANGE='bytes=0-3').status_code, 206)

        chosen_url, pending_url = [urlsplit(audio(path)['audio_url']).path for path in paths]
        self.ok(self.client.post(f"{paths[0]}applications/{selected_application.pk}/select/", {}, format='json'))
        profile = self.provider.escort_profile
        profile.is_verified = False
        profile.save(update_fields=['is_verified'])
        check_ticket(chosen_url, 206)
        self.assertIsNone(audio(paths[1]))
        check_ticket(pending_url, 404)
        self.assertNotEqual(chosen_url, pending_url)
        original_grant = signing.loads(chosen_url.rstrip('/').rsplit('/', 1)[-1], salt=SALT)
        del original_grant['application_voice']
        unbound = signing.dumps(original_grant, salt=SALT)
        check_ticket(f'/api/media/private/{unbound}/', 404)
        with self.subTest(recovery='selected application from the original order'):
            selected_rows = self.ok(self.client.get(paths[0]))['selected_audition_applications']
            self.assertEqual([(row['id'], row['status'], row['ready']) for row in selected_rows],
                             [(selected_application.pk, 'SELECTED', False)])
            recovered = selected_rows[0]['members'][0]['recording']
            self.assertEqual(recovered['id'], recording['id'])
            check_ticket(urlsplit(recovered['audio_url']).path, 206)
            self.assertFalse(self.ok(self.client.get(paths[1]))['selected_audition_applications'])
        self.login(self.provider)
        invitation = f"{paths[1]}applications/{pending_application.pk}/mine/"
        owner_audio = self.ok(self.client.get(invitation))['application']['members'][0]['recording']
        check_ticket(urlsplit(owner_audio['audio_url']).path, 206)
        profile.is_verified = True
        profile.save(update_fields=['is_verified'])
        self.login(self.boss)

        # A scoped ticket cannot follow its application to another order.
        OrderApplication.objects.filter(pk=pending_application.pk).update(order_id=selected['id'])
        check_ticket(pending_url, 404)
        OrderApplication.objects.filter(pk=pending_application.pk).update(order_id=pending['id'])
        for cycle in (None, provider.business_cycle + 1):
            OrderApplication.objects.filter(pk=pending_application.pk).update(applicant_business_cycle=cycle)
            self.assertIsNone(audio(paths[1]))
            check_ticket(pending_url, 404)
        OrderApplication.objects.filter(pk=pending_application.pk).update(applicant_business_cycle=provider.business_cycle)
        check_ticket(pending_url, 206)

        staff = self.accounts[self.admin.pk]
        rule = RecruitmentPosition.objects.create(code='voice-order-role').rules.create(
            version=1, title='试音岗位', operator=staff, validity_days=30, accepting=True,
            training_standard='训练要求', assessment_standard='考核要求')
        registration = ProviderRegistration.objects.create(username='voice-recruit', phone='13900001014',
            account=provider, id_number_hash='b' * 64, recruitment_rule=rule,
            status=ProviderRegistration.Status.APPROVED)
        facts = {'application': registration, 'position_rule': rule, 'identity_hash': registration.id_number_hash,
                 'application_revision': 1, 'occurred_at': timezone.now(), 'recorded_by': staff, 'passed': True}
        training = RecruitmentResult.objects.create(**facts, stage=RecruitmentResult.Stage.TRAINING,
                                                     source_reference='voice-training')
        assessment = RecruitmentResult.objects.create(**facts, stage=RecruitmentResult.Stage.ASSESSMENT,
            source_reference='voice-assessment', training_result=training, valid_until=timezone.now() + timedelta(days=30))
        admission = RecruitmentAdmission.objects.create(application=registration, account=provider,
            business_cycle=provider.business_cycle, assessment_result=assessment, admitted_by=staff, admitted_at=timezone.now())
        check_ticket(pending_url, 206)
        staff_voice = pending_application.voices.get()
        staff_url = private_media_url(SimpleNamespace(account=staff), staff_voice.recording.audio,
                                      application_voice=staff_voice)
        self.assertTrue(staff_url)
        self.login(self.admin)
        check_ticket(urlsplit(staff_url).path, 206)
        role = self.admin.admin_membership.roles.get()
        permissions = role.permissions
        role.permissions = [perm for perm in permissions if perm != 'order:view']
        role.save(update_fields=['permissions'])
        check_ticket(urlsplit(staff_url).path, 404)
        role.permissions = permissions
        role.save(update_fields=['permissions'])
        RecruitmentAdmission.objects.filter(pk=admission.pk).update(business_cycle=provider.business_cycle + 1)
        check_ticket(urlsplit(staff_url).path, 404)
        self.login(self.boss)
        self.assertIsNone(audio(paths[1]))
        check_ticket(pending_url, 404)
        check_ticket(chosen_url, 206)

    def test_pending_audio_stops_when_its_order_or_legacy_provider_is_disabled(self):
        self.prepare(self.provider)
        recording = self.upload(self.provider, '停止报名试音')
        order = self.order()
        path = f"/api/orders/orders/{order['id']}/"
        self.login(self.provider)
        self.ok(self.client.post(path + 'grab/', {'recording_id': recording['id']}, format='json'))
        self.login(self.boss)
        application = self.ok(self.client.get(path))['applications'][0]
        audio = urlsplit(application['members'][0]['recording']['audio_url']).path
        grant = {'ticket': audio.rstrip('/').rsplit('/', 1)[-1]}

        def verify_denial():
            row = self.ok(self.client.get(path))['applications'][0]
            self.assertEqual(row['id'], application['id'])
            self.assertEqual((row['members'][0]['recording'] is None,
                              self.client.post('/api/media/renew/', grant, format='json').status_code,
                              self.client.get(audio, HTTP_RANGE='bytes=0-3').status_code), (True, 404, 404))

        with self.subTest(change='legacy provider suspended'):
            self.provider.is_active = False
            self.provider.save(update_fields=['is_active'])
            verify_denial()
        self.provider.is_active = True
        self.provider.save(update_fields=['is_active'])
        self.ok(self.client.post('/api/media/renew/', grant, format='json'))
        original_deadline = Order.objects.get(pk=order['id']).auto_cancel_at
        Order.objects.filter(pk=order['id']).update(auto_cancel_at=timezone.now() - timedelta(seconds=1))
        with self.subTest(change='application window elapsed'):
            verify_denial()
        Order.objects.filter(pk=order['id']).update(auto_cancel_at=original_deadline)
        self.ok(self.client.post(path + 'cancel/', {'reason': '停止接收试音'}, format='json'))
        self.assertEqual(OrderApplication.objects.get(pk=application['id']).status, 'PENDING')
        with self.subTest(change='original order cancelled'):
            verify_denial()

    def test_boss_loses_signed_url_when_application_withdraws_after_reading(self):
        from users.voice_availability import recording_matches

        self.prepare(self.provider)
        recording = self.upload(self.provider, '签发核对后撤回')
        order = self.order()
        self.login(self.provider)
        path = f"/api/orders/orders/{order['id']}/"
        self.ok(self.client.post(path + 'grab/', {'recording_id': recording['id']}, format='json'))
        application = OrderApplication.objects.get(order_id=order['id'])

        def verify_then_withdraw(recording, handle, *, verify_content):
            readable = recording_matches(recording, handle, verify_content=verify_content)
            if verify_content and readable:
                OrderApplication.objects.filter(pk=application.pk).update(status=OrderApplication.Status.WITHDRAWN)
            return readable

        self.login(self.boss)
        current = self.ok(self.client.get(path))
        signed = urlsplit(current['applications'][0]['members'][0]['recording']['audio_url']).path
        ticket = signed.rstrip('/').rsplit('/', 1)[-1]
        self.assertEqual(self.client.get(signed, HTTP_RANGE='bytes=0-3').status_code, 206)
        with patch('users.voice_availability.recording_matches', side_effect=verify_then_withdraw):
            detail = self.ok(self.client.get(path))
        application.refresh_from_db()
        self.assertEqual(application.status, OrderApplication.Status.WITHDRAWN)
        self.assertFalse(any(member.get('recording') for item in detail['applications'] for member in item['members']))
        self.assertEqual(self.client.get(signed, HTTP_RANGE='bytes=0-3').status_code, 404)
        self.assertEqual(self.client.post('/api/media/renew/', {'ticket': ticket}, format='json').status_code, 404)

    def test_audio_signing_renewal_and_range_recheck_staff_after_verifying_bytes(self):
        from types import SimpleNamespace

        from common.private_media import private_media_url
        from users.voice_availability import recording_matches

        self.prepare(self.provider)
        recording = self.upload(self.provider, '摘要核对撤权')
        order = self.order()
        self.login(self.provider)
        path = f"/api/orders/orders/{order['id']}/"
        self.ok(self.client.post(path + 'grab/', {'recording_id': recording['id']}, format='json'))
        voice = OrderApplication.objects.get(order_id=order['id']).voices.get()
        staff = self.accounts[self.admin.pk]
        role = self.admin.admin_membership.roles.get()
        allowed = role.permissions
        revoked = [permission for permission in allowed if permission != 'order:view']

        def sign():
            return private_media_url(SimpleNamespace(account=staff), voice.recording.audio, application_voice=voice)

        signed = urlsplit(sign()).path
        ticket = signed.rstrip('/').rsplit('/', 1)[-1]
        self.assertTrue(ticket)
        self.login(self.admin)
        self.ok(self.client.post('/api/media/renew/', {'ticket': ticket}, format='json'))
        self.assertEqual(self.client.get(signed, HTTP_RANGE='bytes=0-3').status_code, 206)

        def verify_then_revoke(recording, handle, *, verify_content):
            readable = recording_matches(recording, handle, verify_content=verify_content)
            if verify_content:
                type(role).objects.filter(pk=role.pk).update(permissions=revoked)
            return readable

        for operation, call, expected in (
                ('issue', sign, ''),
                ('renew', lambda: self.client.post('/api/media/renew/', {'ticket': ticket}, format='json').status_code, 404),
                ('range', lambda: self.client.get(signed, HTTP_RANGE='bytes=0-3').status_code, 404)):
            with self.subTest(operation=operation), patch('users.voice_availability.recording_matches',
                                                         side_effect=verify_then_revoke):
                self.assertEqual(call(), expected)
            type(role).objects.filter(pk=role.pk).update(permissions=allowed)
        self.ok(self.client.post('/api/media/renew/', {'ticket': ticket}, format='json'))

    @integration_gates.ordinary_settlement
    def test_existing_confirmed_team_can_supplement_each_own_recording(self):
        applicant_account = self.prepare(self.provider)
        partner = make_provider(deposit_paid=40000, wechat_avatar_legacy_exempt=True)
        partner_account = self.prepare(partner)
        first = self.upload(self.provider, '历史甲录音')
        second = self.upload(partner, '历史乙录音')
        order = self.order(2)
        # Existing confirmed applications can predate per-member recordings.
        application = OrderApplication.objects.create(
            order_id=order['id'], applicant=applicant_account, partner=partner_account,
            applicant_business_cycle=applicant_account.business_cycle,
            partner_business_cycle=partner_account.business_cycle, partner_confirmed=True,
        )
        endpoint = f"/api/orders/orders/{order['id']}/applications/{application.pk}/action/"
        select = f"/api/orders/orders/{order['id']}/applications/{application.pk}/select/"
        self.login(self.boss)
        listing = self.ok(self.client.get(f"/api/orders/orders/{order['id']}/"))['applications'][0]
        self.assertFalse(listing['ready'])
        self.assertNotEqual(self.client.post(select, {}, format='json').data['code'], 0)
        self.login(self.provider)
        detail = self.ok(self.client.get(f"/api/orders/orders/{order['id']}/applications/{application.pk}/mine/"))
        self.assertFalse(detail['application']['my_recording_submitted'])
        self.assertNotEqual(self.client.post(endpoint, {'action': 'SUBMIT_VOICE', 'recording_id': second['id']}, format='json').data['code'], 0)
        self.ok(self.client.post(endpoint, {'action': 'SUBMIT_VOICE', 'recording_id': first['id']}, format='json'))
        self.ok(self.client.post(endpoint, {'action': 'SUBMIT_VOICE', 'recording_id': first['id']}, format='json'))
        detail = self.ok(self.client.get(f"/api/orders/orders/{order['id']}/applications/{application.pk}/mine/"))
        self.assertTrue(detail['application']['my_recording_submitted'])
        self.login(self.boss)
        self.assertNotEqual(self.client.post(select, {}, format='json').data['code'], 0)
        self.login(partner)
        self.ok(self.client.post(endpoint, {'action': 'SUBMIT_VOICE', 'recording_id': second['id']}, format='json'))
        self.login(self.boss)
        listing = self.ok(self.client.get(f"/api/orders/orders/{order['id']}/"))['applications'][0]
        self.assertTrue(listing['ready'])
        self.assertEqual([m['recording']['title'] for m in listing['members']], ['历史甲录音', '历史乙录音'])
        self.assertEqual(application.voices.count(), 2)
        self.ok(self.client.post(select, {}, format='json'))
