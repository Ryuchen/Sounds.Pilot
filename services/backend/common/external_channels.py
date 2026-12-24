"""首版外部渠道硬禁用：KOOK／企微派单与 KOOK 积分属后续付费能力，首版保持关闭。

集中在此处判定，后续付费版本需要解除时只改 ``FIRST_RELEASE_EXTERNAL_CHANNELS_ENABLED``。
"""
from django.conf import settings

SETTING_NAME = 'FIRST_RELEASE_EXTERNAL_CHANNELS_ENABLED'
DISABLED_ERROR_CODE = 'FIRST_RELEASE_EXTERNAL_CHANNEL_DISABLED'
DISABLED_MESSAGE = '首版暂不开放 KOOK／企微外部渠道，不能启用或发送'


def external_channels_enabled():
    return bool(getattr(settings, SETTING_NAME, False))
