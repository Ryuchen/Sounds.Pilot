from rest_framework import serializers
from identifiers.serializers import EntityNumberModelSerializer

from common.media import build_media_url
from .models import ProviderReport, WithdrawRequest
from .settlement_display import ReportSettlementListSerializer, SETTLED


class ReportReadSerializer(EntityNumberModelSerializer):
    staff_view = False
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    amount = serializers.SerializerMethodField()
    commission_rate = serializers.SerializerMethodField()
    proof_image_url = serializers.SerializerMethodField()
    order_no = serializers.CharField(source='order.order_no', read_only=True, default='')
    order_entity_no = serializers.SerializerMethodField()
    fulfillment = serializers.CharField(source='order.fulfillment', read_only=True, default='')
    entry_image_url = serializers.SerializerMethodField()
    completion_image_url = serializers.SerializerMethodField()
    result_image_urls = serializers.SerializerMethodField()
    aftersale_status = serializers.SerializerMethodField()
    settled_at = serializers.SerializerMethodField()
    settlement_status = serializers.SerializerMethodField()
    precise_income = serializers.SerializerMethodField()
    negotiated_settlement = serializers.SerializerMethodField()
    expected_income = serializers.SerializerMethodField()
    platform_funding_insufficient = serializers.SerializerMethodField()
    payout_amount = serializers.SerializerMethodField()
    commission_type = serializers.SerializerMethodField()
    commission_fixed = serializers.SerializerMethodField()

    def to_representation(self, instance):
        from orders.amount_contract import project_report_amounts
        from .reporting import ReportRead, formal_points_report_fields, project_dual_full_waiver_report
        is_read = getattr(self.context.get('request'), 'method', None) == 'GET'
        formal = formal_points_report_fields(instance, check_approval=self.staff_view) if is_read else None
        self.read = ReportRead(instance, formal)
        try:
            data = project_report_amounts(super().to_representation(instance), self.context, instance)
            if is_read:
                project_dual_full_waiver_report(data, instance, self.context)
            return data
        finally:
            del self.read

    def get_platform_funding_insufficient(self, obj):
        from .reporting import report_platform_funding_insufficient
        if self.read.formal_fields is not None:
            return self.read.formal_fields.funding_insufficient
        return report_platform_funding_insufficient(obj, self.context)

    def get_amount(self, obj):
        return obj.amount if self.read.terms_visible else None

    def get_commission_rate(self, obj):
        return obj.commission_rate if self.read.terms_visible else None

    def get_negotiated_settlement(self, obj):
        return self.read.negotiated[0]

    def get_precise_income(self, obj):
        return self.read.precise

    def get_settlement_status(self, obj):
        return self.read.status

    def get_settled_at(self, obj):
        if self.read.status != SETTLED:
            return None
        if self.read.precise is not None:
            return self.read.precise['posted_at']
        if not obj.order_id:
            return None
        if not self.staff_view:
            has_subsidy, amount, paid_at = self.read.subsidy
            if has_subsidy:
                return paid_at if amount is not None else None
        settlement = self.read.settlement
        return settlement[1] if settlement is not None else obj.order.settled_at

    def get_payout_amount(self, obj):
        from .reporting import report_has_valid_order_share
        approved = obj.status == ProviderReport.Status.APPROVED
        if self.read.has_points:
            if not approved or not self.read.points:
                return None
            if not self.staff_view and self.read.formal_fields is None and obj.order.refund_records.exists():
                negotiated, income = self.read.negotiated
                return income if negotiated else None
            return obj.payout_amount
        if self.read.transfer_pending:
            return None
        negotiated, income = self.read.negotiated
        if negotiated:
            return income if approved else None
        if not report_has_valid_order_share(obj):
            return None
        if not self.staff_view:
            has_subsidy, amount, _ = self.read.subsidy
            if has_subsidy:
                return amount if approved else None
        return obj.payout_amount

    def get_order_entity_no(self, obj):
        if not obj.order_id:
            return ''
        from identifiers.services import get_entity_number
        return get_entity_number(obj.order)

    def get_proof_image_url(self, obj):
        return build_media_url(self.context.get('request'), obj.proof_image)

    def _file_url(self, field):
        return build_media_url(self.context.get('request'), field)

    def get_entry_image_url(self, obj):
        return self._file_url(obj.entry_image)

    def get_completion_image_url(self, obj):
        return self._file_url(obj.completion_image)

    def get_result_image_urls(self, obj):
        return [self._file_url(item.image) for item in obj.result_images.all()]

    def get_expected_income(self, obj):
        return self.read.financial['expected_income']

    def get_commission_type(self, obj):
        return self.read.financial['commission_type']

    def get_commission_fixed(self, obj):
        return self.read.financial['commission_fixed']


class ReportSerializer(ReportReadSerializer):
    """C 端报单：陪玩提交与查询自己的报单。"""
    order_id = serializers.IntegerField(read_only=True)
    service_name = serializers.CharField(source='order.service_name_snapshot', read_only=True, default='')
    result_images = serializers.SerializerMethodField()
    order_status = serializers.CharField(source='order.status', read_only=True, default='')
    payment_status = serializers.CharField(source='order.payment_status', read_only=True, default='')
    refund_summary = serializers.SerializerMethodField()
    can_edit = serializers.SerializerMethodField()
    can_submit = serializers.SerializerMethodField()
    can_withdraw = serializers.BooleanField(read_only=True)
    edit_block_reason = serializers.SerializerMethodField()
    evidence_upload_block_reasons = serializers.SerializerMethodField()

    class Meta:
        model = ProviderReport
        list_serializer_class = ReportSettlementListSerializer
        fields = [
            'id', 'order_id', 'order_no', 'order_entity_no', 'service_name', 'fulfillment', 'game_name', 'description',
            'amount', 'proof_image', 'proof_image_url', 'entry_image_url',
            'completion_image_url', 'result_image_urls', 'result_images',
            'status', 'status_display', 'commission_rate', 'payout_amount',
            'remark', 'audit_remark', 'created_at', 'audited_at', 'submitted_at',
            'order_status', 'payment_status', 'aftersale_status', 'refund_summary', 'settled_at', 'settlement_status', 'precise_income', 'negotiated_settlement', 'expected_income', 'platform_funding_insufficient', 'commission_type', 'commission_fixed', 'can_edit', 'can_submit', 'can_withdraw', 'edit_block_reason', 'evidence_upload_block_reasons',
        ]
        read_only_fields = [
            'status', 'commission_rate', 'payout_amount', 'audit_remark', 'audited_at', 'submitted_at',
        ]
        extra_kwargs = {'proof_image': {'write_only': True, 'required': False}}

    def get_aftersale_status(self, obj):
        if not obj.order_id:
            return ''
        from orders.aftersale_scope import visible_status
        return visible_status(obj.order, obj.provider_account_id)

    def get_refund_summary(self,obj):
        from orders.refunds import refund_summary,authorized_refund
        account = getattr(self.context.get('request'),'account',None)
        return refund_summary(obj.order,account=account,detailed=authorized_refund(account),shared_cache=self.context) if obj.order_id else None

    def get_result_images(self, obj):
        return [{'id': item.pk, 'url': self._file_url(item.image)} for item in obj.result_images.all()]

    def get_edit_block_reason(self, obj):
        return self.read.edit_error

    def get_can_edit(self, obj):
        return not self.read.edit_error

    def get_can_submit(self, obj):
        from orders.services import report_submit_error
        return not report_submit_error(obj, edit_error=self.read.edit_error)

    def get_evidence_upload_block_reasons(self, obj):
        from orders.team_fulfillment import team_report_evidence_error
        return {kind: reason for kind in ('ENTRY', 'COMPLETION')
                if (reason := team_report_evidence_error(obj, kind))}

    def validate_amount(self, value):
        if value <= 0:
            raise serializers.ValidationError('报单金额必须大于 0')
        return value


class WithdrawRequestSerializer(EntityNumberModelSerializer):
    """C 端提现：陪玩提交与查询自己的提现申请。"""

    status_display = serializers.CharField(source='get_status_display', read_only=True)
    payee_method_display = serializers.CharField(source='get_payee_method_display', read_only=True)
    processing = serializers.SerializerMethodField()
    can_cancel = serializers.SerializerMethodField()
    release = serializers.SerializerMethodField()

    def get_processing(self, obj):
        return obj.status == WithdrawRequest.Status.PENDING and bool(obj.claimed_by_account_id)

    def get_can_cancel(self, obj):
        return (obj.workflow_version == 2 and obj.status == WithdrawRequest.Status.PENDING
                and not obj.claimed_by_account_id)

    def get_release(self, obj):
        from .models import WithdrawalRelease
        row = WithdrawalRelease.objects.filter(withdrawal=obj).first()
        if row is None:
            return None
        return {'amount': row.amount, 'coin_units_per_coin': row.coin_units_per_coin, 'actor_kind': row.actor_kind,
                'reason': row.reason, 'created_at': row.created_at}

    class Meta:
        model = WithdrawRequest
        fields = [
            'id', 'amount', 'tax_rate', 'tax_amount', 'actual_amount',
            'coin_units_per_coin', 'payout_fen', 'retained_hundredths',
            'payee_method', 'payee_method_display', 'payee_account',
            'payee_name', 'status', 'status_display', 'remark', 'audit_remark',
            'payout_reference', 'paid_at', 'created_at', 'audited_at', 'processing', 'can_cancel', 'workflow_version', 'release',
        ]
        read_only_fields = [
            'tax_rate', 'tax_amount', 'actual_amount', 'coin_units_per_coin',
            'status', 'audit_remark', 'payout_reference', 'paid_at', 'audited_at',
        ]

    def validate_amount(self, value):
        if value <= 0:
            raise serializers.ValidationError('提现金额必须大于 0')
        return value
