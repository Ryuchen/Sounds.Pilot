#!/usr/bin/env bash
set -euo pipefail

repo_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
local_dir="$repo_dir/deploy/docker-local"
env_file="$local_dir/.env"
context="${PILOT_DOCKER_CONTEXT:-colima-pilot-local}"
action="${1:-Status}"
if [[ $# -gt 0 ]]; then shift; fi

if ! command -v docker >/dev/null; then
  echo '请先安装本机 Docker、Compose 与 Colima，见 deploy/README.md。' >&2
  exit 1
fi
if [[ "$action" == Up && "$context" == colima-pilot-local ]] &&
   ! docker --context "$context" info >/dev/null 2>&1; then
  command -v colima >/dev/null || { echo '未找到 Colima。' >&2; exit 1; }
  colima start pilot-local --runtime docker --vm-type vz --mount-type virtiofs \
    --mount "$repo_dir:w" --cpus 8 --memory 14 --disk 65 --activate=false
fi
daemon="$(docker context inspect "$context" --format '{{.Endpoints.docker.Host}}')"
[[ "$daemon" == unix://* ]] || { echo '领航（Pilot）本机环境只接受本机 Unix Docker socket。' >&2; exit 1; }
owners="$(docker --context "$context" ps -a --filter label=com.docker.compose.project=pilot-docker-local \
  --format '{{.Label "com.docker.compose.project.working_dir"}}' | grep -v '^[[:space:]]*$' | sort -u || true)"
# 早期容器没记录 working_dir，只会输出空行；只拿真有值的目录来判断归属。
[[ -z "$owners" || "$owners" == "$local_dir" ]] || {
  echo '当前 Docker context 的领航（Pilot）项目属于另一工作目录。' >&2
  exit 1
}

if [[ "$action" == Up && ! -f "$env_file" ]]; then
  (
    umask 077
    set -o noclobber
    for key in PILOT_DB_ROOT_PASSWORD PILOT_DB_PASSWORD PILOT_TEST_PASSWORD PILOT_DJANGO_SECRET \
               PILOT_SHENGLANG_ADMIN_PASSWORD PILOT_XINAN_ADMIN_PASSWORD PILOT_PLATFORM_ADMIN_PASSWORD; do
      secret="$(openssl rand -hex 32)"
      printf '%s=%s\n' "$key" "$secret"
    done > "$env_file"
  )
fi
[[ -f "$env_file" ]] || { echo '请先执行 deploy/dev.sh Up 初始化专用环境。' >&2; exit 1; }

compose() {
  COMPOSE_REMOVE_ORPHANS=false docker --context "$context" compose --project-name pilot-docker-local \
    --env-file "$env_file" --file "$local_dir/compose.yml" "$@"
}
require_status() {
  local wanted="$1"
  shift
  local actual
  actual="$(curl --noproxy '*' --silent --show-error --output /dev/null \
    --connect-timeout 3 --max-time 15 --write-out '%{http_code}' "$@")"
  if [[ "$actual" != "$wanted" ]]; then
    printf '%s returned %s, expected %s\n' "${*: -1}" "$actual" "$wanted" >&2
    return 1
  fi
  printf '%s %s\n' "$actual" "${*: -1}"
}
verify() {
  require_status 200 http://pilot.localhost:18080/
  local directory_type redirect_target
  directory_type="$(curl --noproxy '*' -fsS -o /dev/null -w '%{content_type}' http://pilot.localhost:18080/)"
  redirect_target="$(curl --noproxy '*' -fsS -o /dev/null -w '%{redirect_url}' http://pilot.localhost:18080/entry/sl/boss/)"
  if [[ "$directory_type" != text/html* || "$redirect_target" != http://sl.pilot.localhost:18080/boss/ ]]; then
    echo '入口目录的页面类型或门店跳转不符合登记地址。' >&2
    return 1
  fi
  for site in sl xa; do
    local origin="http://$site.pilot.localhost:18080"
    require_status 200 "$origin/boss/"
    require_status 200 "$origin/player/"
    require_status 200 "$origin/api/health/"
  done
  require_status 200 http://admin.pilot.localhost:18080/
  require_status 200 http://admin.pilot.localhost:18080/api/health/
  require_status 400 'http://sl.pilot.localhost:18080/api/stores/current/?store=xinan'
  require_status 400 -H 'X-Store-Slug: shenglang' http://xa.pilot.localhost:18080/api/stores/current/
  require_status 421 -H 'Host: unknown.pilot.localhost' http://127.0.0.1:18080/
  compose exec -T backend python /opt/pilot-dev/verify.py
  compose exec -T worker sh -c 'celery -A config inspect ping --timeout 5 --destination "celery@$HOSTNAME"'
  if [[ "${1:-}" == --hmr ]]; then
    mkdir -p "$local_dir/.runtime"
    compose --profile test run --rm --no-deps browser-test
  fi
}

test_frontend() {
  if (( $# )); then
    local file
    for file in "$@"; do
      if [[ ! "$file" =~ ^(shared/tests|admin/tests|admin/src/lib|boss/tests|provider/src/lib)/[[:alnum:]_.-]+\.test\.ts$ || ! -f "$repo_dir/fronted/$file" ]]; then
        echo "请传入 fronted/ 下现有的测试文件相对路径：$file" >&2
        return 2
      fi
    done
    compose run --rm dependencies sh -c \
      'sh /opt/esports-local/install-deps.sh && exec node --experimental-strip-types --import ./test-loader.mjs --test "$@"' sh "$@"
    return
  fi
  compose run --rm dependencies sh -c \
    'sh /opt/esports-local/install-deps.sh && npm run typecheck && npm test && npm run build'
}

# 后端静态检查，规则集见 services/backend/ruff.toml，与 CI 的 ruff check 同一入口。
lint_backend() {
  compose run --rm dependencies sh -c 'pip install -q ruff==0.17.6 && cd /opt/esports-local/services/backend && ruff check .'
}

test_backend() {
  local profile="$1" test_settings
  local -a run_options=()
  shift
  case "$profile" in
    TestUnit)
      compose --profile test up -d --wait db
      test_settings=config.test_settings
      run_options=(--name "pilot-docker-local-$profile")
      set -- --keepdb "$@"
      ;;
    TestMigrations)
      compose --profile test up -d --wait db
      test_settings=config.migration_test_settings
      ;;
    TestIsolated)
      compose --profile test up -d --wait db
      test_settings=config.isolated_control_test_settings
      run_options=(--name "pilot-docker-local-$profile")
      set -- --keepdb "$@"
      ;;
    TestMySQL|TestMulti)
      compose --profile test up -d --wait db
      test_settings=config.container_test_settings
      if [[ "$profile" == TestMulti ]]; then
        test_settings=config.multitenant_mysql_test_settings
        if [[ $# -eq 0 ]]; then
          set -- orders.tests.test_reservation_transfer_schedule_mysql
        fi
      elif [[ $# -eq 0 ]]; then
        set -- orders.tests.test_reservation_clock_mysql
      fi
      # Docker's unique container name serializes runs that share a fixed test schema.
      run_options=(--name "pilot-docker-local-$profile")
      set -- --keepdb "$@"
      ;;
  esac
  compose --profile test run --rm --build ${run_options[@]+"${run_options[@]}"} backend-test python manage.py test \
    --noinput --settings="$test_settings" "$@"
}

test_suite() {
  if [[ $# -gt 1 ]]; then
    echo '用法为 deploy/dev.sh Test [quick|funds|integration]' >&2
    return 2
  fi
  case "${1:-quick}" in
    quick)
      test_backend TestUnit \
        stores.test_license_policy.LicensePolicyTests \
        stores.tests_runtime.StoreRuntimeDatabaseTest.test_jwt_cannot_resolve_overlapping_account_in_another_store \
        orders.tests.test_release_flow.ReleaseFlowTest.test_manual_receipt_to_order_to_report_to_wallet \
        orders.tests.test_release_flow.ReleaseFlowTest.test_receipt_and_request_replay_cannot_credit_again \
        engagement.test_funding_wallet.FundingWalletTest.test_mixed_recharge_and_partial_refund_restore_exact_sources \
        orders.tests.test_audition_recording.AuditionRecordingTests.test_single_application_requires_owned_recording_and_boss_can_listen \
        wallet.tests.WithdrawApplyTest.test_apply_success_freezes_balance \
        chat.test_account_workflow.AccountSupportChatTest.test_new_boss_can_chat_and_staff_can_find_current_identity
      ;;
    funds)
      test_backend TestMulti \
        orders.tests.test_staff_audition_mysql.StaffAuditionMySQLTest.test_double_authorization_and_payment_across_wallet_cutover \
        orders.tests.test_precise_discount_store_funding.PreciseDiscountStoreFundingTests.test_mixed_addon_partial_refund_preserves_needed_main_funding
      ;;
    integration)
      verify
      test_backend TestMulti \
        console.test_order_export_multistore_mysql \
        orders.tests.test_staff_audition_mysql \
        orders.tests.test_audition_lifecycle_mysql \
        orders.tests.test_reservation_transfer_schedule_mysql
      test_frontend
      ;;
    *)
      echo '用法为 deploy/dev.sh Test [quick|funds|integration]' >&2
      return 2
      ;;
  esac
}

case "$action" in
  Up)
    compose build provision
    compose up -d --no-build --wait --wait-timeout 1200 gateway worker beat
    verify
    ;;
  Status) compose --profile test ps -a ;;
  Down) compose --profile test stop ;;
  Logs) compose --profile test logs --tail=120 "$@" ;;
  RestartBackend) compose restart backend worker beat ;;
  Reload) compose exec -T gateway nginx -t && compose exec -T gateway nginx -s reload ;;
  Verify) verify "$@" ;;
  Open) open http://pilot.localhost:18080/ ;;
  Manage)
    if [[ -t 0 && -t 1 ]]; then
      compose exec backend python manage.py "$@"
    else
      compose exec -T backend python manage.py "$@"
    fi
    ;;
  Sms)
    [[ "${1:-}" =~ ^[0-9]{11}$ ]] || { echo '用法为 deploy/dev.sh Sms <本机测试手机号>' >&2; exit 2; }
    compose exec -T sms-outbox redis-cli GET "pilot:sms:$1"
    ;;
  Test) test_suite "$@" ;;
  TestFrontend) test_frontend "$@" ;;
  LintBackend) lint_backend ;;
  TestUnit|TestMigrations|TestIsolated|TestMySQL|TestMulti) test_backend "$action" "$@" ;;
  *)
    echo '用法为 deploy/dev.sh Up|Status|Down|Logs|RestartBackend|Reload|Verify [--hmr]|Open|Manage|Sms|Test [quick|funds|integration]|TestFrontend|LintBackend|TestUnit|TestMigrations|TestIsolated|TestMySQL|TestMulti' >&2
    exit 2
    ;;
esac
