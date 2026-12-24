"""后台序列化器入口（第 13 轮按领域拆分后只做 re-export）。

定义在 `console/serializers_*.py`；这里保留旧 import 路径 `from console.serializers import X`。
新增序列化器请放进对应领域模块，不要加回本文件（见 TestFacadeExports）。
"""
from .serializers_orders import (  # noqa: F401
    AdminOrderDetailSerializer,
    AdminOrderLogSerializer,
    AdminOrderProviderIdentitySerializer,
    AdminOrderProviderSerializer,
    AdminOrderSerializer,
    AdminOrderWithIdentitySerializer,
)
from .serializers_people import (  # noqa: F401
    AdminAuditLogSerializer,
    AdminCreateEscortSerializer,
    AdminCreateMembershipSerializer,
    AdminEscortSerializer,
    AdminEvaluationSerializer,
    AdminMembershipSerializer,
    AdminRoleSerializer,
    AdminUpdateMembershipSerializer,
    AdminUserSerializer,
    BanActionSerializer,
    BanRecordSerializer,
    EscortProfilePricesInputMixin,
    EscortRelationsInputMixin,
)
from .serializers_catalog import (  # noqa: F401
    AdminBossTypeSerializer,
    AdminEscortLevelSerializer,
    AdminGameCategorySerializer,
    AdminPromotionSerializer,
    AdminServiceCategorySerializer,
    AdminServiceItemSerializer,
    AdminSupportCardSerializer,
)
from .serializers_wallet import (  # noqa: F401
    AdminDisposeRecordSerializer,
    AdminProviderReportSerializer,
    AdminRechargeRecordSerializer,
    AdminTransactionSerializer,
    AdminWalletSerializer,
    AdminWithdrawSerializer,
)
from .serializers_growth import (  # noqa: F401
    AdminAchievementSerializer,
    AdminAnnouncementSerializer,
    AdminBannerListSerializer,
    AdminBannerSerializer,
    AdminCheckinCoinAmountsMixin,
    AdminCheckinGiftSerializer,
    AdminCheckinProgressSerializer,
    AdminCheckinRuleSerializer,
    AdminCouponSerializer,
    AdminUserCouponSerializer,
)
from .serializers_engagement import (  # noqa: F401
    AdminAuditionLinkSerializer,
    AdminAuditionSignupSerializer,
    AdminChatMessageSerializer,
    AdminChatReadSerializer,
    AdminChatReplySerializer,
    AdminChatSessionSerializer,
    AdminMessageSerializer,
)
