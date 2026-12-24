#!/usr/bin/env python3
"""响应外壳守卫：禁止再手写错误体、再翻炒缓存头。

为什么要有这条守卫：`{'code': 409, 'errorCode': 'X', 'msg': '...'}` 这种错误体
在本仓库曾手写在 326 处、79 个文件里；「给敏感接口加 no-store/no-cache」的
`finalize_response` 重写了 7 份；`_response()` 5 份、`_error()` 3 份。同一个
响应形态有很多种写法时，改一次口径就要满仓库找，而且漏掉哪一处从外部看不出来。

现在这套语义只在 common/api_envelope.py 里实现一次。本脚本负责拦住回退。

用法：
  python3 scripts/check_canonical_envelope.py           检查（CI 用），退出码 1 表示有回退
  python3 scripts/check_canonical_envelope.py --report  只列出当前手写点，不判失败

口径：
- 只查 services/backend 下的非迁移代码。
- 测试文件不查：测试里出现字面量响应体是有意的参照，它就该独立于被测代码。
- common/api_envelope.py 自身不查：它就是唯一实现。
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent / 'services' / 'backend'

SKIP_DIRS = {'migrations', '__pycache__', '.venv', 'node_modules', 'staticfiles', 'media'}
ALLOWED = {BACKEND / 'common' / 'api_envelope.py'}

# 错误体允许的键：三件套之外只允许这些业务附加字段。
ENVELOPE_KEYS = {'code', 'errorCode', 'msg'}
ALLOWED_EXTRA_KEYS = {'data', 'detail', 'status', 'error', 'fields', 'retryAfter'}
# 成功体（code 0）可以只有 code/msg，它不承载错误语义，不在这里拦。
SUCCESS_CODE = 0

RESPONSE_NAMES = {'Response', 'JsonResponse'}
# 只拦语义无歧义的：给响应加缓存头的 finalize_response 已经统一到 NoStoreCacheMixin。
# `_response()`/`_fail()` 这类名字在本仓库另有正当用途（返回 dict、带审计副作用），
# 不在这里一刀切。
BANNED_DEFS = {'finalize_response'}

BASELINE = Path(__file__).resolve().parent / 'canonical-envelope-baseline.json'


def is_test_file(path: Path) -> bool:
    return path.name.startswith('test_')


def iter_sources():
    for path in sorted(BACKEND.rglob('*.py')):
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        if is_test_file(path) or path in ALLOWED:
            continue
        yield path


def dict_keys(node: ast.Dict):
    keys = []
    for key in node.keys:
        if isinstance(key, ast.Constant) and isinstance(key.value, str):
            keys.append(key.value)
        else:
            return None  # 普通/解包键，不是错误体字面量
    return keys


def find_issues(path: Path):
    tree = ast.parse(path.read_text())
    issues = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in BANNED_DEFS:
            issues.append(f'第 {node.lineno} 行：又定义了本地壳子 def {node.name}()')
        if not isinstance(node, ast.Call):
            continue
        name = getattr(node.func, 'id', None) or getattr(node.func, 'attr', None)
        if name not in RESPONSE_NAMES or not node.args:
            continue
        first = node.args[0]
        if not isinstance(first, ast.Dict):
            continue
        keys = dict_keys(first)
        if keys is None or 'msg' not in keys:
            continue
        if 'errorCode' not in keys:
            # 迁移后仍手写 {code, msg} 的，就是又回到了旧外壳。
            code = first.values[keys.index('code')] if 'code' in keys else None
            if isinstance(code, ast.Constant) and code.value == SUCCESS_CODE:
                continue
            if 'code' not in keys:
                continue
            issues.append(f'第 {node.lineno} 行：旧错误体（缺 errorCode）{sorted(keys)}')
            continue
        if not set(keys) <= ENVELOPE_KEYS | ALLOWED_EXTRA_KEYS:
            continue
        issues.append(f'第 {node.lineno} 行：手写错误体 {sorted(keys)}')
    return issues


def main() -> int:
    report = '--report' in sys.argv
    write_baseline = '--write-baseline' in sys.argv
    # 按 app 聚合，不按文件：模块拆分会把同一批手写错误体搬到新文件名下，
    # 按文件冻结就会把「搬家」报成「新增」。口径见 ADR 0011。
    hits: dict[str, list[tuple[str, str]]] = {}
    for path in iter_sources():
        try:
            issues = find_issues(path)
        except SyntaxError as exc:
            print(f'{path.relative_to(BACKEND)}: 解析失败：{exc}')
            return 2
        if not issues:
            continue
        rel = path.relative_to(BACKEND).as_posix()
        app = rel.split('/', 1)[0]
        hits.setdefault(app, []).extend((rel, issue) for issue in issues)

    counts = {app: len(items) for app, items in sorted(hits.items())}

    if write_baseline:
        import json
        BASELINE.write_text(json.dumps(counts, indent=2, ensure_ascii=False) + '\n')
        print(f'已写入基线：{len(counts)} 个 app / {sum(counts.values())} 处')
        return 0

    if report:
        total = sum(counts.values())
        print(f'响应外壳守卫：当前 {total} 处手写错误体/本地壳子，分布在 {len(counts)} 个 app')
        for app, items in sorted(hits.items()):
            print(f'  {app}: {len(items)} 处')
            for rel, issue in items[:5]:
                print(f'    {rel}: {issue}')
        return 0

    import json
    baseline = json.loads(BASELINE.read_text()) if BASELINE.exists() else {}
    regressions = {app: (now, baseline.get(app, 0), hits[app])
                   for app, now in counts.items() if now > baseline.get(app, 0)}
    if not regressions:
        print(f'响应外壳守卫：没有新增回退（基线内待收敛 {sum(counts.values())} 处）。')
        return 0
    print(f'响应外壳守卫：{len(regressions)} 个 app 新增了手写错误体/本地壳子')
    for app, (now, allowed, items) in sorted(regressions.items()):
        print(f'  {app}: {now} 处（基线 {allowed}）')
        for rel, issue in items[:3]:
            print(f'    {rel} {issue}')
    print('改法：错误响应用 common.api_envelope 的 error_response()/fail()/error_from_status()；')
    print('      error_from_status() 是旧接口迁移期的缺省写法（业务码按 HTTP 状态给名）。')
    print('普通 JSON 用 json_response()，不回缓存用 NoStoreCacheMixin。')
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
