"""兜底命令：扫描超时 PENDING 订单并取消。

用法：
    python manage.py check_order_timeout

可加入 cron：
    * * * * * cd /path/to/backend && python manage.py check_order_timeout
"""
from django.core.management.base import BaseCommand
import logging

from wallet.book_write_gate import WalletBookWritePaused

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = '扫描超时未接单的 PENDING 订单并自动取消退款'

    def handle(self, *args, **options):
        from orders.timeout import cancel_expired_wallet_order, expired_order_candidates
        expired = expired_order_candidates()
        total = expired.count()
        cancelled = 0
        paused = 0

        for order in expired:
            # Respect committed grab/cancel receipts before considering the
            # legacy timeout refund, just like the Celery timeout worker.
            from orders.grab_single_flow import applies as single_applies, resolve as resolve_single
            from orders.grab_team_flow import applies as team_applies, resolve as resolve_team
            single = single_applies(order.pk)
            if single or team_applies(order.pk):
                outcome = (resolve_single if single else resolve_team)(order.pk)
                cancelled += int(outcome == 'CANCELLED')
                paused += int(outcome == 'WALLET_BOOK_WRITE_PAUSED')
                continue
            try:
                cancelled += int(cancel_expired_wallet_order(order.pk) is not None)
            except WalletBookWritePaused:
                paused += 1

        summary = f'扫描超时订单完成：共 {total} 笔，已取消 {cancelled} 笔'
        if paused:
            summary += f'，暂停待处理 {paused} 笔'
        self.stdout.write(self.style.SUCCESS(summary))
