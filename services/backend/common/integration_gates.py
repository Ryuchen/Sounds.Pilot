"""正式联调测试分组。各组仍独立开启，数据库与隔离条件由具体用例检查。"""
import os
from unittest import skipUnless


def _requires(flag):
    return skipUnless(os.environ.get(flag) == '1', f'正式联调须设置 {flag}=1')


ordinary_settlement = _requires('PILOT_ORDINARY_SETTLEMENT_FORMAL')
segment_transfer = _requires('PILOT_SEGMENT_TRANSFER_FORMAL')
staff_team_assign = _requires('PILOT_STAFF_TEAM_ASSIGN_FORMAL')
vip_benefit = _requires('PILOT_VIP_BENEFIT_FORMAL')
vip_monthly_cutover = _requires('PILOT_VIP_MONTHLY_CUTOVER_FORMAL')
