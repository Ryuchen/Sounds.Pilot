from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError, transaction

from stores.models import Store
from stores.provisioning import create_database, initialize_store, unadapted_branding_rows
from stores.serializers import configured_database_aliases


def _report_pending_branding(style, stdout, store, pending):
    """Report seed-branding rows this command will not rewrite, store by store."""
    if not pending:
        return
    if store.database_alias == 'default':
        stdout.write(style.WARNING(
            f'门店 {store.name}（{store.slug}）与其他门店共用目录库，以下显示文案仍取自初始门店，'
            '本命令不改写，请由门店管理员在后台按本店名称维护：'))
    else:
        stdout.write(style.WARNING(
            f'门店 {store.name}（{store.slug}）的显示文案仍取自初始门店，须在开业前按本店名称维护：'))
    for model, updates in pending:
        label = model._meta.verbose_name
        example = next(iter(updates.values()))
        field, value = next(iter(example.items()))
        stdout.write(f'  {label}：{len(updates)} 项，例如 {field}「{value}」')


class Command(BaseCommand):
    help = '登记并初始化独立门店业务库；不会迁移原门店数据或覆盖管理员'

    def add_arguments(self, parser):
        parser.add_argument('--slug', required=True)
        parser.add_argument('--name', required=True)
        parser.add_argument('--database', required=True)
        parser.add_argument('--boss-url')
        parser.add_argument('--provider-url')
        parser.add_argument('--admin-url')
        parser.add_argument('--create-database', action='store_true')
        parser.add_argument('--admin-username')
        parser.add_argument('--password-env')
        parser.add_argument('--admin-phone')
        parser.add_argument('--admin-nickname')
        # 编号前缀与陪玩展示简称必须在开业前明确（PRD S03/S04）；省略时保持原值，
        # 由 Store.full_clean() 按模型校验器判定格式与唯一性。
        parser.add_argument('--entity-prefix')
        parser.add_argument('--provider-name-prefix')

    def handle(self, *args, **options):
        slug, alias = options['slug'], options['database']
        admin_username = options.get('admin_username')
        if admin_username is not None:
            admin_username = admin_username.strip()
            if not admin_username or len(admin_username) > 150:
                raise CommandError('管理员用户名必须为1到150位')
        phone = options.get('admin_phone') or ''
        if admin_username and (not phone.isascii() or not phone.isdigit() or not 5 <= len(phone) <= 20):
            raise CommandError('新管理员需要可接收短信的手机号，请填写 --admin-phone')
        if not admin_username and (phone or options.get('admin_nickname')):
            raise CommandError('填写管理员手机号或昵称时还须指定 --admin-username')
        try:
            with transaction.atomic(using='default'):
                from stores.database_identity import assert_distinct_store_database, lock_store_registration
                lock_store_registration()
                store = Store.objects.filter(slug=slug).first()
                if store and store.database_alias != alias:
                    raise CommandError('已登记门店的数据库不可变更')
                if store:
                    from stores.dynamic_database import discover_store_connection
                    discover_store_connection(store)
                if alias not in configured_database_aliases() and not (store and alias == 'default'):
                    raise CommandError('请先通过 PILOT_STORE_DATABASES 配置该门店独立数据库别名')
                if Store.objects.exclude(slug=slug).filter(database_alias=alias).exists():
                    raise CommandError('该数据库已归属其他门店')
                if store is None or store.initialized_at is None:
                    assert_distinct_store_database(alias, exclude_store_id=store.pk if store else None)
                store = store or Store(slug=slug, database_alias=alias)
                store.name = options['name'].strip()
                for field in ('boss_url', 'provider_url', 'admin_url'):
                    if options.get(field) is not None:
                        setattr(store, field, options[field])
                if options.get('entity_prefix') is not None:
                    store.entity_prefix = options['entity_prefix'].strip().upper()
                if options.get('provider_name_prefix') is not None:
                    store.provider_name_prefix = options['provider_name_prefix'].strip()
                store.full_clean()
                store.save()
                if options['create_database'] and store.initialized_at is None and admin_username:
                    from stores.provision_claim import reserve_claim
                    reserve_claim(store, admin_username=admin_username)
                if store.initialized_at is not None and admin_username:
                    # An already initialized store is only rechecked here (the
                    # command never rewrites an existing store's admin); keep the
                    # recorded intent equal to the account that already exists so
                    # a later resume never finds a blank claim. A different name
                    # is rejected by reserve_admin_intent itself.
                    from stores.provision_claim import reserve_admin_intent
                    reserve_admin_intent(store, admin_username)
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        except (ValidationError, IntegrityError) as exc:
            raise CommandError('门店名称、标识或入口配置无效/已使用') from exc
        if options['create_database']:
            create_database(alias, admin_username=admin_username)
        if store.initialized_at is not None:
            # 已初始化门店只核对身份与入口，不重复跑库内初始化（provisioning.initialize_store
            # 在已初始化分支同样提前返回）。
            self.stdout.write(self.style.SUCCESS(
                f'门店 {store.name}（{store.slug}）已初始化，本次核对编号前缀 {store.entity_prefix or "未设置"}'
                f'、陪玩展示简称 {store.provider_name_prefix or "未设置"}，当前状态为 {store.get_status_display()}。'))
            _report_pending_branding(self.style, self.stdout, store, unadapted_branding_rows(store))
            return
        try:
            initialize_store(store, stdout=self.stdout, admin_username=admin_username,
                             password_env=options.get('password_env'), admin_phone=phone or None,
                             admin_nickname=options.get('admin_nickname'),
                             new_database_created=options['create_database'])
        except Exception:
            # A partially migrated/bootstrapped store must remain unavailable.
            from stores.views import _keep_uninitialized_store_closed
            _keep_uninitialized_store_closed(store)
            raise
        self.stdout.write(self.style.SUCCESS(f'门店 {store.name}（{store.slug}）数据库已初始化，当前状态为 {store.get_status_display()}。'))
