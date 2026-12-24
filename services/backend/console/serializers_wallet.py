"""后台钱包、流水、报单与提现的序列化器。

从 console/serializers.py 按领域切出（第 13 轮）；import 路径由 console/serializers.py 保持不变。
"""

from common.media import build_media_url
from identifiers.serializers import EntityNumberModelSerializer
from rest_framework import serializers
from wallet.models import DisposeRecord, ProviderReport, RechargeRecord, Transaction, Wallet, WithdrawRequest
from wallet.money import LEGACY_COIN_UNITS
from wallet.serializers import ReportReadSerializer
from wallet.settlement_display import ReportSettlementListSerializer
from orders.models import Order
from stores.conf import settings

class AdminWalletSerializer(EntityNumberModelSerializer):
    user_role = serializers.SerializerMethodField()
    username = serializers.SerializerMethodField()
    nickname = serializers.SerializerMethodField()
    phone = serializers.SerializerMethodField()
    boss_no = serializers.SerializerMethodField()
    account_id = serializers.IntegerField(read_only=True)
    avatar_url = serializers.SerializerMethodField()
    boss_type_name = serializers.SerializerMethodField()

    class Meta:
        model = Wallet
        fields = ['id', 'user', 'user_role', 'account_id', 'username', 'nickname', 'phone', 'boss_no', 'avatar_url',
                  'boss_type_name', 'balance',
                  'frozen_amount', 'total_recharge', 'total_gift', 'coin_units_per_coin', 'is_active', 'updated_at']
        read_only_fields = ['user', 'balance', 'frozen_amount', 'total_recharge', 'total_gift', 'coin_units_per_coin']

    def _owner(self, obj):
        return obj.account if obj.account_id else obj.user

    def get_user_role(self, obj):
        if obj.account_id:
            return {'BOSS': 'CUSTOMER', 'PROVIDER': 'PROVIDER'}.get(obj.account.account_type, obj.account.account_type)
        return obj.user.role

    def get_username(self, obj):
        return self._owner(obj).username

    def get_nickname(self, obj):
        return self._owner(obj).nickname

    def get_phone(self, obj):
        return self._owner(obj).phone

    def get_avatar_url(self, obj):
        return self._owner(obj).avatar_url

    def get_boss_type_name(self, obj):
        owner = self._owner(obj)
        return owner.boss_type.name if owner.boss_type_id else None

    def get_boss_no(self, obj):
        return obj.account.account_no if obj.account_id else obj.user.boss_no


class AdminTransactionSerializer(EntityNumberModelSerializer):
    is_reversal = serializers.SerializerMethodField()
    def get_is_reversal(self,obj):
        return bool(obj.reversal_of_id)
    tx_type_display = serializers.CharField(source='get_tx_type_display', read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    username = serializers.SerializerMethodField()
    operator_name = serializers.SerializerMethodField()
    order_no = serializers.SerializerMethodField()
    related_order_id = serializers.SerializerMethodField()
    addon = serializers.SerializerMethodField()

    class Meta:
        model = Transaction
        fields = ['id', 'tx_no', 'wallet', 'username', 'order', 'order_no', 'related_order_id', 'addon', 'amount', 'tx_type',
                  'tx_type_display', 'balance_before', 'balance_after', 'coin_units_per_coin', 'status',
                  'status_display', 'remark', 'operator', 'operator_name', 'created_at','reversal_of','is_reversal']

    def get_order_no(self, obj):
        if obj.order_id:
            return obj.order.order_no
        return self.context.get('addon_links', {}).get(obj.pk, {}).get('order_no')

    def get_related_order_id(self, obj):
        return obj.order_id or self.context.get('addon_links', {}).get(obj.pk, {}).get('order_id')

    def get_addon(self, obj):
        return self.context.get('addon_links', {}).get(obj.pk)

    def get_username(self, obj):
        if not obj.wallet_id:
            return ''
        owner = obj.wallet.account if obj.wallet.account_id else obj.wallet.user
        return owner.username

    def get_operator_name(self, obj):
        operator = obj.operator_account if obj.operator_account_id else obj.operator
        return (operator.nickname or operator.username) if operator else ''


class AdminRechargeRecordSerializer(EntityNumberModelSerializer):
    user_role = serializers.SerializerMethodField()
    username = serializers.SerializerMethodField()
    nickname = serializers.SerializerMethodField()
    phone = serializers.SerializerMethodField()
    boss_no = serializers.SerializerMethodField()
    avatar_url = serializers.SerializerMethodField()
    boss_type_name = serializers.SerializerMethodField()
    operator_name = serializers.SerializerMethodField()
    proof_image_url = serializers.SerializerMethodField()
    total_amount = serializers.IntegerField(read_only=True)
    coin_units_per_coin = serializers.IntegerField(read_only=True)
    paid_fen = serializers.SerializerMethodField()
    wechat_intent_id = serializers.IntegerField(source='wechat_receipt.intent_id', read_only=True, default=None)
    gift_approval = serializers.SerializerMethodField()

    class Meta:
        model = RechargeRecord
        fields = ['id', 'user', 'user_role', 'username', 'nickname', 'phone', 'boss_no', 'avatar_url',
                  'boss_type_name', 'amount', 'gift_amount', 'bonus_snapshot', 'gift_approval',
                  'total_amount', 'coin_units_per_coin', 'paid_fen', 'wechat_intent_id', 'trade_no', 'proof_image_url', 'remark',
                  'operator', 'operator_name', 'created_at']

    def _owner(self, obj):
        return obj.account if obj.account_id else obj.user

    def get_paid_fen(self, obj):
        from wallet.recharge_receipts import receipt_key, recharges_with_posted_principal
        if receipt := getattr(obj, 'wechat_receipt', None):
            from wallet.wechat_recharge import RechargeIntentConflict
            from wallet.wechat_recharge_posting import _verify_posted, _verify_receipt

            try:
                _verify_receipt(receipt)
                return _verify_posted(obj, receipt).paid_fen
            except RechargeIntentConflict:
                return None
        if not obj.receipt_key or not obj.proof_image or obj.receipt_key != receipt_key(obj.trade_no):
            return None
        verified = (obj.verified_principal if hasattr(obj, 'verified_principal')
                    else recharges_with_posted_principal().filter(pk=obj.pk).exists())
        return obj.paid_fen if verified else None

    def get_gift_approval(self, obj):
        from wallet.models import RechargeGiftApproval
        try:
            approval = obj.gift_approval
        except RechargeGiftApproval.DoesNotExist:
            return None
        return {'status': approval.status, 'standard_amount': approval.standard_amount,
                'requested_amount': approval.requested_amount, 'decision_reason': approval.decision_reason,
                'decided_by': approval.decided_by_id, 'decided_at': approval.decided_at}

    def get_user_role(self, obj):
        if obj.account_id:
            return {'BOSS': 'CUSTOMER', 'PROVIDER': 'PROVIDER'}.get(obj.account.account_type, obj.account.account_type)
        return obj.user.role

    def get_username(self, obj):
        return self._owner(obj).username

    def get_nickname(self, obj):
        return self._owner(obj).nickname

    def get_phone(self, obj):
        return self._owner(obj).phone

    def get_avatar_url(self, obj):
        return self._owner(obj).avatar_url

    def get_boss_type_name(self, obj):
        owner = self._owner(obj)
        return owner.boss_type.name if owner.boss_type_id else None

    def get_boss_no(self, obj):
        return obj.account.account_no if obj.account_id else obj.user.boss_no

    def get_operator_name(self, obj):
        operator = obj.operator_account if obj.operator_account_id else obj.operator
        return (operator.nickname or operator.username) if operator else ''

    def get_proof_image_url(self, obj):
        return build_media_url(self.context.get('request'), obj.proof_image)


class AdminDisposeRecordSerializer(EntityNumberModelSerializer):
    username = serializers.SerializerMethodField()
    nickname = serializers.SerializerMethodField()
    dispose_type_display = serializers.CharField(source='get_dispose_type_display', read_only=True)
    operator_name = serializers.SerializerMethodField()

    class Meta:
        model = DisposeRecord
        fields = ['id', 'user', 'username', 'nickname', 'dispose_type', 'dispose_type_display',
                  'amount', 'reason', 'operator', 'operator_name', 'created_at']

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if instance.coin_units_per_coin != LEGACY_COIN_UNITS:
            data.update(coin_units_per_coin=instance.coin_units_per_coin, transaction_id=instance.transaction_id)
        return data

    def get_username(self, obj):
        return (obj.account if obj.account_id else obj.user).username

    def get_nickname(self, obj):
        return (obj.account if obj.account_id else obj.user).nickname

    def get_operator_name(self, obj):
        operator = obj.operator_account if obj.operator_account_id else obj.operator
        return (operator.nickname or operator.username) if operator else ''


class AdminProviderReportSerializer(ReportReadSerializer):
    staff_view = True
    order_approval_block_reason = serializers.SerializerMethodField()
    settlement_review_reason = serializers.SerializerMethodField()

    def get_aftersale_status(self, obj):
        return next((row.status for row in obj.order.aftersales.all()), '') if obj.order_id else ''

    def get_settlement_review_reason(self, obj):
        from wallet.settlement_display import legacy_customer_settlement_reason
        return legacy_customer_settlement_reason(obj.order) if obj.order_id else ''

    def get_order_approval_block_reason(self, obj):
        return report_order_approval_block_reason(obj, formal_fields=self.read.formal_fields)
    submitted_at = serializers.DateTimeField(read_only=True)
    provider_name = serializers.SerializerMethodField()
    provider_username = serializers.SerializerMethodField()
    provider_nickname = serializers.SerializerMethodField()
    provider_no = serializers.SerializerMethodField()
    auditor_name = serializers.SerializerMethodField()
    suggested_commission_rate = serializers.SerializerMethodField()
    commission_source_label = serializers.SerializerMethodField()
    order_payment_status = serializers.CharField(source='order.payment_status', read_only=True, default='')
    settlement_mode = serializers.CharField(source='order.settlement_mode', read_only=True, default='COMPLETION')
    platform_subsidy_income = serializers.SerializerMethodField()

    class Meta:
        model = ProviderReport
        list_serializer_class = ReportSettlementListSerializer
        fields = [
            'id', 'provider', 'provider_name', 'provider_username', 'provider_nickname', 'provider_no',
            'game_name', 'description', 'amount', 'order', 'order_no', 'order_entity_no', 'order_payment_status', 'fulfillment',
            'proof_image_url', 'entry_image_url', 'completion_image_url', 'result_image_urls',
            'status', 'status_display', 'commission_rate',
            'suggested_commission_rate', 'commission_source_label', 'commission_type', 'commission_fixed', 'payout_amount',
            'remark', 'audit_remark', 'auditor', 'auditor_name', 'transaction',
            'created_at', 'submitted_at', 'audited_at',
            'settled_at', 'settlement_status', 'precise_income', 'negotiated_settlement', 'settlement_review_reason', 'settlement_mode', 'expected_income', 'platform_subsidy_income', 'platform_funding_insufficient', 'order_approval_block_reason', 'aftersale_status',
        ]

    def get_provider_name(self, obj):
        identity = obj.provider_account if obj.provider_account_id else obj.provider
        profile = getattr(identity, 'escort_profile', None) if identity else None
        return (profile.display_name if profile else '') or ((identity.nickname or identity.username) if identity else '')

    def get_provider_username(self, obj):
        identity = obj.provider_account if obj.provider_account_id else obj.provider
        return identity.username if identity else ''

    def get_provider_nickname(self, obj):
        identity = obj.provider_account if obj.provider_account_id else obj.provider
        return (identity.nickname or '') if identity else ''

    def get_provider_no(self, obj):
        identity = obj.provider_account if obj.provider_account_id else obj.provider
        profile = getattr(identity, 'escort_profile', None) if identity else None
        return profile.escort_no if profile else ''

    def get_platform_subsidy_income(self, obj):
        return self.read.financial['platform_subsidy_income']

    def get_auditor_name(self, obj):
        if not obj.auditor_id:
            return ''
        return obj.auditor.nickname or obj.auditor.username

    def get_suggested_commission_rate(self, obj):
        return self.read.financial['suggested_commission_rate']

    def get_commission_source_label(self, obj):
        return self.read.financial['commission_source_label']


class AdminWithdrawSerializer(EntityNumberModelSerializer):
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    payee_method_display = serializers.CharField(source='get_payee_method_display', read_only=True)
    user_name = serializers.SerializerMethodField()
    provider_username = serializers.SerializerMethodField()
    provider_nickname = serializers.SerializerMethodField()
    auditor_name = serializers.SerializerMethodField()
    claimed_by_name = serializers.SerializerMethodField()
    claim_is_mine = serializers.SerializerMethodField()
    withdrawal_restricted = serializers.BooleanField(read_only=True)

    class Meta:
        model = WithdrawRequest
        fields = [
            'id', 'user', 'user_name', 'provider_username', 'provider_nickname',
            'amount', 'tax_rate', 'tax_amount', 'actual_amount',
            'coin_units_per_coin', 'payout_fen', 'retained_hundredths',
            'payee_method', 'payee_method_display',
            'payee_account', 'payee_name', 'status', 'status_display', 'remark',
            'audit_remark', 'payout_reference', 'paid_at',
            'auditor', 'auditor_name', 'claimed_by_account', 'claimed_by_name', 'claimed_at', 'claim_is_mine',
            'transaction', 'created_at', 'audited_at', 'workflow_version', 'withdrawal_restricted',
        ]

    def get_user_name(self, obj):
        user = obj.account if obj.account_id else obj.user
        return (user.nickname or user.username) if user else ''

    def get_provider_username(self, obj):
        user = obj.account if obj.account_id else obj.user
        return user.username if user else ''

    def get_provider_nickname(self, obj):
        user = obj.account if obj.account_id else obj.user
        return user.nickname if user else ''

    def get_auditor_name(self, obj):
        auditor = obj.auditor_account if obj.auditor_account_id else obj.auditor
        return (auditor.nickname or auditor.username) if auditor else ''

    def get_claimed_by_name(self, obj):
        account = obj.claimed_by_account if obj.claimed_by_account_id else None
        return (account.nickname or account.username) if account else ''

    def get_claim_is_mine(self, obj):
        account = getattr(self.context.get('request'), 'account', None)
        return bool(account and obj.claimed_by_account_id == account.pk)


def report_order_approval_block_reason(obj, *, formal_fields=None):
    """Explain whether the order and its verified report can be approved."""
    if obj.status != ProviderReport.Status.PENDING or not obj.order_id:
        return ''
    order = obj.order
    from orders.points_service_payment import display_has_points
    points = display_has_points(order)
    if points:
        if formal_fields is not None:
            if formal_fields.approval_block_reason:
                return formal_fields.approval_block_reason
        else:
            from orders.points_checkout import report_enabled
            if not report_enabled():
                return '积分订单报单及收益结算尚未接通'
            from wallet.reporting import points_report_snapshot
            if not points_report_snapshot(obj, allow_finalized=False):
                return '积分订单报单或收益快照待核对'
    from orders.points_main_order_waiver import maturing_waiver_candidates
    from orders.report_eligibility import report_approval_error
    from orders.settlement import SettlementError
    waiver = (order.payment_status != Order.PaymentStatus.PAID and points
              and maturing_waiver_candidates(order).exists())
    try:
        return report_approval_error(order, obj, maturing_waiver=waiver, display_only=True)
    except SettlementError:
        return '协商退款凭证待核对，不能通过报单'


def pending_report_order_block_q(base_queryset=None, *, verify_formal_points=True):
    """Classify order state, verified negotiations, and transfer review."""
    from django.db.models import Exists, OuterRef, Q
    from orders.main_order_waiver import PARTIAL_PROOF
    from orders.models import OrderRefund
    blocked = (Q(status=ProviderReport.Status.PENDING, order__isnull=False)
               & (~Q(order__status=Order.Status.COMPLETED) | ~Q(order__payment_status=Order.PaymentStatus.PAID)))
    queryset = base_queryset if base_queryset is not None else ProviderReport.objects.all()
    marked = OrderRefund.objects.filter(order_id=OuterRef('order_id')).filter(
        Q(benefit_effects__negotiation_execution_version=1) | Q(benefit_effects__has_key=PARTIAL_PROOF))
    candidates = queryset.filter(status=ProviderReport.Status.PENDING, order__status=Order.Status.COMPLETED,
        order__payment_status__in=[Order.PaymentStatus.REFUNDED, Order.PaymentStatus.PARTIALLY_REFUNDED]
    ).annotate(_negotiation_marker=Exists(marked)).filter(_negotiation_marker=True).select_related('order')
    allowed = [row.pk for row in candidates.iterator(chunk_size=100) if not report_order_approval_block_reason(row)]
    # Paid orders with transfer evidence can also be blocked for a specific
    # participant. Only inspect the extra tables when their protection is on,
    # preserving compatibility with stores not yet migrated to these features.
    from orders.segment_financial_capture import enforcement_enabled
    from orders.segment_settlement import protection_enabled
    possible = Q(pk__in=[])
    paid = queryset.filter(status=ProviderReport.Status.PENDING, order__status=Order.Status.COMPLETED,
                           order__payment_status=Order.PaymentStatus.PAID)
    if protection_enabled():
        from orders.models import OrderSegmentSettlementManifest
        manifests = OrderSegmentSettlementManifest.objects.filter(order_id=OuterRef('order_id'))
        paid = paid.annotate(_report_manifest=Exists(manifests))
        possible |= Q(_report_manifest=True)
    if enforcement_enabled():
        from orders.models import OrderOriginalShareTransfer
        transfers = OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order_id=OuterRef('order_id'),
            previous_segment__attribution__financial_coverage__isnull=False)
        paid = paid.annotate(_report_transfer=Exists(transfers))
        possible |= Q(_report_transfer=True, order__settled_at__isnull=True)
    transfer_candidates = paid.filter(possible).select_related('order')
    transfer_blocked = [row.pk for row in transfer_candidates.iterator(chunk_size=100)
                        if report_order_approval_block_reason(row)]
    # Keep all independent payment evidence in the SQL predicate, including a
    # receipt whose marker or ledger has been damaged. Older stores may not yet
    # have the receipt table, so inspect the tenant schema before referring to it.
    from engagement.models import PointLedger
    from orders.models import OrderPointsRedemption
    from orders.points_service_payment import MARKER, points_receipt_table_exists
    from django.db import DatabaseError
    ledger = PointLedger.objects.filter(order_id=OuterRef('order_id'), kind='ORDER_POINTS_REDEEM')
    points = queryset.filter(status=ProviderReport.Status.PENDING, order__isnull=False).annotate(
        _points_ledger=Exists(ledger))
    points_evidence = Q(order__funding_terms__has_key=MARKER) | Q(_points_ledger=True)
    try:
        receipt_exists = points_receipt_table_exists()
    except DatabaseError:
        return Q(status=ProviderReport.Status.PENDING, order__isnull=False)
    if receipt_exists:
        receipts = OrderPointsRedemption.objects.filter(order_id=OuterRef('order_id'))
        points = points.annotate(_points_receipt=Exists(receipts))
        points_evidence |= Q(_points_receipt=True)
    from orders.points_checkout import report_enabled
    point_candidates = points.filter(points_evidence)
    if report_enabled():
        point_blocked = []
        for row in point_candidates.select_related('order').iterator(chunk_size=100):
            if report_order_approval_block_reason(row):
                point_blocked.append(row.pk)
            elif row.order.payment_status != Order.PaymentStatus.PAID:
                allowed.append(row.pk)
        points_q = Q(pk__in=point_blocked)
    else:
        if verify_formal_points and getattr(settings, 'SERVICE_POINTS_MYSQL_ENABLED', False) is True:
            from wallet.reporting import formal_points_report_fields
            completed = point_candidates.filter(order__status=Order.Status.COMPLETED).select_related('order')
            verified_ids = []
            for row in completed.iterator(chunk_size=100):
                fields = formal_points_report_fields(row, check_approval=True)
                if fields is not None and not report_order_approval_block_reason(row, formal_fields=fields):
                    verified_ids.append(row.pk)
            allowed.extend(verified_ids)
            point_candidates = point_candidates.exclude(pk__in=verified_ids)
        points_q = Q(pk__in=point_candidates.values('pk'))
    return (blocked & ~Q(pk__in=allowed)) | Q(pk__in=transfer_blocked) | points_q
