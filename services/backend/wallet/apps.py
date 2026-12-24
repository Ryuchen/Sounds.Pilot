from django.apps import AppConfig

class WalletConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'wallet'

    def ready(self):
        from . import signals  # noqa: F401
        from . import media_access  # noqa: F401  登记私有媒体读取判定
