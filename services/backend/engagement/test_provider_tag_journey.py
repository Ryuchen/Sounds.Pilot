"""A provider earns points, redeems a TAG, and receives real public display."""
import os
from datetime import timedelta

from django.test import LiveServerTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from engagement.kook_points import process_event
from engagement.models import KookPointsConfig, MemberTag, RewardClaim, RewardItem
from orders.tests.factories import make_console_user, make_provider, make_user


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
                   FIRST_RELEASE_EXTERNAL_CHANNELS_ENABLED=True)
class ProviderTagJourneyTest(LiveServerTestCase):
    host = '127.0.0.1'

    def test_tag_redemption_appears_until_expiry(self):
        provider, boss = make_provider(display_name='标签陪玩', is_verified=True, deposit_mode='CASH'), make_user()
        staff = make_console_user(['engagement:fulfill'])
        accounts = [get_or_create_account_for_legacy_user(user) for user in (provider, boss, staff)]
        provider.escort_profile.account = accounts[0]
        provider.escort_profile.save(update_fields=['account'])
        staff.admin_membership.account = accounts[2]
        staff.admin_membership.save(update_fields=['account'])
        clients = []
        for account in accounts:
            client = APIClient(); client.credentials(HTTP_AUTHORIZATION='Bearer '+issue_account_tokens(account)[0]); clients.append(client)
        def ok(response):
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data['code'], 0, response.data)
            return response.data['data']
        now = timezone.now()
        KookPointsConfig.objects.create(pk=1, enabled=True, guild_id='tag-guild', checkin_channel_id='tag-hall',
            voice_channel_ids=[], started_at=now-timedelta(days=1))
        code = ok(clients[0].post('/api/club/kook-binding/', {}, format='json'))['code']
        for content, ident in [('绑定 '+code, 'tag-bind'), ('签到', 'tag-checkin')]:
            # Only the external KOOK event is simulated.
            event = {'type':1,'channel_type':'GROUP','target_id':'tag-hall','author_id':'tag-provider',
                'msg_id':ident,'msg_timestamp':int(now.timestamp()*1000),'content':content,
                'extra':{'guild_id':'tag-guild','author':{'username':'标签陪玩','bot':False}}}
            self.assertTrue(process_event(event, now))
        reward = RewardItem.objects.create(code='provider-tag-journey', name='陪玩专属TAG', kind='TAG',
            audience='PROVIDER', point_cost=1, duration_days=1, highlighted=True, in_shop=True, is_active=True)
        role = staff.admin_membership.roles.first()
        role.permissions = [*role.permissions, 'dashboard:view']
        role.save(update_fields=['permissions'])
        claim = ok(clients[0].post('/api/club/redeem/', {'reward_id':reward.pk,'details':{'tag':''},
            'client_request_id':'provider-tag-journey'}, format='json'))
        url = f"/api/club/claims/{claim['id']}/"
        process = f"/api/admin/club-claims/{claim['id']}/process/"
        def check_ready(count):
            self.assertEqual(ok(clients[2].get('/api/admin/dashboard/stats'))['ready_tag_review_total'],count)
            queue = ok(clients[2].get('/api/admin/club-claims/', {'tag_ready_for_review':'1'}))
            self.assertEqual(queue['total'],count)
        check_ready(0)
        ok(clients[0].patch(url, {'details':{'tag':'原标签'}}, format='json'))
        check_ready(1)
        ok(clients[2].post(process, {'status':'FULFILLING','note':'正在核对'}, format='json'))
        check_ready(1)
        returned = ok(clients[2].post(process, {'status':'PENDING','note':'请修改标签'}, format='json'))
        self.assertTrue(returned['tag_revision_required'])
        check_ready(0)
        locked = clients[2].post(process, {'status':'FULFILLING','note':'开始处理'}, format='json')
        self.assertEqual(locked.status_code, 400)
        prematurely_completed = clients[2].post(process, {'status':'COMPLETED',
            'note':'审核通过', 'tag_reviewed':True}, format='json')
        self.assertEqual(prematurely_completed.status_code, 400)
        self.assertEqual(ok(clients[0].get(url))['status'], 'PENDING')
        unchanged = ok(clients[0].patch(url, {'details':{'tag':'原标签','note':'更新备注'}}, format='json'))
        self.assertTrue(unchanged['tag_revision_required'])
        check_ready(0)
        revised = ok(clients[0].patch(url, {'details':{'tag':'海洋搭子'}}, format='json'))
        self.assertFalse(revised['tag_revision_required'])
        check_ready(1)
        ok(clients[2].post(process, {'status':'COMPLETED','note':'已发放','tag_reviewed':True}, format='json'))
        check_ready(0)
        claim = RewardClaim.objects.get(account=accounts[0],reward=reward)
        self.assertEqual((claim.status, claim.details['tag']), ('COMPLETED', '海洋搭子'))
        matches = ok(clients[2].get('/api/admin/club-claims/', {'search':'海洋搭子','kind':'TAG'}))
        self.assertEqual([row['id'] for row in matches['list']], [claim.pk])
        self.assertEqual(ok(clients[2].get('/api/admin/club-claims/', {'search':'海洋搭子','kind':'SERVICE'}))['total'],0)
        # An old delivered TAG predating recorded moderation must be reviewed again.
        MemberTag.objects.filter(event_key=f'claim:{claim.pk}:tag').update(reviewed_at=None,reviewed_by=None)
        self.assertEqual(ok(clients[1].get(f'/api/users/escorts/{accounts[0].pk}/'))['display_tags'], [])
        queue = ok(clients[2].get('/api/admin/club-claims/', {'needs_tag_review':'1'}))
        self.assertEqual([row['id'] for row in queue['list']], [claim.pk])
        unconfirmed = clients[2].post(f'/api/admin/club-claims/{claim.pk}/review-tag/',
            {'expected_tag':'海洋搭子'}, format='json')
        self.assertEqual(unconfirmed.status_code,400)
        stale = clients[2].post(f'/api/admin/club-claims/{claim.pk}/review-tag/',
            {'tag_reviewed':True,'expected_tag':'旧文字'}, format='json')
        self.assertEqual(stale.status_code,409)
        ok(clients[2].post(f'/api/admin/club-claims/{claim.pk}/review-tag/',
            {'tag_reviewed':True,'expected_tag':'海洋搭子'},format='json'))
        tag = MemberTag.objects.get(event_key=f'claim:{claim.pk}:tag')
        self.assertEqual(tag.reviewed_by_id,accounts[2].pk)
        self.assertIsNotNone(tag.reviewed_at)
        reviewed_at = tag.reviewed_at
        ok(clients[2].post(f'/api/admin/club-claims/{claim.pk}/review-tag/',
            {'tag_reviewed':True,'expected_tag':'海洋搭子'},format='json'))
        tag.refresh_from_db()
        self.assertEqual(tag.reviewed_at, reviewed_at)
        notices = ok(clients[0].get('/api/messages/'))['messages']
        self.assertEqual(len([item for item in notices if item['title']=='标签审核通过']), 1)
        self.assertEqual(ok(clients[2].get('/api/admin/club-claims/', {'needs_tag_review':'1'}))['total'],0)
        own = ok(clients[0].get('/api/users/escorts/me/'))['display_tags']
        public = ok(clients[1].get(f'/api/users/escorts/{accounts[0].pk}/'))['display_tags']
        self.assertEqual(own, public)
        self.assertEqual([(tag['title'],tag['highlighted']) for tag in public], [('海洋搭子',True)])
        role = staff.admin_membership.roles.first()
        role.permissions = [*role.permissions, 'dashboard:view']
        role.save(update_fields=['permissions'])
        for index in range(3):
            more = ok(clients[0].post('/api/club/redeem/', {'reward_id':reward.pk,'details':{'tag':f'新标签{index}'},
                'client_request_id':f'provider-tag-extra-{index}'}, format='json'))
            ok(clients[2].post(f"/api/admin/club-claims/{more['id']}/process/",
                {'status':'COMPLETED','note':'审核通过','tag_reviewed':True}, format='json'))
        visible = ok(clients[1].get(f'/api/users/escorts/{accounts[0].pk}/'))['display_tags']
        self.assertEqual([tag['title'] for tag in visible], ['新标签2','新标签1','新标签0'])
        self.assertEqual(len(visible),3)
        self.assertEqual(ok(clients[0].get('/api/users/escorts/me/'))['display_tags'],visible)
        self.assertEqual(RewardClaim.objects.filter(account=accounts[0],reward=reward).count(),4)
        newest = RewardClaim.objects.filter(account=accounts[0],reward=reward).order_by('-id').first()
        expiry_before = MemberTag.objects.get(event_key=f'claim:{newest.pk}:tag').expires_at
        ok(clients[2].post(f'/api/admin/club-claims/{newest.pk}/suspend-tag/',
            {'reason':'内容需要重新核实','expected_tag':'新标签2'},format='json'))
        ok(clients[2].post(f'/api/admin/club-claims/{newest.pk}/suspend-tag/',
            {'reason':'内容需要重新核实','expected_tag':'新标签2'},format='json'))
        changed = clients[2].post(f'/api/admin/club-claims/{newest.pk}/suspend-tag/',
            {'reason':'另一个原因','expected_tag':'新标签2'},format='json')
        self.assertEqual(changed.status_code,409)
        current = ok(clients[0].get(f'/api/club/claims/{newest.pk}/'))
        self.assertFalse(current['tag_reviewed'])
        self.assertFalse(current['tag_revision_submitted'])
        self.assertEqual(current['tag_suspension_reason'],'内容需要重新核实')
        edited = ok(clients[0].patch(f'/api/club/claims/{newest.pk}/',
            {'details':{'tag':'清海搭子'}}, format='json'))
        self.assertTrue(edited['tag_editable'])
        revised_claim = ok(clients[0].get(f'/api/club/claims/{newest.pk}/'))
        self.assertEqual(revised_claim['details']['tag'],'清海搭子')
        self.assertTrue(revised_claim['tag_revision_submitted'])
        self.assertTrue(ok(clients[2].get(f'/api/admin/club-claims/{newest.pk}/'))['tag_revision_submitted'])
        stored = MemberTag.objects.get(event_key=f'claim:{newest.pk}:tag')
        self.assertEqual((stored.title, stored.expires_at), ('新标签2', expiry_before))
        stale = clients[2].post(f'/api/admin/club-claims/{newest.pk}/review-tag/',
            {'tag_reviewed':True,'expected_tag':'新标签2'},format='json')
        self.assertEqual(stale.status_code,409)
        visible = ok(clients[1].get(f'/api/users/escorts/{accounts[0].pk}/'))['display_tags']
        self.assertEqual([tag['title'] for tag in visible], ['新标签1','新标签0','海洋搭子'])
        self.assertEqual(ok(clients[2].get('/api/admin/club-claims/', {'needs_tag_review':'1'}))['total'],1)
        self.assertEqual(ok(clients[2].get('/api/admin/dashboard/stats'))['pending_tag_review_total'],1)
        notices = ok(clients[0].get('/api/messages/'))['messages']
        self.assertEqual(len([item for item in notices if item['title']=='标签暂停展示']),1)
        final_tag = '清海搭子'
        if os.environ.get('PILOT_TAG_REVIEW_CONCURRENT') == '1':
            # A provider revision lands while the admin holds the old wording.
            ok(clients[0].patch(f'/api/club/claims/{newest.pk}/', {'details':{'tag':'云海搭子'}}, format='json'))
            stale_review = clients[2].post(f'/api/admin/club-claims/{newest.pk}/review-tag/',
                {'tag_reviewed':True,'expected_tag':'清海搭子'}, format='json')
            self.assertEqual(stale_review.status_code,409)
            ok(clients[2].post(f'/api/admin/club-claims/{newest.pk}/review-tag/',
                {'tag_reviewed':True,'expected_tag':'云海搭子'}, format='json'))
            final_tag = '云海搭子'
        else:
            ok(clients[2].post(f'/api/admin/club-claims/{newest.pk}/review-tag/',
                {'tag_reviewed':True,'expected_tag':'清海搭子'},format='json'))
        self.assertFalse(ok(clients[0].get(f'/api/club/claims/{newest.pk}/'))['tag_revision_submitted'])
        newest_tag = MemberTag.objects.get(event_key=f'claim:{newest.pk}:tag')
        self.assertEqual((newest_tag.title,newest_tag.expires_at),(final_tag,expiry_before))
        self.assertEqual([tag['title'] for tag in ok(clients[1].get(f'/api/users/escorts/{accounts[0].pk}/'))['display_tags']],
            [final_tag,'新标签1','新标签0'])
        self.assertEqual(ok(clients[2].get('/api/admin/dashboard/stats'))['pending_tag_review_total'],0)
        # Expiry is a business state even if a previously suspended TAG was edited.
        ok(clients[2].post(f'/api/admin/club-claims/{newest.pk}/suspend-tag/',
            {'reason':'需要重新核实','expected_tag':final_tag},format='json'))
        ok(clients[0].patch(f'/api/club/claims/{newest.pk}/', {'details':{'tag':'蓝海搭子'}},format='json'))
        expired_at = timezone.now() - timedelta(seconds=1)
        RewardClaim.objects.filter(pk=newest.pk).update(expires_at=expired_at)
        MemberTag.objects.filter(pk=newest_tag.pk).update(expires_at=expired_at)
        expired = ok(clients[0].get(f'/api/club/claims/{newest.pk}/'))
        self.assertTrue(expired['tag_expired'])
        self.assertFalse(expired['tag_editable'])
        self.assertTrue(ok(clients[2].get(f'/api/admin/club-claims/{newest.pk}/'))['tag_expired'])
        self.assertEqual(ok(clients[2].get('/api/admin/club-claims/', {'needs_tag_review':'1'}))['total'],0)
        self.assertEqual(clients[2].post(f'/api/admin/club-claims/{newest.pk}/review-tag/',
            {'tag_reviewed':True,'expected_tag':'蓝海搭子'},format='json').status_code,400)
        self.assertNotIn('清海搭子',[item['title'] for item in ok(clients[1].get(f'/api/users/escorts/{accounts[0].pk}/'))['display_tags']])
        # Model expiry on the real issued records in the isolated database;
        # the API continues to use its real clock and filtering logic.
        MemberTag.objects.filter(account=accounts[0]).update(expires_at=timezone.now()-timedelta(seconds=1))
        self.assertEqual(ok(clients[0].get('/api/users/escorts/me/'))['display_tags'], [])
        self.assertEqual(ok(clients[1].get(f'/api/users/escorts/{accounts[0].pk}/'))['display_tags'], [])