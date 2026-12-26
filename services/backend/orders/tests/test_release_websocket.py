from unittest.mock import AsyncMock, patch

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from channels.db import database_sync_to_async
from channels.testing import WebsocketCommunicator
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from config.asgi import application
from orders.tests.factories import make_provider, make_console_user
from orders.tests.factories import make_order, make_user


STORE_HEADERS = [(b'host', b'sl.esports.club')]


@override_settings(CHANNEL_LAYERS={'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}})
class ReleaseWebSocketTest(TransactionTestCase):
    databases = {'default', 'store_b'}

    @override_settings(WALLET_HUNDREDTHS_API_ENABLED=True)
    def test_queued_order_amounts_refresh_across_wallet_contract_changes(self):
        from orders.models import OrderProvider
        from orders.notifier import _notify_order_update
        from wallet.models import SystemConfig, WALLET_COIN_UNITS_KEY

        boss, provider, staff = make_user(), make_provider(), make_console_user(['order:view'])
        boss_account, provider_account, staff_account = [
            get_or_create_account_for_legacy_user(user) for user in (boss, provider, staff)
        ]
        staff.admin_membership.account = staff_account
        staff.admin_membership.save(update_fields=['account'])
        order = make_order(boss, provider=provider, customer_account=boss_account, provider_account=provider_account,
                           business_cycle=boss_account.business_cycle, amount=1270, dispatch_route='STAFF',
                           status='PENDING', payment_status='PAID', reject_count=2)
        OrderProvider.objects.create(order=order, provider=provider, provider_account=provider_account,
                                     provider_business_cycle=provider_account.business_cycle)
        tokens = [issue_account_tokens(account)[0] for account in (boss_account, provider_account, staff_account)]
        refresh = {'id': order.pk, 'status': 'PENDING'}
        staff_refresh = {**refresh, 'dispatch_route': 'STAFF', 'payment_status': 'PAID', 'reject_count': 2}

        def capture():
            with patch('orders.notifier.get_channel_layer') as get_layer:
                send = get_layer.return_value.group_send = AsyncMock()
                _notify_order_update(order)
            return [call.args for call in send.await_args_list]

        async def verify():
            sockets = [WebsocketCommunicator(application, f'/ws/orders/?token={token}', headers=STORE_HEADERS)
                       for token in tokens]
            for socket in sockets:
                self.assertTrue((await socket.connect())[0])
            try:
                pending_tenths = await database_sync_to_async(capture)()
                self.assertEqual([event['data']['amount'] for _, event in pending_tenths], [1270] * 3)
                await SystemConfig.objects.aupdate_or_create(key=WALLET_COIN_UNITS_KEY, defaults={'value': '100'})

                async def deliver(pending):
                    for group, event in pending:
                        await get_channel_layer().group_send(group, event)
                    events = [await socket.receive_json_from() for socket in sockets]
                    self.assertEqual([event['type'] for event in events], ['order_status_update'] * 3)
                    return [event['data'] for event in events]

                self.assertEqual(await deliver(pending_tenths), [refresh, refresh, staff_refresh])

                pending_hundredths = await database_sync_to_async(capture)()
                for payload in await deliver(pending_hundredths):
                    self.assertEqual((payload['amount'], payload['coin_units_per_coin']), (12700, 100))

                with override_settings(WALLET_HUNDREDTHS_API_ENABLED=False):
                    self.assertEqual(await deliver(pending_hundredths), [refresh, refresh, staff_refresh])
                    for payload in await deliver(await database_sync_to_async(capture)()):
                        self.assertEqual(payload['amount'], 1270)
                        self.assertNotIn('coin_units_per_coin', payload)
            finally:
                for socket in sockets:
                    await socket.disconnect()

        async_to_sync(verify)()

    def test_real_completed_order_notification_renders_deadline_before_delivery(self):
        user = make_provider()
        account = get_or_create_account_for_legacy_user(user)
        boss = make_user()
        boss_account = get_or_create_account_for_legacy_user(boss)
        order = make_order(boss, provider=user, customer_account=boss_account,
                           provider_account=account, status='COMPLETED',
                           completed_at=timezone.now())
        from orders.models import OrderProvider
        OrderProvider.objects.create(order=order, provider=user, provider_account=account,
            provider_business_cycle=account.business_cycle)
        token, _ = issue_account_tokens(account)

        async def verify():
            from orders.notifier import _notify_order_update
            socket = WebsocketCommunicator(application, f'/ws/orders/?token={token}', headers=STORE_HEADERS)
            self.assertTrue((await socket.connect())[0])
            try:
                await database_sync_to_async(_notify_order_update)(order)
                event = await socket.receive_json_from()
                self.assertEqual(event['type'], 'order_status_update')
                self.assertEqual(event['data']['id'], order.pk)
                self.assertIsInstance(event['data']['aftersale_deadline'], str)
                self.assertEqual(event['data']['status'], 'COMPLETED')
                await socket.send_json_to({'type': 'ping'})
                self.assertEqual(await socket.receive_json_from(), {'type': 'pong'})
            finally:
                await socket.disconnect()

        async_to_sync(verify)()

    def test_order_provider_refresh_skips_locking_order_serializer(self):
        from orders.models import OrderProvider
        from orders.notifier import notify_order_update
        from orders.serializers import OrderSerializer
        providers = [make_provider(), make_provider()]
        accounts = [get_or_create_account_for_legacy_user(user) for user in providers]
        boss = make_user()
        boss_account = get_or_create_account_for_legacy_user(boss)
        staff = make_console_user(['order:view'])
        staff_account = get_or_create_account_for_legacy_user(staff)
        staff.admin_membership.account = staff_account
        staff.admin_membership.save(update_fields=['account'])
        outsider = get_or_create_account_for_legacy_user(make_provider())
        order = make_order(boss, provider=providers[0], customer_account=boss_account,
            provider_account=accounts[0], business_cycle=boss_account.business_cycle,
            status='IN_SERVICE', payment_status='PARTIALLY_REFUNDED', in_service_at=timezone.now())
        for user, account in zip(providers, accounts, strict=True):
            OrderProvider.objects.create(order=order, provider=user, provider_account=account,
                provider_business_cycle=account.business_cycle,
                released_at=order.in_service_at if account == accounts[0] else None)
        tokens = [issue_account_tokens(account)[0] for account in (*accounts, boss_account, staff_account, outsider)]
        provider_ids = {account.pk for account in accounts}
        render = OrderSerializer.to_representation

        def without_provider_snapshot(serializer, instance):
            account = getattr(serializer.context.get('request'), 'account', None)
            self.assertNotIn(getattr(account, 'pk', None), provider_ids)
            return render(serializer, instance)

        async def verify():
            sockets = [WebsocketCommunicator(application, f'/ws/orders/?token={token}', headers=STORE_HEADERS)
                       for token in tokens]
            for socket in sockets:
                self.assertTrue((await socket.connect())[0])
            try:
                with patch.object(OrderSerializer, 'to_representation', new=without_provider_snapshot):
                    await database_sync_to_async(notify_order_update)(order, refresh_providers=True)
                for socket in sockets[:2]:
                    self.assertEqual(await socket.receive_json_from(), {
                        'type': 'order_status_update', 'data': {'id': order.pk, 'status': 'IN_SERVICE'},
                    })
                for socket in sockets[2:4]:
                    event = await socket.receive_json_from()
                    self.assertEqual(event['type'], 'order_status_update')
                    self.assertEqual((event['data']['id'], event['data']['payment_status']),
                                     (order.pk, 'PARTIALLY_REFUNDED'))
                    self.assertIn('aftersale_deadline', event['data'])
                self.assertTrue(await sockets[4].receive_nothing(timeout=0.2))
            finally:
                for socket in sockets:
                    await socket.disconnect()

        async_to_sync(verify)()

    def test_real_account_can_connect_receive_updates_and_ping_on_both_routes(self):
        account = get_or_create_account_for_legacy_user(make_provider())
        token, _ = issue_account_tokens(account)

        async def verify():
            for path in ('/ws/orders/',):
                socket = WebsocketCommunicator(application, f'{path}?token={token}', headers=STORE_HEADERS)
                connected, _ = await socket.connect()
                self.assertTrue(connected)
                try:
                    await socket.send_json_to({'type': 'ping'})
                    self.assertEqual(await socket.receive_json_from(), {'type': 'pong'})
                    await get_channel_layer().group_send(f'account_{account.pk}', {
                        'type': 'order_status_update', 'data': {'order_id': 123, 'status': 'COMPLETED'},
                        'recipient_account_id': account.pk, 'recipient_business_cycle': account.business_cycle,
                    })
                    self.assertEqual(await socket.receive_json_from(), {
                        'type': 'order_status_update', 'data': {'order_id': 123, 'status': 'COMPLETED'},
                    })
                finally:
                    await socket.disconnect()

        async_to_sync(verify)()

    def test_anonymous_socket_is_rejected(self):
        async def verify():
            socket = WebsocketCommunicator(application, '/ws/orders/', headers=STORE_HEADERS)
            connected, _ = await socket.connect()
            self.assertFalse(connected)
            await socket.disconnect()

        async_to_sync(verify)()

    @override_settings(CHANNEL_LAYERS={'default': {
        'BACKEND': 'stores.channels.StoreChannelLayer',
        'CONFIG': {'backend': 'channels.layers.InMemoryChannelLayer'},
    }})
    def test_cross_store_socket_subscription_and_broadcast_isolation(self):
        from stores.context import store_context
        from stores.models import Store

        store_a = Store.objects.get(slug='shenglang')
        store_b, _ = Store.objects.get_or_create(
            slug='xinan',
            defaults={'name': '兴安电竞', 'entity_prefix': 'XA', 'database_alias': 'store_b',
                      'status': Store.Status.ACTIVE, 'initialized_at': timezone.now()},
        )
        with store_context(store_a):
            account_a = get_or_create_account_for_legacy_user(make_user())
            token_a = issue_account_tokens(account_a)[0]
        with store_context(store_b):
            account_b = get_or_create_account_for_legacy_user(make_user())
            token_b = issue_account_tokens(account_b)[0]

        async def verify():
            wrong_host = WebsocketCommunicator(
                application, f'/ws/orders/?token={token_a}', headers=[(b'host', b'xa.esports.club')])
            connected, code = await wrong_host.connect()
            self.assertFalse(connected)
            self.assertEqual(code, 4401)
            await wrong_host.disconnect()

            wrong_header = WebsocketCommunicator(
                application, f'/ws/orders/?token={token_a}',
                headers=[(b'host', b'sl.esports.club'), (b'x-store-slug', b'xinan')])
            connected, _ = await wrong_header.connect()
            self.assertFalse(connected)
            await wrong_header.disconnect()

            cross_b = WebsocketCommunicator(
                application, f'/ws/orders/?token={token_b}', headers=STORE_HEADERS)
            connected, _ = await cross_b.connect()
            self.assertFalse(connected)
            await cross_b.disconnect()

            socket = WebsocketCommunicator(
                application, f'/ws/orders/?token={token_a}', headers=STORE_HEADERS)
            connected, _ = await socket.connect()
            self.assertTrue(connected)
            try:
                await socket.send_json_to({'type': 'subscribe', 'group': 'club_bosses', 'store_slug': 'xinan'})
                await socket.send_json_to({'type': 'join', 'group': 'providers', 'store': 'xinan'})
                self.assertTrue(await socket.receive_nothing(timeout=0.3))

                async with store_context(store_a):
                    await get_channel_layer().group_send('club_bosses', {'type': 'club_feed_update', 'data': {}})
                self.assertEqual(await socket.receive_json_from(timeout=3), {'type': 'club_feed_update', 'data': {}})

                async with store_context(store_b):
                    layer = get_channel_layer()
                    await layer.group_send('club_bosses', {'type': 'club_feed_update', 'data': {}})
                    await layer.group_send(f'account_{account_b.pk}', {
                        'type': 'club_feed_update', 'data': {}})
                self.assertTrue(await socket.receive_nothing(timeout=0.4))

                async with store_context(store_a):
                    await get_channel_layer().group_send('club_bosses', {'type': 'club_feed_update', 'data': {}})
                self.assertEqual(await socket.receive_json_from(timeout=3), {'type': 'club_feed_update', 'data': {}})
            finally:
                await socket.disconnect()

        async_to_sync(verify)()

    def test_staff_order_broadcast_requires_order_view_permission(self):
        for permissions in (['order:view'], ['chat:view']):
            user = make_console_user(permissions)
            account = get_or_create_account_for_legacy_user(user)
            membership = user.admin_membership
            membership.account = account
            membership.save(update_fields=['account'])
            token, _ = issue_account_tokens(account)

            async def verify():
                socket = WebsocketCommunicator(application, f'/ws/orders/?token={token}', headers=STORE_HEADERS)
                connected, _ = await socket.connect()
                self.assertTrue(connected)
                try:
                    await get_channel_layer().group_send('operators', {
                        'type': 'order_status_update', 'data': {'id': 123},
                    })
                    if 'order:view' in permissions:
                        self.assertEqual((await socket.receive_json_from())['data'], {'id': 123})
                    else:
                        self.assertTrue(await socket.receive_nothing(timeout=0.1))
                finally:
                    await socket.disconnect()

            async_to_sync(verify)()

    def test_chat_broadcasts_require_current_chat_permission_and_membership(self):
        from chat.models import ChatSession, ChatMessage
        for permissions in (['chat:view'], ['order:view']):
            user = make_console_user(permissions)
            account = get_or_create_account_for_legacy_user(user)
            membership = user.admin_membership
            membership.account = account
            membership.save(update_fields=['account'])
            owner = make_provider()
            session = ChatSession.objects.create(user=owner, account=get_or_create_account_for_legacy_user(owner))
            session.claimed_by_id = account.pk
            session.save(update_fields=['claimed_by_id'])
            message = ChatMessage.objects.create(session=session, content='仅会话读者可见')
            token, _ = issue_account_tokens(account)

            async def verify():
                socket = WebsocketCommunicator(application, f'/ws/orders/?token={token}', headers=STORE_HEADERS)
                self.assertTrue((await socket.connect())[0])
                try:
                    for event_type in ('chat_message', 'chat_session_update'):
                        event = {'type': event_type, 'data': {'session_id': session.pk, 'message': {'id': message.pk}}}
                        await get_channel_layer().group_send('operators', event)
                        if 'chat:view' in permissions:
                            self.assertEqual((await socket.receive_json_from())['data']['session_id'], session.pk)
                        else:
                            self.assertTrue(await socket.receive_nothing(timeout=0.1))
                    # A connection made before revocation must not retain access.
                    membership.is_active = False
                    await database_sync_to_async(membership.save)(update_fields=['is_active'])
                    for index, event_type in enumerate(('chat_message', 'chat_session_update')):
                        await get_channel_layer().group_send('operators', {
                            'type': event_type, 'data': {'session_id': session.pk, 'message': {'id': message.pk}},
                        })
                        if index == 0:
                            self.assertEqual(await socket.receive_output(), {'type': 'websocket.close', 'code': 4401})
                        else:
                            self.assertTrue(await socket.receive_nothing(timeout=0.1))
                finally:
                    await socket.disconnect()

            async_to_sync(verify)()

    def test_chat_images_get_recipient_scoped_capabilities_and_wrong_owner_is_blocked(self):
        from chat.models import ChatSession, ChatMessage
        from django.core import signing
        from common.private_media import SALT
        owner = make_provider()
        account = get_or_create_account_for_legacy_user(owner)
        other = get_or_create_account_for_legacy_user(make_provider())
        session = ChatSession.objects.create(user=owner, account=account)
        message = ChatMessage.objects.create(session=session, image='chat/ws.png', content_type='IMAGE')
        tokens = [issue_account_tokens(item)[0] for item in (account, other)]

        async def verify():
            sockets = [WebsocketCommunicator(application, f'/ws/orders/?token={token}', headers=STORE_HEADERS) for token in tokens]
            try:
                for socket in sockets:
                    self.assertTrue((await socket.connect())[0])
                for item in (account, other):
                    await get_channel_layer().group_send(f'account_{item.pk}', {
                        'type': 'chat_message', 'data': {'session_id': session.pk, 'message': {'id': message.pk},
                            'recipient_business_cycle': item.business_cycle},
                    })
                payload = (await sockets[0].receive_json_from())['data']['message']
                self.assertEqual(payload['id'], message.pk)
                ticket = payload['image_url'].strip('/').split('/')[-1]
                self.assertEqual(signing.loads(ticket, salt=SALT)['account'], account.pk)
                self.assertTrue(await sockets[1].receive_nothing(timeout=0.1))
            finally:
                for socket in sockets:
                    await socket.disconnect()

        async_to_sync(verify)()


@override_settings(
    LOGIN_OTP_REQUIRED=True,
    CHANNEL_LAYERS={'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}},
)
class OtpReleaseWebSocketTest(TransactionTestCase):
    def enrolled_account(self, staff=False):
        from club_accounts.models import OtpCredential
        from club_accounts.otp import encrypt_secret
        user = make_console_user(['order:view']) if staff else make_provider()
        account = get_or_create_account_for_legacy_user(user)
        if staff:
            membership = user.admin_membership
            membership.account = account
            membership.save(update_fields=['account'])
        credential = OtpCredential.objects.create(
            account=account, secret_ciphertext=encrypt_secret('JBSWY3DPEHPK3PXP'),
        )
        token, _ = issue_account_tokens(account, otp_verified=True)
        return account, credential, token

    def test_enrolled_staff_and_provider_can_connect_and_keep_heartbeat(self):
        for staff in (False, True):
            account, _, token = self.enrolled_account(staff=staff)

            async def verify():
                for path in ('/ws/orders/',):
                    socket = WebsocketCommunicator(application, f'{path}?token={token}', headers=STORE_HEADERS)
                    connected, _ = await socket.connect()
                    self.assertTrue(connected)
                    try:
                        await socket.send_json_to({'type': 'ping'})
                        self.assertEqual(await socket.receive_json_from(), {'type': 'pong'})
                        await get_channel_layer().group_send(f'account_{account.pk}', {
                            'type': 'order_status_update', 'data': {'id': 123},
                            'recipient_account_id': account.pk, 'recipient_business_cycle': account.business_cycle,
                        })
                        self.assertEqual((await socket.receive_json_from())['data'], {'id': 123})
                    finally:
                        await socket.disconnect()

            async_to_sync(verify)()

    def test_otp_version_change_closes_existing_socket_and_rejects_old_token(self):
        import uuid
        from club_accounts.models import OtpCredential
        _, credential, token = self.enrolled_account()

        async def verify():
            socket = WebsocketCommunicator(application, f'/ws/orders/?token={token}', headers=STORE_HEADERS)
            self.assertTrue((await socket.connect())[0])
            try:
                await database_sync_to_async(
                    OtpCredential.objects.filter(pk=credential.pk).update,
                )(version=uuid.uuid4())
                await socket.send_json_to({'type': 'ping'})
                self.assertEqual(await socket.receive_output(), {'type': 'websocket.close', 'code': 4401})
            finally:
                await socket.disconnect()
            stale = WebsocketCommunicator(application, f'/ws/orders/?token={token}', headers=STORE_HEADERS)
            self.assertFalse((await stale.connect())[0])
            await stale.disconnect()

        async_to_sync(verify)()

    def test_password_only_token_cannot_connect_when_otp_is_required(self):
        account, _, _ = self.enrolled_account()
        with override_settings(LOGIN_OTP_REQUIRED=False):
            token, _ = issue_account_tokens(account)

        async def verify():
            socket = WebsocketCommunicator(application, f'/ws/orders/?token={token}', headers=STORE_HEADERS)
            self.assertFalse((await socket.connect())[0])
            await socket.disconnect()

        async_to_sync(verify)()

    def test_boss_socket_does_not_require_staff_otp_claims(self):
        from orders.tests.factories import make_user
        account = get_or_create_account_for_legacy_user(make_user())
        token, _ = issue_account_tokens(account)

        async def verify():
            socket = WebsocketCommunicator(application, f'/ws/orders/?token={token}', headers=STORE_HEADERS)
            self.assertTrue((await socket.connect())[0])
            try:
                await socket.send_json_to({'type': 'ping'})
                self.assertEqual(await socket.receive_json_from(), {'type': 'pong'})
            finally:
                await socket.disconnect()

        async_to_sync(verify)()
