"""后端模块依赖守卫：冻结现有跨 app 依赖，拦住新增。

各应用间已有双向引用，实际数量用 --report 核对。当前规则是
「已经存在的依赖边只许减少，不许新增」，让后续每一轮治理的下降量可度量。

用法：
  python3 scripts/check_backend_layering.py           检查（CI 用），发现问题退出码 1
  python3 scripts/check_backend_layering.py --update  当前状态存为新基线
  python3 scripts/check_backend_layering.py --report  只打印当前依赖图，不比对

基线文件：scripts/backend-layering-baseline.json

口径（2026-12-08 修订，见 ADR 0010）：
- 只统计 app 之间的 import，app 内 import 不记。
- 测试文件（test_*.py、tests/、conftest.py）不统计：
  测试引用多个 app 是正常的，计进去会淹没真实耦合。
- **阻断的是「依赖关系」本身**：A→B 只要有 import 就算一条边，基线里没有这条边就失败。
- **延迟 import 单独计数并只许减少**：函数体内 import 是绕开循环依赖的补救手段，
  新增它等于承认依赖方向有问题，所以照旧冻结。
- `common` 是共享工具层（金额、摘要、参数解析、响应外壳），不持有业务状态，
  不作为被冻结的目标：各 app 依赖它是收敛重复实现的方向。
- 顶层 import 的**条数**不再作为门禁，只打印：把一个 7000 行的模块拆成 7 个，
  每个模块各写一遍 import，条数必然翻几倍，但依赖关系没变。用条数当门禁
  只会逼人为了过检查去合文件。

历史：2026-12 之前按 (app_a, app_b, 顶层/延迟) 分别冻结条数。拆了
console/views.py（7190 行 → 7 个领域模块）和把函数内 import 上提之后，
条数从 86 涨到 306，但没有任何新依赖——旧口径把「文件切分」误报成「新耦合」。
"""
from __future__ import annotations

import json
import re
import sys
from collections import Counter
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent / 'services' / 'backend'
BASELINE = Path(__file__).resolve().parent / 'backend-layering-baseline.json'

# 不参与依赖统计的目录：配置、脚本、静态资源、构建产物。
SKIP_DIRS = {'config', 'scripts', 'staticfiles', '__pycache__', '.venv', 'node_modules'}

# 不记为目标 app 的共享层：`common` 只有纯函数工具（金额、摘要、参数解析、
# 响应外壳），不持有业务状态，也不反向依赖任何业务 app。各 app 依赖它是
# 收敛重复实现的方向，不该被「冻结依赖边」挡住。
SHARED_APPS = {'common'}


def is_test_file(path: Path) -> bool:
    """测试文件不参与统计。"""
    if path.name in ('conftest.py',):
        return True
    # orders/*_test.py 被下单、预约和报单入口导入，属于受检查模块。
    if path.name.startswith('test_'):
        return True
    return 'tests' in path.parts


def apps() -> list[str]:
    return sorted(
        d.name for d in BACKEND.iterdir()
        if d.is_dir() and (d / '__init__.py').exists() and d.name not in SKIP_DIRS
    )


def collect(app_names: list[str]) -> tuple[Counter, Counter, dict]:
    """返回 (顶层依赖条数, 延迟依赖条数, 每文件明细)。键为 ``app_a->app_b``。"""
    pattern = re.compile(r'^(\s*)(?:from|import)\s+(' + '|'.join(app_names) + r')\b')
    top: Counter = Counter()
    lazy: Counter = Counter()
    files: dict[str, dict[str, int]] = {}

    for app in app_names:
        for path in (BACKEND / app).rglob('*.py'):
            if 'migrations' in path.parts or is_test_file(path):
                continue
            rel = str(path.relative_to(BACKEND))
            for line in path.read_text(errors='ignore').splitlines():
                match = pattern.match(line)
                if not match or match.group(2) == app:
                    continue
                if match.group(2) in SHARED_APPS:
                    continue
                key = f'{app}->{match.group(2)}'
                if match.group(1):
                    lazy[key] += 1
                else:
                    top[key] += 1
                files.setdefault(key, Counter())[rel] += 1
    return top, lazy, {k: dict(v) for k, v in files.items()}


def measure() -> dict:
    app_names = apps()
    top, lazy, files = collect(app_names)
    return {
        'apps': app_names,
        'edges': sorted(set(top) | set(lazy)),
        'top': dict(sorted(top.items())),
        'lazy': dict(sorted(lazy.items())),
        'files': {k: dict(sorted(v.items(), key=lambda kv: -kv[1])[:5]) for k, v in sorted(files.items())},
    }


def baseline_edges(baseline: dict) -> set[str]:
    """兼容旧基线：旧格式没有 edges，从 top/lazy 的键推出来。"""
    if 'edges' in baseline:
        return set(baseline['edges'])
    return set(baseline.get('top', {})) | set(baseline.get('lazy', {}))


def report(current: dict) -> None:
    print(f'app 数：{len(current["apps"])}')
    print(f'依赖边：{len(current["edges"])}')
    print(f'顶层跨 app import：{sum(current["top"].values())}')
    print(f'延迟跨 app import：{sum(current["lazy"].values())}')
    print()
    print(f'{"依赖边":28} {"顶层":>6} {"延迟":>6}')
    for key in sorted(current['edges']):
        print(f'{key:28} {current["top"].get(key, 0):6d} {current["lazy"].get(key, 0):6d}')


def check(current: dict) -> int:
    if not BASELINE.exists():
        print(f'缺少基线文件：{BASELINE}', file=sys.stderr)
        print('先运行 --update 生成。', file=sys.stderr)
        return 1
    baseline = json.loads(BASELINE.read_text())
    allowed_edges = baseline_edges(baseline)
    base_lazy = baseline.get('lazy', {})
    problems: list[str] = []

    for key in current['edges']:
        if key not in allowed_edges:
            samples = ', '.join(list(current['files'].get(key, {}))[:3])
            problems.append(f'新增依赖边：{key}    例：{samples}')

    for key, count in current['lazy'].items():
        allowed = base_lazy.get(key, 0)
        if count > allowed:
            samples = ', '.join(list(current['files'].get(key, {}))[:3])
            problems.append(f'延迟 import 增长：{key} {allowed} → {count}    例：{samples}')

    if problems:
        print('后端分层守卫未通过：', file=sys.stderr)
        for item in problems:
            print(f'  {item}', file=sys.stderr)
        print(file=sys.stderr)
        print('说明：新增跨 app 依赖会破坏模块边界。如果确实需要，', file=sys.stderr)
        print('请先在 docs/development/topics/architecture/ 记录理由与依赖方向，', file=sys.stderr)
        print('再运行 --update 更新基线。', file=sys.stderr)
        return 1

    print(
        f'后端分层守卫通过：依赖边 {len(current["edges"])}（基线 {len(allowed_edges)}）、'
        f'顶层 import {sum(current["top"].values())}、延迟 import {sum(current["lazy"].values())}，'
        '无新增依赖边。'
    )
    return 0


def main() -> int:
    current = measure()
    if '--report' in sys.argv:
        report(current)
        return 0
    if '--update' in sys.argv:
        BASELINE.write_text(json.dumps(current, ensure_ascii=False, indent=2) + '\n')
        print(f'已更新基线：{BASELINE}')
        print(f'依赖边 {len(current["edges"])}，顶层 {sum(current["top"].values())}，'
              f'延迟 {sum(current["lazy"].values())}')
        return 0
    return check(current)


if __name__ == '__main__':
    raise SystemExit(main())