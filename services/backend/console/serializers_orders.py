"""后台订单相关的序列化器。

从 console/serializers.py 按领域切出（第 13 轮）；import 路径由 console/serializers.py 保持不变。
"""

from django.db.models import Q
from django.utils import timezone
from identifiers.serializers import EntityNumberModelSerializer
from orders.models import Order, OrderProvider, OrderStatusLog
from rest_framework import serializers
from stores.conf import settings
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from wallet.settlement_display import OrderSettlementListSerializer

class AdminOrderProviderSerializer(EntityNumberModelSerializer):
    provider = serializers.PrimaryKeyRelatedField(
        source='provider_account',
        read_only=True,
    )
    provider_name = serializers.SerializerMethodField()
    expected_income = serializers.SerializerMethodField()
    transferable_income = serializers.SerializerMethodField()
    precise_income = serializers.SerializerMethodField()

    def to_representation(self, obj):
        data = super().to_representation(obj)
        dual = self._dual_hourly_income(obj)
        if dual is not None:
            data.update(expected_income=dual.expected_income,
                        settled_at=self.fields['settled_at'].to_representation(dual.posted_at) if dual.posted_at else None)
        from wallet.reporting import dual_full_waiver_amounts, dual_full_waiver_seat, read_dual_full_waiver
        waiver = read_dual_full_waiver(obj.order, self.context)
        if waiver is not None:
            amounts = dual_full_waiver_amounts(dual_full_waiver_seat(waiver[1], obj) is not None)
            data.update(expected_income=amounts['expected_income'], precise_income=amounts, settled_at=None)
        from orders.segment_financial_capture import transfer_income_pending
        if transfer_income_pending(obj.order, obj.provider_account_id, cache=self.context.get('_transfer_pending_cache')):
            for field in ('provider_income', 'expected_income', 'transferable_income'):
                data[field] = None
        return data

    def get_expected_income(self, obj):
        from wallet.reporting import assignment_expected_income
        return assignment_expected_income(obj)

    def _dual_hourly_income(self, obj):
        from wallet.dual_hourly_display import for_order as dual_hourly_display
        dual = dual_hourly_display(obj.order)
        return dual.person(obj.provider_account_id, obj.provider_id) if dual else None

    def get_precise_income(self, obj):
        from wallet.settlement_display import precise_provider_income
        dual = self._dual_hourly_income(obj)
        if dual is not None:
            return dual.amounts()
        return precise_provider_income(obj.order, obj.provider_account_id, obj.provider_id, include_addons=False)

    def get_transferable_income(self, obj):
        if getattr(settings, 'VIP_SAFE_BOX_SUBSIDY_ENABLED', False):
            from orders.models import OrderPlatformSubsidyShare
            share = OrderPlatformSubsidyShare.objects.filter(assignment=obj).first()
            if share:
                from wallet.reporting import assignment_platform_subsidy
                amount = assignment_platform_subsidy(obj, order=obj.order)
                return None if amount is None else max(0, amount - share.retained_amount) if not obj.released_at else 0
        return self.get_expected_income(obj)
    commission_type_display = serializers.CharField(
        source='get_commission_type_display', read_only=True
    )

    class Meta:
        model = OrderProvider
        fields = [
            'id', 'provider', 'provider_name', 'provider_name_snapshot',
            'commission_type', 'commission_type_display',
            'commission_rate', 'commission_fixed',
            'settlement_base', 'provider_income', 'expected_income', 'precise_income', 'transferable_income',
            'settled_at', 'released_at', 'created_at',
        ]

    def get_provider_name(self, obj):
        if obj.provider_account_id:
            profile = getattr(obj.provider_account, 'escort_profile', None)
            return (profile.display_name if profile else '') or obj.provider_name_snapshot or obj.provider_account.nickname or obj.provider_account.username
        return obj.provider_name_snapshot or ''


class AdminOrderSerializer(EntityNumberModelSerializer):
    prestart_handoff_available = serializers.SerializerMethodField()
    native_wallet_transfer = serializers.SerializerMethodField()
    prestart_handoffs = serializers.SerializerMethodField()
    prestart_legacy_minimum = serializers.SerializerMethodField()
    original_attribution = serializers.SerializerMethodField()
    service_item = serializers.PrimaryKeyRelatedField(source='service', read_only=True)
    order_source = serializers.CharField(read_only=True, allow_null=True)
    source_order_no = serializers.CharField(source='source_order.order_no', read_only=True, default='')
    refund_day_amount = serializers.IntegerField(source='_refund_day_amount', read_only=True, default=None, allow_null=True)
    refund_day_count = serializers.IntegerField(source='_refund_day_count', read_only=True, default=None, allow_null=True)
    refund_day_latest = serializers.DateTimeField(source='_refund_day_latest', read_only=True, default=None, allow_null=True)
    settlement_status = serializers.SerializerMethodField()
    precise_income = serializers.SerializerMethodField()
    team_progress = serializers.SerializerMethodField()
    application_progress = serializers.SerializerMethodField()
    settlement_store_funding = serializers.SerializerMethodField()
    settlement_addon_contribution = serializers.SerializerMethodField()

    def get_precise_income(self, obj):
        from wallet.settlement_display import precise_order_income
        return precise_order_income(obj)

    def get_settlement_store_funding(self, obj):
        return obj.settlement_store_funding if obj.settled_at else None

    def get_settlement_addon_contribution(self, obj):
        return obj.settlement_addon_contribution if obj.settled_at else None

    def to_representation(self, obj):
        from orders.segment_financial_capture import prime_transfer_income_pending, transfer_income_pending
        pending_cache = self.context.get('_transfer_pending_cache')
        if pending_cache is not None and not self.context.get('_transfer_pending_primed'):
            page_rows = self.context.get('_page_order_rows')
            prime_transfer_income_pending(page_rows if page_rows is not None else [obj], pending_cache)
            self.context['_transfer_pending_primed'] = True
        data = super().to_representation(obj)
        if transfer_income_pending(obj, cache=pending_cache):
            from orders.models import OrderSegmentSettlementManifest
            if data['settlement_status'] != 'SETTLED' or not OrderSegmentSettlementManifest.objects.filter(
                    order=obj).filter(Q(legacy_wallet_cutover__isnull=False) |
                                      Q(plan__has_key='native_wallet_transfer')).exists():
                for field in ('provider_income', 'inviter_commission', 'shop_income'):
                    data[field] = None
        from orders.amount_contract import project_order_amounts
        data = project_order_amounts(data, self.context)
        from orders.precise_addon_store_funding import recorded_payment
        from orders.points_service_payment import uses_native_payment
        from orders.precise_discount_funding_release import negotiated_release
        from orders.segment_native_wallet import has_transfer
        from orders.staff_grab_funding import needs_shortfall_evidence
        precise = data.get('precise_income')
        funded_addon = bool(obj.settled_at and recorded_payment(obj))
        if (precise and data.get('coin_units_per_coin') == precise['coin_units_per_coin']
                and (uses_native_payment(obj) or has_transfer(obj) or funded_addon)):
            data.update(provider_income=precise['provider_income'], shop_income=precise['shop_income'])
        if funded_addon or needs_shortfall_evidence(obj) or (
                obj.settled_at and obj.payment_status == Order.PaymentStatus.PARTIALLY_REFUNDED and negotiated_release(obj)):
            retained = (precise or {}).get('settlement_store_funding')
            data['settlement_store_funding'] = None
            if retained is not None:
                units = data.get('coin_units_per_coin', LEGACY_COIN_UNITS)
                try:
                    data['settlement_store_funding'] = convert_coin_units(retained, COIN_HUNDREDTHS, units)
                except ValueError:
                    pass  # The exact amount is still available in precise_income.
        return data

    def get_prestart_handoff_available(self, obj):
        from orders.prestart_handoff import prestart_handoff_error
        if (not getattr(settings, 'PRESTART_HANDOFF_ENABLED', False)
                or obj.transfer_block_reason() or prestart_handoff_error(obj)):
            return False
        if obj.amount == 0 and getattr(obj, 'platform_subsidy', None):
            from orders.subsidy_wallet import requires_native_subsidy
            return not requires_native_subsidy(obj)
        return True

    def get_native_wallet_transfer(self, obj):
        if getattr(self.context.get('view'), 'action', None) != 'retrieve' or obj.service_transfer_error():
            return False
        from orders.points_native_transfer import eligible
        from orders.segment_native_wallet import requires_transfer_proof
        if (getattr(settings, 'SERVICE_POINTS_MYSQL_ENABLED', False)
                and getattr(settings, 'WALLET_HUNDREDTHS_API_ENABLED', False) and eligible(obj)):
            return not requires_transfer_proof(obj)
        from orders.precise_settlement_models import OrderPreciseSettlement
        from wallet.money import COIN_HUNDREDTHS
        return OrderPreciseSettlement.objects.filter(order=obj, coin_units_per_coin=COIN_HUNDREDTHS).exists()

    def get_prestart_legacy_minimum(self, obj):
        if (getattr(self.context.get('view'), 'action', None) != 'retrieve'
                or not self.get_prestart_handoff_available(obj)):
            return None
        from orders.prestart_handoff import legacy_minimum_status
        status = legacy_minimum_status(obj)
        if status.get('required'):
            from users.models import EscortLevel
            status['levels'] = list(EscortLevel.objects.filter(is_active=True).order_by('sort_order', 'pk')
                                    .values('id', 'name'))
        return status

    def get_original_attribution(self, obj):
        from django.conf import settings
        if not getattr(settings, 'ORIGINAL_ATTRIBUTION_ENABLED', False) or getattr(self.context.get('view'), 'action', None) != 'retrieve':
            return None
        from orders.models import OrderOriginalAttribution, OrderOriginalShareTransfer
        row = OrderOriginalAttribution.objects.filter(order=obj).first()
        if not row:
            return None
        from common.private_media import private_media_url
        from orders.segment_reports import supports_detail as segment_reports_support, report_data as segment_report_data
        request = self.context.get('request')
        from console.permissions import get_account_permissions, is_console_account
        account = getattr(request, 'account', None)
        can_read_reports = bool(account and is_console_account(account) and 'report:view' in get_account_permissions(account))
        segment_reporting = bool(can_read_reports and segment_reports_support(obj))
        segments = [{'id': segment.pk, 'provider': segment.provider_account_id, 'slot': segment.slot,
                     'original_share': segment.original_share, 'accepted_at': segment.accepted_at,
                     'started_at': segment.started_at, 'released_at': segment.released_at,
                     'entry_image_url': private_media_url(self.context.get('request'), segment.entry_image) if segment.entry_image else '',
                     'completion_image_url': private_media_url(self.context.get('request'), segment.completion_image) if segment.completion_image else '',
                     'segment_report': segment_report_data(segment, request, staff=True) if segment_reporting else None}
                    for segment in row.segments.order_by('pk')]
        events = [{'id': event.pk, 'old_provider': event.previous_segment.provider_account_id,
                   'new_provider': event.next_segment.provider_account_id, 'original_share_before': event.original_share_before,
                   'retained_share': event.retained_share, 'transferred_share': event.transferred_share,
                   'agreement': event.agreement, 'operator': event.operator_id,
                   'operator_name': event.operator.nickname or event.operator.username, 'created_at': event.created_at}
                  for event in OrderOriginalShareTransfer.objects.filter(previous_segment__attribution=row)
                  .select_related('previous_segment', 'next_segment', 'operator').order_by('pk')]
        result = {'status': row.status, 'review_reason': row.review_reason, 'original_amount': row.original_amount,
                  'rounding_surplus': row.rounding_surplus, 'segments': segments, 'transfers': events}
        if getattr(settings, 'SEGMENT_ECONOMICS_CAPTURE_ENABLED', False):
            from orders.models import OrderSegmentFinancialCoverage, OrderSegmentFinancialSnapshot, OrderSegmentTransferBasis
            coverage = OrderSegmentFinancialCoverage.objects.filter(attribution=row).first()
            if coverage:
                result['financial_capture'] = {'status': coverage.status, 'review_reason': coverage.review_reason,
                    'deal_amount': coverage.deal_amount, 'source': coverage.source,
                    'segments': [{'segment': snapshot.segment_id,
                        'provider': snapshot.segment.provider_account_id,
                        'incoming_basis': snapshot.incoming_basis, 'retained_basis': snapshot.retained_basis,
                        'commission_type': snapshot.commission_type, 'commission_rate': snapshot.commission_rate,
                        'commission_fixed': snapshot.commission_fixed, 'fixed_rule_total': snapshot.fixed_rule_total,
                        'commission_source': snapshot.commission_source, 'income_at_entry': snapshot.income_at_entry}
                        for snapshot in OrderSegmentFinancialSnapshot.objects.filter(segment__attribution=row)
                        .select_related('segment').order_by('segment__pk')],
                    'transfers': [{'id': allocation.pk,
                        'old_provider': allocation.transfer.previous_segment.provider_account_id,
                        'new_provider': allocation.transfer.next_segment.provider_account_id,
                        'new_segment': allocation.transfer.next_segment_id,
                        'basis_before': allocation.basis_before, 'retained_basis': allocation.retained_basis,
                        'transferred_basis': allocation.transferred_basis,
                        'fixed_fee_store_shortfall': allocation.fixed_fee_store_shortfall,
                        'remainder_numerator': allocation.remainder_numerator,
                        'remainder_denominator': allocation.transfer.original_share_before}
                        for allocation in OrderSegmentTransferBasis.objects.filter(transfer__previous_segment__attribution=row)
                        .select_related('transfer__previous_segment', 'transfer__next_segment').order_by('pk')]}
                from orders.staff_grab_level_commission import applies as uses_levels, payment_rules, verify_shares
                if uses_levels(obj) and getattr(self.context.get('view'), 'action', None) == 'retrieve':
                    from orders.settlement import SettlementError

                    financial = result['financial_capture']
                    try:
                        rules = verify_shares(obj, list(obj.providers.order_by('pk')), verify_segments=True)
                    except SettlementError:
                        rules = {}
                    pending = (obj.status == Order.Status.PENDING and obj.commission_allocation_pending
                               and not obj.provider_account_id and payment_rules(obj))
                    financial['commission_rule_status'] = 'VERIFIED' if rules else (
                        'PENDING' if pending else 'REVIEW')
                    for segment in financial['segments']:
                        segment['commission_rule'] = rules.get(segment['provider'], {}).get('rule')
        return result

    def get_prestart_handoffs(self, obj):
        from django.conf import settings
        if not getattr(settings, 'PRESTART_HANDOFF_ENABLED', False) or getattr(self.context.get('view'), 'action', None) != 'retrieve':
            return []
        return [{'id': item.pk, 'old_provider':item.old_provider_id, 'new_provider':item.new_provider_id,
                 'old_snapshot':item.old_snapshot, 'new_snapshot':item.new_snapshot, 'reason':item.reason,
                 'operator':item.operator_id, 'operator_name':item.operator.nickname or item.operator.username,
                 'created_at':item.created_at} for item in obj.prestart_handoffs.select_related('operator').order_by('pk')]

    def get_application_progress(self, obj):
        if (obj.status != Order.Status.PENDING or obj.dispatch_route != Order.DispatchRoute.PUBLIC
                or not obj.requires_boss_selection or not hasattr(obj, '_pending_applications')):
            return None
        return {'total': obj._pending_applications, 'waiting_partner': obj._waiting_partner_applications}

    def get_team_progress(self, obj):
        from club_accounts.models import ClubAccount
        from common.catalog_images import bounded_public_image_url
        from orders.team_progress import team_progress
        from stores.display import provider_display_name

        progress = team_progress(obj, for_display=True)
        if progress is None:
            return None
        ids = [member["id"] for member in progress["members"] if member["id"]]
        avatars = {
            pk: bounded_public_image_url(avatar or "")
            for pk, avatar in ClubAccount.objects.filter(
                pk__in=ids, account_type=ClubAccount.AccountType.PROVIDER
            ).values_list("pk", "avatar_url")
        }
        return {
            **progress,
            "members": [
                {
                    **member,
                    "display_name": provider_display_name(member["nickname"]),
                    "avatar_url": avatars.get(member["id"], ""),
                }
                for member in progress["members"]
            ],
        }
    settlement_review_reason = serializers.SerializerMethodField()

    def get_settlement_review_reason(self, obj):
        from wallet.settlement_display import legacy_customer_settlement_reason
        return legacy_customer_settlement_reason(obj)

    def get_settlement_status(self, obj):
        from wallet.dual_hourly_display import for_order as dual_hourly_display
        from wallet.reporting import read_dual_full_waiver
        from wallet.settlement_display import order_settlement_status
        waiver = read_dual_full_waiver(obj, self.context)
        if waiver is not None:
            return 'SETTLED' if waiver[1] else 'REVIEW'
        dual = dual_hourly_display(obj)
        if dual is not None:
            return dual.status
        return order_settlement_status(obj)
    can_aftersale = serializers.SerializerMethodField()
    service_action_block_reason = serializers.SerializerMethodField()
    refund_summary = serializers.SerializerMethodField()
    def get_service_action_block_reason(self, obj):
        return ('售后处理中，请先处理售后再结单或转单' if obj.status == Order.Status.IN_SERVICE
                and obj.completion_block_reason() else '')
    def get_can_aftersale(self,obj):
        from orders.refunds import can_request_aftersale
        return can_request_aftersale(obj)
    def get_refund_summary(self,obj):
        from orders.refunds import refund_summary, authorized_refund
        from .permissions import get_account_permissions
        account = getattr(self.context.get('request'),'account',None)
        if not hasattr(self, '_refund_visibility'):
            self._refund_visibility = (authorized_refund(account), 'order:view' in get_account_permissions(account))
        detailed, include_coupon_results = self._refund_visibility
        return refund_summary(obj,detailed=detailed,account=account,include_coupon_results=include_coupon_results,shared_cache=self.context)
    required_team_size = serializers.SerializerMethodField()

    def get_required_team_size(self, obj):
        from orders.team_rules import required_team_size
        return required_team_size(obj)
    provider_requirement=serializers.SerializerMethodField()
    def get_provider_requirement(self,obj):
        from users.qualifications import public_requirement
        return public_requirement(obj)
    aftersale_deadline = serializers.SerializerMethodField()
    aftersale_status = serializers.SerializerMethodField()
    aftersale_open_at = serializers.SerializerMethodField()
    def get_aftersale_deadline(self, obj):
        from engagement.confirmation import aftersale_deadline
        return aftersale_deadline(obj)
    def get_aftersale_status(self, obj):
        return next((row.status for row in self._aftersale_rows(obj)), '')

    def _aftersale_rows(self, obj):
        if not hasattr(obj, '_admin_aftersale_rows'):
            obj._admin_aftersale_rows = list(obj.aftersales.all())
        return obj._admin_aftersale_rows

    def get_aftersale_open_at(self, obj):
        opened = next((row.created_at for row in self._aftersale_rows(obj) if row.status == 'OPEN'), None)
        return serializers.DateTimeField().to_representation(opened) if opened else None

    customer = serializers.PrimaryKeyRelatedField(
        source='customer_account',
        read_only=True,
    )
    provider = serializers.PrimaryKeyRelatedField(
        source='provider_account',
        read_only=True,
    )
    inviter = serializers.PrimaryKeyRelatedField(
        source='inviter_account',
        read_only=True,
    )
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    payment_status_display = serializers.CharField(source='get_payment_status_display', read_only=True)
    escort_mode_display = serializers.CharField(source='get_escort_mode_display', read_only=True)
    customer_name = serializers.SerializerMethodField()
    customer_username = serializers.SerializerMethodField()
    customer_entity_no = serializers.SerializerMethodField()
    customer_nickname = serializers.SerializerMethodField()
    customer_phone = serializers.SerializerMethodField()
    provider_name = serializers.SerializerMethodField()
    inviter_name = serializers.SerializerMethodField()
    promotion_title = serializers.CharField(source='promotion.title', read_only=True)
    providers = AdminOrderProviderSerializer(many=True, read_only=True)
    staff_dispatch_actionable = serializers.SerializerMethodField()
    dispatch_assignment_allowed = serializers.SerializerMethodField()
    dispatch_message_allowed = serializers.SerializerMethodField()
    dispatch_message_unavailable_reason = serializers.SerializerMethodField()
    pending_deadline_expired = serializers.SerializerMethodField()

    def get_pending_deadline_expired(self, obj):
        return bool(obj.status == Order.Status.PENDING and obj.payment_status == Order.PaymentStatus.PAID
                    and obj.auto_cancel_at and obj.auto_cancel_at <= timezone.now())

    def _dispatch_message_error(self, obj):
        request = self.context.get('request')
        if not request or not getattr(request, 'account', None):
            return '订单状态待核对'
        cache = self.context.setdefault('_dispatch_message_eligibility', {})
        if obj.pk not in cache:
            from orders.dispatching import eligibility_error
            cache[obj.pk] = eligibility_error(obj)
        return cache[obj.pk]

    def get_dispatch_message_allowed(self, obj):
        return not self._dispatch_message_error(obj)

    def get_dispatch_message_unavailable_reason(self, obj):
        return self._dispatch_message_error(obj)

    def get_dispatch_assignment_allowed(self, obj):
        from orders.staff_dispatch_readiness import DIRECT_ASSIGNMENT_BLOCK
        return not DIRECT_ASSIGNMENT_BLOCK

    def get_staff_dispatch_actionable(self, obj):
        from orders.staff_dispatch_readiness import staff_queue_ready
        request = self.context.get('request')
        return bool(getattr(request, 'account', None) and staff_queue_ready(obj))

    class Meta:
        model = Order
        list_serializer_class = OrderSettlementListSerializer
        fields = [
            'provider_requirement',
            'id', 'order_no', 'service_item', 'status', 'status_display', 'payment_status', 'settled_at', 'settlement_status', 'settlement_review_reason', 'settlement_mode', 'dispatch_route', 'order_source', 'requires_boss_selection',
            'payment_status_display', 'escort_mode', 'escort_mode_display', 'provider_gender',
            'required_provider_count', 'required_team_size',
            'amount', 'refund_day_amount', 'refund_day_count', 'refund_day_latest', 'game_rounds', 'service_name_snapshot', 'gameplay_snapshot', 'roulette_result', 'is_gift_snapshot', 'source_order', 'source_order_no',
            'support_contact', 'support_contact_name_snapshot', 'responsible_staff', 'funding_confirmation',
            'unit_price_snapshot', 'customer', 'customer_name', 'customer_username', 'customer_entity_no',
            'customer_nickname', 'customer_phone', 'customer_phone_snapshot',
            'provider', 'provider_name', 'commission_type', 'commission_fixed', 'commission_override', 'commission_source', 'commission_rate', 'commission_allocation_pending', 'provider_income',
            'providers', 'team_progress', 'application_progress', 'prestart_handoff_available', 'prestart_handoffs',
            'prestart_legacy_minimum', 'native_wallet_transfer', 'original_attribution',
            'inviter', 'inviter_name', 'inviter_commission', 'shop_income',
            'settlement_store_funding', 'settlement_addon_contribution', 'precise_income',
            'original_amount', 'boss_discount', 'promo_discount', 'coupon_discount',
            'promotion', 'promotion_title',
            'remark', 'cancel_reason', 'reject_count', 'auto_cancel_at', 'pending_timeout_minutes', 'pending_deadline_expired', 'staff_dispatch_actionable', 'dispatch_assignment_allowed', 'dispatch_message_allowed', 'dispatch_message_unavailable_reason',
            'grabbed_at', 'in_service_at', 'completed_at', 'cancelled_at', 'refunded_at',
            'business_cycle', 'experience_kind', 'report_ready_at', 'consumption_ready_at', 'consumption_confirmed_at', 'aftersale_deadline', 'aftersale_status', 'aftersale_open_at', 'can_aftersale', 'service_action_block_reason', 'refund_summary',
            'created_at', 'updated_at',
        ]

    def get_customer_name(self, obj):
        customer = obj.customer_account if obj.customer_account_id else obj.customer
        return (customer.nickname or customer.username) if customer else ''

    def _customer_field(self, obj, field):
        customer = obj.customer_account if obj.customer_account_id else obj.customer
        return (getattr(customer, field, '') or '') if customer else ''

    def get_customer_username(self, obj):
        return self._customer_field(obj, 'username')

    def get_customer_entity_no(self, obj):
        from identifiers.services import get_entity_number
        customer = obj.customer_account if obj.customer_account_id else obj.customer
        return get_entity_number(customer) if customer else ''

    def get_customer_nickname(self, obj):
        return self._customer_field(obj, 'nickname')

    def get_customer_phone(self, obj):
        return self._customer_field(obj, 'phone')

    def get_provider_name(self, obj):
        if not obj.provider_account_id:
            return obj.provider_name_snapshot or ''
        profile = getattr(obj.provider_account, 'escort_profile', None)
        return (profile.display_name if profile else '') or obj.provider_name_snapshot or obj.provider_account.nickname or obj.provider_account.username

    def get_inviter_name(self, obj):
        if not obj.inviter_account_id:
            return ''
        return obj.inviter_account.nickname or obj.inviter_account.username


class AdminOrderProviderIdentitySerializer(AdminOrderProviderSerializer):
    provider_no = serializers.SerializerMethodField()
    provider_username = serializers.SerializerMethodField()
    provider_identity_source = serializers.SerializerMethodField()

    class Meta(AdminOrderProviderSerializer.Meta):
        fields = [*AdminOrderProviderSerializer.Meta.fields, 'provider_no', 'provider_username', 'provider_identity_source']

    def get_provider_no(self, obj):
        return _order_provider_identity(obj)['provider_no']

    def get_provider_username(self, obj):
        return _order_provider_identity(obj)['provider_username']

    def get_provider_identity_source(self, obj):
        return _order_provider_identity(obj)['provider_identity_source']


class AdminOrderWithIdentitySerializer(AdminOrderSerializer):
    providers = AdminOrderProviderIdentitySerializer(many=True, read_only=True)
    provider_no = serializers.SerializerMethodField()
    provider_username = serializers.SerializerMethodField()
    provider_identity_source = serializers.SerializerMethodField()

    class Meta(AdminOrderSerializer.Meta):
        fields = [*AdminOrderSerializer.Meta.fields, 'provider_no', 'provider_username', 'provider_identity_source']

    def get_provider_no(self, obj):
        return _order_provider_identity(obj)['provider_no']

    def get_provider_username(self, obj):
        return _order_provider_identity(obj)['provider_username']

    def get_provider_identity_source(self, obj):
        return _order_provider_identity(obj)['provider_identity_source']


class AdminOrderDetailSerializer(AdminOrderWithIdentitySerializer):
    reservation_origin = serializers.SerializerMethodField()
    negotiation_continuation_supported = serializers.SerializerMethodField()
    early_completion_hours = serializers.SerializerMethodField()

    def get_early_completion_hours(self, obj):
        from orders.early_completion_hours import detail_summary
        return detail_summary(obj)

    def get_negotiation_continuation_supported(self, obj):
        # Capability, not an authorization or eligibility decision: the
        # mutation rechecks the receipt and currently active participants.
        return True

    def get_reservation_origin(self, obj):
        from django.core.exceptions import ObjectDoesNotExist
        from orders.serializers import reservation_origin
        try:
            return reservation_origin(obj.reservation)
        except ObjectDoesNotExist:
            return None

    class Meta(AdminOrderWithIdentitySerializer.Meta):
        fields = [*AdminOrderWithIdentitySerializer.Meta.fields, 'game_region', 'game_nickname', 'game_uid',
                  'reservation_origin', 'negotiation_continuation_supported', 'early_completion_hours']


class AdminOrderLogSerializer(EntityNumberModelSerializer):
    operator = serializers.PrimaryKeyRelatedField(
        source='operator_account',
        read_only=True,
    )
    action_display = serializers.CharField(source='get_action_display', read_only=True)
    operator_name = serializers.SerializerMethodField()

    class Meta:
        model = OrderStatusLog
        fields = [
            'id', 'action', 'action_display', 'from_status', 'to_status',
            'operator', 'operator_name', 'reason', 'created_at',
        ]

    def get_operator_name(self, obj):
        if not obj.operator_account_id:
            return '系统'
        return obj.operator_account.nickname or obj.operator_account.username


def _order_provider_identity(obj):
    identity = obj.provider_account if obj.provider_account_id else obj.provider if obj.provider_id else None
    profile = getattr(identity, 'escort_profile', None) if identity else None
    return {
        'provider_no': (profile.escort_no or '') if profile else '',
        'provider_username': (identity.username or '') if identity else '',
        'provider_identity_source': 'ACCOUNT' if obj.provider_account_id else 'LEGACY' if obj.provider_id else '',
    }
