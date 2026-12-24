import json

from django.core.exceptions import ObjectDoesNotExist
from django.core.serializers.json import DjangoJSONEncoder
from django.core.management.base import BaseCommand, CommandError

from rest_framework.exceptions import ValidationError

from orders.reconciliation import reconcile_order
from orders.settlement import SettlementError
from stores.context import resolve_store, store_context


class Command(BaseCommand):
    help = '只读核对本店单笔订单，金额单位为百分之一店币'

    def add_arguments(self, parser):
        parser.add_argument('--store', required=True)
        target = parser.add_mutually_exclusive_group(required=True)
        target.add_argument('--order-id', type=int)
        target.add_argument('--request-id')
        parser.add_argument('--account-id', type=int)
        parser.add_argument('--compare-policy', help='仅试算的资金配置 JSON，不作为历史版本')

    def handle(self, *args, **options):
        slug = options['store']
        if not slug.strip():
            raise CommandError('必须指定门店')
        try:
            store = resolve_store(slug, allow_cached=False, publish_snapshot=False)
            with store_context(store):
                draft = json.loads(options['compare_policy']) if options['compare_policy'] is not None else None
                if options['compare_policy'] is not None and not isinstance(draft, dict):
                    raise ValueError('试算规则须为对象')
                result = reconcile_order(slug, draft=draft, order_id=options['order_id'], account_id=options['account_id'],
                                         request_id=options['request_id'])
        except (ValueError, ObjectDoesNotExist, ValidationError, SettlementError) as exc:
            raise CommandError('无法核对，请检查门店、订单、回执或原始凭证') from exc
        return json.dumps(result, cls=DjangoJSONEncoder, ensure_ascii=False)
