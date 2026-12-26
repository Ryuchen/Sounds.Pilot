"""全量用例守卫：只拦「新增失败」，不要求存量失败清零。

只接受完整的 Django 测试结果。CI 传入实际退出码，区分已知失败与执行中断。
用 --write-baseline 收紧已修复的条目，不允许写入新失败。

用法：
  python3 scripts/check_test_baseline.py --log /tmp/suite.log           比对（CI 用）
  python3 scripts/check_test_baseline.py --log /tmp/full-v2.log --exit-code 1 --write-baseline --fixed-ids confirmed.txt
口径见 docs/development/topics/architecture/decisions/0012-known-failing-tests-baseline.md
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

BASELINE = Path(__file__).resolve().parent / 'known-failing-tests.txt'

# django 的 unittest 输出：`FAIL: test_x (module.Class.test_x)` / `ERROR: test_y (...)`
HEADER = re.compile(r'^(?:FAIL|ERROR): (\S+) \(([^)]+)\)', re.MULTILINE)


RESULT = re.compile(
    r'^Ran (\d+) tests? in [\d.]+s\n\n(OK|FAILED)(?: \(([^)]+)\))?$',
    re.MULTILINE,
)


def parse_failures(log_path: Path, exit_code: int | None = None) -> set[str]:
    text = log_path.read_text(errors='replace')
    summaries = list(RESULT.finditer(text))
    if len(summaries) != 1:
        raise ValueError('缺少完整的 Django 测试结果，或日志包含多次运行')
    summary = summaries[0]
    if 'Traceback (most recent call last):' in text[summary.end():]:
        raise ValueError('测试汇总后仍有未处理的异常')
    ran, status, details = summary.groups()
    discovered = re.findall(r'^Found (\d+) test\(s\)\.', text, re.MULTILINE)
    if not int(ran) or discovered != [ran]:
        raise ValueError(f'测试数量异常，发现 {discovered}，运行 {ran}')
    counts = {}
    if details:
        for item in details.split(', '):
            key, count = item.split('=')
            counts[key] = int(count)
    if counts.get('unexpected successes') or counts.get('skipped', 0) == int(ran):
        raise ValueError('存在意外成功或全部用例被跳过')
    headers = HEADER.findall(text)
    # 子测试会多次报告同一方法。先核对报告条数，再按用例名去重。
    if (len(headers) != counts.get('failures', 0) + counts.get('errors', 0)
            or bool(headers) != (status == 'FAILED')):
        raise ValueError('失败明细和汇总不一致')
    if exit_code is not None and exit_code != int(status == 'FAILED'):
        raise ValueError(f'测试进程退出码 {exit_code} 与 {status} 不符')
    return {dotted.strip() for _, dotted in headers}


TEST_START = re.compile(r'^test\w* \(([\w.]+)\)', re.MULTILINE)


def verbose_results(text: str) -> dict[str, str]:
    """只认 -v2 的方法级结果。跳过、子测试失败和缺失结果都不能视为通过。"""
    starts = []
    for match in TEST_START.finditer(text):
        # unittest 在子测试失败后可能再次打印所属方法的标题。
        if starts and starts[-1][1] == match[1] and '\n  test' in text[starts[-1].end():match.start()]:
            continue
        starts.append(match)
    results = {}
    for index, match in enumerate(starts):
        name = match[1]
        if name in results:
            raise ValueError(f'日志重复执行了 {name}')
        end = starts[index + 1].start() if index + 1 < len(starts) else len(text)
        block = text[match.end():end].split('\n' + '=' * 70, 1)[0]
        statuses = re.findall(r'(?:^| \.\.\. )(ok|ERROR|FAIL|skipped|expected failure|unexpected success)(?: |$)', block, re.MULTILINE)
        results[name] = statuses[0] if len(statuses) == 1 else 'unknown'
    return results


def discover_sqlite_ids() -> set[str]:
    """在独立进程发现当前 SQLite 全集，不初始化数据库。"""
    code = """
import os, django
os.environ['DJANGO_SETTINGS_MODULE'] = 'config.test_settings'
django.setup()
from config.test_runner import StoreContextRunner
from django.test.utils import iter_test_cases
suite = StoreContextRunner(verbosity=0).build_suite([])
for case in iter_test_cases(suite):
    print(case.id())
"""
    run = subprocess.run([sys.executable, '-c', code], cwd=BASELINE.parents[1] / 'services/backend',
                         stdout=subprocess.PIPE, text=True, check=True)
    return set(run.stdout.splitlines())


def confirm_removals(log_path, exit_code, fixed_ids, candidates,
                     mysql_log=None, mysql_exit_code=None):
    if exit_code is None or fixed_ids is None:
        raise ValueError('收紧基线需要实际退出码和 --fixed-ids 已确认修复清单')
    confirmed = set(fixed_ids.read_text().split())
    if not confirmed or not confirmed <= candidates:
        raise ValueError('清单只能包含原基线中本轮没有失败的编号')
    text = log_path.read_text(errors='replace')
    results = verbose_results(text)
    if len(results) != int(RESULT.search(text)[1]) or set(results) != discover_sqlite_ids():
        raise ValueError('收紧基线必须使用同一版本的完整 SQLite -v2 日志')
    unresolved = {name for name in confirmed if results.get(name) != 'ok'}
    if not unresolved:
        return confirmed
    if mysql_log is None:
        raise ValueError('已确认清单中含跳过、未执行或无明确通过记录的用例')
    if any(results.get(name) != 'skipped' for name in unresolved):
        raise ValueError('MySQL 佐证只适用于全量 SQLite 中为 skipped 的用例')
    if mysql_exit_code is None:
        raise ValueError('MySQL 佐证日志须同时传入 --mysql-verified-exit-code')
    parse_failures(mysql_log, mysql_exit_code)
    mysql_results = verbose_results(mysql_log.read_text(errors='replace'))
    if any(mysql_results.get(name) != 'ok' for name in unresolved):
        raise ValueError('MySQL 佐证日志未确认全部跳过项以 ok 通过')
    return confirmed


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--log', required=True, type=Path, help='测试输出日志')
    parser.add_argument('--exit-code', type=int, help='Django 测试进程退出码')
    parser.add_argument('--write-baseline', action='store_true', help='只移除已确认修复且全量通过的用例')
    parser.add_argument('--fixed-ids', type=Path, help='确认修复的完整用例名，每行一个')
    parser.add_argument('--mysql-verified-log', type=Path,
                        help='隔离 MySQL -v 2 佐证日志，仅佐证全量 SQLite 中 skipped 的用例')
    parser.add_argument('--mysql-verified-exit-code', type=int, help='MySQL 佐证测试进程实际退出码')
    args = parser.parse_args()

    try:
        current = parse_failures(args.log, args.exit_code)
        baseline = set(BASELINE.read_text().split())
    except (OSError, ValueError) as error:
        print(f'用例守卫无法判定结果：{error}', file=sys.stderr)
        return 2

    new = sorted(current - baseline)
    fixed = sorted(baseline - current)
    if args.write_baseline and not new:
        if not fixed:
            print('没有可移除的已知失败')
            return 0
        try:
            confirmed = confirm_removals(args.log, args.exit_code, args.fixed_ids, set(fixed),
                                         mysql_log=args.mysql_verified_log,
                                         mysql_exit_code=args.mysql_verified_exit_code)
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            print(f'拒绝改写基线：{error}', file=sys.stderr)
            return 2
        remaining = sorted(baseline - confirmed)
        BASELINE.write_text(''.join(f'{name}\n' for name in remaining))
        print(f'移除 {len(confirmed)} 条，基线保留 {len(remaining)} 条')
        return 0
    if fixed:
        print(f'有 {len(fixed)} 条基线记录本次未报失败，须区分通过、跳过和未运行：')
        for name in fixed[:5]:
            print(f'  + {name}')
    if not new:
        print(f'用例守卫：没有新增失败（已知失败 {len(current)} 条，基线 {len(baseline)} 条）。')
        return 0
    print(f'用例守卫：新增 {len(new)} 条失败')
    for name in new[:40]:
        print(f'  ! {name}')
    if len(new) > 40:
        print(f'  ……另有 {len(new) - 40} 条')
    return 1


if __name__ == '__main__':
    sys.exit(main())
