"""后台视图入口（第 11-12 轮按领域拆分后只做 re-export）。

类定义在 `console/views_*.py`；这里保留旧 import 路径 `from console.views import X`。
新增后台视图请直接放进对应领域模块，不要加回本文件（见 TestFacadeExports）。
"""
from .views_dashboard import (  # noqa: F401
    DashboardView,
    PlayerDashboardView,
)
from .views_people import (  # noqa: F401
    AdminMembershipViewSet,
    AuditLogViewSet,
    BanViewSet,
    EscortViewSet,
    EvaluationViewSet,
    PermissionTreeView,
    RoleViewSet,
    UserViewSet,
)
from .views_wallet import (  # noqa: F401
    CommissionConfigView,
    DisposeRecordViewSet,
    ProviderReportViewSet,
    RechargeRecordViewSet,
    TransactionViewSet,
    WalletViewSet,
    PaymentRulesView,
    WithdrawConfigView,
    WithdrawRequestViewSet,
)
from .views_catalog import (  # noqa: F401
    BossTypeViewSet,
    EscortLevelViewSet,
    GameCategoryViewSet,
    PromotionViewSet,
    ServiceCategoryViewSet,
    ServiceItemViewSet,
    SupportCardViewSet,
)
from .views_growth import (  # noqa: F401
    AchievementViewSet,
    AnnouncementViewSet,
    BannerViewSet,
    CheckinGiftViewSet,
    CheckinProgressViewSet,
    CheckinRuleConfigView,
    CouponViewSet,
    UserCouponViewSet,
)
from .views_engagement import (  # noqa: F401
    AuditionLinkViewSet,
    AuditionSignupViewSet,
    ChatSessionViewSet,
    MessageViewSet,
)
from .views_orders import OrderViewSet  # noqa: F401
