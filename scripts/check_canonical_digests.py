#!/usr/bin/env python3
"""规范摘要守卫：禁止手写 sha256(json.dumps(...)) 及拆行变量流求凭证指纹。

为什么要有这条守卫：同一个语义（「把结构化成规范 JSON 后取摘要」）在本仓库
曾分散在 100 多个文件里，各自手写 json.dumps 的关键字。看似无害，实际有两类
真实风险：

1. 关键字漏写会静默改变字节。少一个 sort_keys、多写一个空格分隔符，摘要就
   换了值，而它已经被写进凭证行，历史记录再也核对不上。
2. 换个文件重写一遍，就多一套「标准」。改口径时要满仓库找。

现在这套语义只在 common/canonical_json.py 里实现一次，每种历史写法的字节
输出由 common/test_canonical_json.py 逐条钉死。本脚本用 Python AST 扫描：
- 内联写法：`hashlib.sha256(json.dumps(...).encode(...))`
- 拆行写法：`raw = json.dumps(...); hashlib.sha256(raw.encode(...))`
- 同文件辅助函数包装：`raw = _canonical(...); hashlib.sha256(raw)` / `_sha(json.dumps(...))`
- `salted_hmac(..., json.dumps(...))` / `hmac.new(..., json.dumps(...), ...)`

用法：
  python3 scripts/check_canonical_digests.py           检查（CI 用），发现越界退出码 1
  python3 scripts/check_canonical_digests.py --report  只列出当前检测到的点，不判失败

口径：
- 只查 services/backend 下的非迁移代码。
- 测试文件不查：测试里出现字面量 sha256(json.dumps(...)) 是有意的参照实现，
  它就该独立于被测代码，才能发现口径漂移。
- common/canonical_json.py 自身不查：它就是唯一实现。
- RATCHET_BASELINE 记录仅存的特殊编码器（如 DjangoJSONEncoder、外部网关协议正文），
  只许减不许增，新增任何未登记手写摘要一律阻断。
"""
from __future__ import annotations

import ast
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent / 'services' / 'backend'

SKIP_DIRS = {'migrations', '__pycache__', '.venv', 'node_modules', 'staticfiles', 'media'}
ALLOWED = {BACKEND / 'common' / 'canonical_json.py'}

HASH_FUNCS = {'sha1', 'sha224', 'sha256', 'sha384', 'sha512', 'md5', 'blake2b', 'blake2s'}

# 历史遗留特殊编码器棘轮（只许减少，禁止新增）。
# 键为相对仓库根目录的路径，值为 (允许处数上限, 保留原因)。
RATCHET_BASELINE: dict[str, tuple[int, str]] = {
    'services/backend/orders/reservation_clock.py': (
        1,
        '使用 cls=DjangoJSONEncoder 序列化日期/Decimal 等对象，与 common.canonical_json 输出存在差异，保留原摘要口径。',
    ),
    'services/backend/stores/platform_setup_catalog.py': (
        2,
        '使用 cls=DjangoJSONEncoder 对目录/配置快照取摘要，保留原摘要口径。',
    ),
    'services/backend/stores/platform_store_setup.py': (
        1,
        '使用 cls=DjangoJSONEncoder 对预存/VIP 配置快照取摘要，保留原摘要口径。',
    ),
    'services/backend/users/sms_transport.py': (
        1,
        '腾讯云短信 TC3-HMAC-SHA256 外部 HTTP 请求正文与签名体（按写入顺序序列化）。',
    ),
    'services/backend/wallet/receipts.py': (
        1,
        '使用 cls=DjangoJSONEncoder 对钱包幂等回执载荷取摘要，保留原摘要口径。',
    ),
}


@dataclass(frozen=True)
class Hit:
    path: Path
    line: int
    dumps_line: int
    snippet: str


def is_test_file(path: Path) -> bool:
    if path.name == 'conftest.py':
        return True
    if path.name.startswith('test_'):
        return True
    return 'tests' in path.parts


def _collect_imports(tree: ast.Module) -> tuple[set[str], set[str], set[str], set[str], set[str], set[str]]:
    json_modules: set[str] = set()
    json_dumps_names: set[str] = set()
    hashlib_modules: set[str] = set()
    hash_funcs: set[str] = set()
    hmac_modules: set[str] = set()
    salted_hmac_names: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                asname = alias.asname or alias.name.split('.')[0]
                if alias.name == 'json':
                    json_modules.add(asname)
                elif alias.name == 'hashlib':
                    hashlib_modules.add(asname)
                elif alias.name == 'hmac':
                    hmac_modules.add(asname)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ''
            for alias in node.names:
                asname = alias.asname or alias.name
                if mod == 'json' and alias.name == 'dumps':
                    json_dumps_names.add(asname)
                elif mod == 'hashlib' and alias.name in HASH_FUNCS:
                    hash_funcs.add(asname)
                elif mod == 'django.utils.crypto' and alias.name == 'salted_hmac':
                    salted_hmac_names.add(asname)
                elif mod == 'hmac' and alias.name in {'new', 'digest'}:
                    hash_funcs.add(f'hmac:{alias.name}:{asname}')
    return json_modules, json_dumps_names, hashlib_modules, hash_funcs, hmac_modules, salted_hmac_names


class _ModuleAnalyzer:
    def __init__(self, tree: ast.Module, source_lines: list[str], rel_path: Path) -> None:
        self.tree = tree
        self.source_lines = source_lines
        self.rel_path = rel_path
        (
            self.json_modules,
            self.json_dumps_names,
            self.hashlib_modules,
            self.hash_funcs,
            self.hmac_modules,
            self.salted_hmac_names,
        ) = _collect_imports(tree)
        self.dumps_helpers: set[str] = set()
        self.hash_helpers: dict[str, set[int]] = {}
        self.hits: list[Hit] = []

    def _is_json_dumps_call(self, node: ast.Call) -> bool:
        func = node.func
        if (isinstance(func, ast.Attribute) and func.attr == 'dumps'
                and isinstance(func.value, ast.Name) and func.value.id in self.json_modules):
            return True
        return isinstance(func, ast.Name) and func.id in self.json_dumps_names

    def _hash_sink_arg_indices(self, node: ast.Call) -> tuple[list[int], list[str]]:
        """Return (positional indices, keyword names) consumed as payload by a hash call."""
        func = node.func
        if isinstance(func, ast.Attribute):
            if isinstance(func.value, ast.Name):
                mod = func.value.id
                if mod in self.hashlib_modules:
                    if func.attr in HASH_FUNCS:
                        return [0], ['data', 'string']
                    if func.attr == 'new':
                        return [1], ['data']
                if mod in self.hmac_modules and func.attr in {'new', 'digest'}:
                    return [1], ['msg']
            if func.attr == 'update':
                return [0], []
        elif isinstance(func, ast.Name):
            if func.id in self.hash_funcs:
                return [0], ['data', 'string']
            if func.id in self.salted_hmac_names:
                return [1], ['value']
            if func.id in self.hash_helpers:
                return sorted(self.hash_helpers[func.id]), []
        return [], []

    def _is_hasher_init(self, node: ast.Call) -> bool:
        func = node.func
        if (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)
                and func.value.id in self.hashlib_modules and func.attr in HASH_FUNCS | {'new'}):
            return True
        return isinstance(func, ast.Name) and func.id in self.hash_funcs

    _PASSTHROUGH_METHODS = frozenset({
        'encode', 'decode', 'strip', 'lstrip', 'rstrip', 'replace',
        'lower', 'upper', 'casefold', 'format', 'join',
    })
    _PASSTHROUGH_BUILTINS = frozenset({'bytes', 'str', 'bytearray', 'memoryview'})

    def _expr_dumps_line(self, expr: ast.AST | None, tainted: dict[str, int]) -> int | None:
        if expr is None:
            return None
        if isinstance(expr, ast.Name):
            return tainted.get(expr.id)
        if isinstance(expr, ast.Call):
            if self._is_json_dumps_call(expr):
                return expr.lineno
            if isinstance(expr.func, ast.Name):
                if expr.func.id in self.dumps_helpers:
                    return expr.lineno
                if expr.func.id in self._PASSTHROUGH_BUILTINS:
                    for arg in expr.args:
                        found = self._expr_dumps_line(arg, tainted)
                        if found is not None:
                            return found
                return None
            if isinstance(expr.func, ast.Attribute) and expr.func.attr in self._PASSTHROUGH_METHODS:
                recv = self._expr_dumps_line(expr.func.value, tainted)
                if recv is not None:
                    return recv
                for arg in expr.args:
                    found = self._expr_dumps_line(arg, tainted)
                    if found is not None:
                        return found
                return None
            return None
        if isinstance(expr, (ast.BinOp, ast.JoinedStr, ast.FormattedValue, ast.IfExp, ast.Subscript, ast.Tuple, ast.List)):
            for child in ast.iter_child_nodes(expr):
                found = self._expr_dumps_line(child, tainted)
                if found is not None:
                    return found
        return None

    def _assign_targets(self, target: ast.AST, value_line: int | None, tainted: dict[str, int]) -> None:
        if isinstance(target, ast.Name):
            if value_line is not None:
                tainted[target.id] = value_line
            else:
                tainted.pop(target.id, None)
        elif isinstance(target, (ast.Tuple, ast.List)):
            for elt in target.elts:
                self._assign_targets(elt, value_line, tainted)

    def _scan_expr_calls(
        self,
        expr: ast.AST | None,
        tainted: dict[str, int],
        hasher_vars: set[str],
        *,
        record_hits: bool,
        param_names: dict[str, int] | None = None,
        sink_param_indices: set[int] | None = None,
    ) -> None:
        if expr is None:
            return
        for node in ast.walk(expr):
            if isinstance(node, ast.Lambda):
                # Handled when assigned or scanned directly; avoid walking body with outer tainted mistakenly
                continue
            if not isinstance(node, ast.Call):
                continue
            pos_indices, kw_names = self._hash_sink_arg_indices(node)
            if (isinstance(node.func, ast.Attribute) and node.func.attr == 'update'
                    and not (isinstance(node.func.value, ast.Name) and node.func.value.id in hasher_vars)):
                pos_indices, kw_names = [], []
            if not pos_indices and not kw_names:
                continue
            args_to_check: list[ast.AST] = []
            for idx in pos_indices:
                if idx < len(node.args):
                    args_to_check.append(node.args[idx])
            for kw in node.keywords:
                if kw.arg in kw_names:
                    args_to_check.append(kw.value)
            for arg in args_to_check:
                if param_names is not None and sink_param_indices is not None:
                    p_tainted = {p: 1 for p in param_names}
                    if self._expr_dumps_line(arg, p_tainted) is not None:
                        for sub in ast.walk(arg):
                            if isinstance(sub, ast.Name) and sub.id in param_names:
                                sink_param_indices.add(param_names[sub.id])
                if record_hits:
                    dumps_line = self._expr_dumps_line(arg, tainted)
                    if dumps_line is not None:
                        snippet = self.source_lines[node.lineno - 1].strip()[:110]
                        self.hits.append(Hit(self.rel_path, node.lineno, dumps_line, snippet))

    def _scan_block(
        self,
        stmts: list[ast.stmt],
        tainted: dict[str, int],
        hasher_vars: set[str],
        *,
        record_hits: bool,
        returns_dumps: list[bool] | None = None,
        param_names: dict[str, int] | None = None,
        sink_param_indices: set[int] | None = None,
    ) -> None:
        for stmt in stmts:
            if isinstance(stmt, ast.Assign):
                # Handle lambda hash helper: sha = lambda data: hashlib.sha256(data).hexdigest()
                if isinstance(stmt.value, ast.Lambda) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                    lparams = {a.arg: idx for idx, a in enumerate(stmt.value.args.args)}
                    lsinks: set[int] = set()
                    self._scan_expr_calls(
                        stmt.value.body,
                        {},
                        set(),
                        record_hits=False,
                        param_names=lparams,
                        sink_param_indices=lsinks,
                    )
                    if lsinks:
                        self.hash_helpers[stmt.targets[0].id] = lsinks
                self._scan_expr_calls(
                    stmt.value,
                    tainted,
                    hasher_vars,
                    record_hits=record_hits,
                    param_names=param_names,
                    sink_param_indices=sink_param_indices,
                )
                dumps_line = self._expr_dumps_line(stmt.value, tainted)
                for target in stmt.targets:
                    self._assign_targets(target, dumps_line, tainted)
                    if isinstance(target, ast.Name):
                        if isinstance(stmt.value, ast.Call) and self._is_hasher_init(stmt.value):
                            hasher_vars.add(target.id)
                        elif dumps_line is not None or not isinstance(stmt.value, ast.Call):
                            hasher_vars.discard(target.id)
            elif isinstance(stmt, ast.AnnAssign):
                self._scan_expr_calls(
                    stmt.value,
                    tainted,
                    hasher_vars,
                    record_hits=record_hits,
                    param_names=param_names,
                    sink_param_indices=sink_param_indices,
                )
                dumps_line = self._expr_dumps_line(stmt.value, tainted)
                self._assign_targets(stmt.target, dumps_line, tainted)
            elif isinstance(stmt, ast.AugAssign):
                self._scan_expr_calls(
                    stmt.value,
                    tainted,
                    hasher_vars,
                    record_hits=record_hits,
                    param_names=param_names,
                    sink_param_indices=sink_param_indices,
                )
                dumps_line = self._expr_dumps_line(stmt.value, tainted)
                if dumps_line is not None and isinstance(stmt.target, ast.Name):
                    tainted.setdefault(stmt.target.id, dumps_line)
            elif isinstance(stmt, ast.Return):
                self._scan_expr_calls(
                    stmt.value,
                    tainted,
                    hasher_vars,
                    record_hits=record_hits,
                    param_names=param_names,
                    sink_param_indices=sink_param_indices,
                )
                # Only treat helper as dumps-producer if it does NOT directly hash it inside
                # and returns a dumps-tainted value.
                if returns_dumps is not None and self._expr_dumps_line(stmt.value, tainted) is not None:
                    returns_dumps.append(True)
            elif isinstance(stmt, ast.Expr):
                self._scan_expr_calls(
                    stmt.value,
                    tainted,
                    hasher_vars,
                    record_hits=record_hits,
                    param_names=param_names,
                    sink_param_indices=sink_param_indices,
                )
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self._analyze_func(stmt, tainted, hasher_vars, record_hits=record_hits)
            elif isinstance(stmt, ast.ClassDef):
                self._scan_block(stmt.body, dict(tainted), set(hasher_vars), record_hits=record_hits)
            elif isinstance(stmt, ast.If):
                self._scan_expr_calls(stmt.test, tainted, hasher_vars, record_hits=record_hits)
                t_then, h_then = dict(tainted), set(hasher_vars)
                t_else, h_else = dict(tainted), set(hasher_vars)
                self._scan_block(
                    stmt.body, t_then, h_then, record_hits=record_hits,
                    returns_dumps=returns_dumps, param_names=param_names, sink_param_indices=sink_param_indices,
                )
                self._scan_block(
                    stmt.orelse, t_else, h_else, record_hits=record_hits,
                    returns_dumps=returns_dumps, param_names=param_names, sink_param_indices=sink_param_indices,
                )
                # Conservative merge across branches
                merged = dict(t_else)
                merged.update(t_then)
                tainted.clear()
                tainted.update(merged)
                hasher_vars.update(h_then | h_else)
            elif isinstance(stmt, (ast.For, ast.AsyncFor)):
                self._scan_expr_calls(stmt.iter, tainted, hasher_vars, record_hits=record_hits)
                self._scan_block(
                    stmt.body + stmt.orelse, tainted, hasher_vars, record_hits=record_hits,
                    returns_dumps=returns_dumps, param_names=param_names, sink_param_indices=sink_param_indices,
                )
            elif isinstance(stmt, ast.While):
                self._scan_expr_calls(stmt.test, tainted, hasher_vars, record_hits=record_hits)
                self._scan_block(
                    stmt.body + stmt.orelse, tainted, hasher_vars, record_hits=record_hits,
                    returns_dumps=returns_dumps, param_names=param_names, sink_param_indices=sink_param_indices,
                )
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                for item in stmt.items:
                    self._scan_expr_calls(item.context_expr, tainted, hasher_vars, record_hits=record_hits)
                self._scan_block(
                    stmt.body, tainted, hasher_vars, record_hits=record_hits,
                    returns_dumps=returns_dumps, param_names=param_names, sink_param_indices=sink_param_indices,
                )
            elif isinstance(stmt, ast.Try):
                self._scan_block(
                    stmt.body, tainted, hasher_vars, record_hits=record_hits,
                    returns_dumps=returns_dumps, param_names=param_names, sink_param_indices=sink_param_indices,
                )
                for handler in stmt.handlers:
                    self._scan_block(
                        handler.body, tainted, hasher_vars, record_hits=record_hits,
                        returns_dumps=returns_dumps, param_names=param_names, sink_param_indices=sink_param_indices,
                    )
                self._scan_block(
                    stmt.orelse + stmt.finalbody, tainted, hasher_vars, record_hits=record_hits,
                    returns_dumps=returns_dumps, param_names=param_names, sink_param_indices=sink_param_indices,
                )
            elif isinstance(stmt, ast.Assert):
                self._scan_expr_calls(stmt.test, tainted, hasher_vars, record_hits=record_hits)
            elif isinstance(stmt, ast.Raise):
                self._scan_expr_calls(stmt.exc, tainted, hasher_vars, record_hits=record_hits)

    def _analyze_func(
        self,
        node: ast.FunctionDef | ast.AsyncFunctionDef,
        outer_tainted: dict[str, int],
        outer_hashers: set[str],
        *,
        record_hits: bool,
    ) -> None:
        returns_dumps: list[bool] = []
        param_names = {arg.arg: idx for idx, arg in enumerate(node.args.args)}
        inner_tainted = {k: v for k, v in outer_tainted.items() if k not in param_names}
        inner_hashers = {h for h in outer_hashers if h not in param_names}
        sink_param_indices: set[int] = set()
        self._scan_block(
            node.body,
            inner_tainted,
            inner_hashers,
            record_hits=record_hits,
            returns_dumps=returns_dumps,
            param_names=param_names,
            sink_param_indices=sink_param_indices,
        )
        if returns_dumps:
            self.dumps_helpers.add(node.name)
        if sink_param_indices:
            self.hash_helpers[node.name] = sink_param_indices

    def analyze(self) -> list[Hit]:
        # Pass 1: discover module-level dumps-producer helpers and hash-sink helpers
        self._scan_block(self.tree.body, {}, set(), record_hits=False)
        # Pass 2: run flow-sensitive detection with discovered helpers
        self.hits = []
        self._scan_block(self.tree.body, {}, set(), record_hits=True)
        # Deduplicate hits by (line, dumps_line)
        seen: set[tuple[int, int]] = set()
        unique: list[Hit] = []
        for hit in self.hits:
            key = (hit.line, hit.dumps_line)
            if key not in seen:
                seen.add(key)
                unique.append(hit)
        return unique


def scan_file(path: Path, rel_path: Path) -> list[Hit]:
    text = path.read_text(encoding='utf-8', errors='replace')
    if 'dumps' not in text:
        return []
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    analyzer = _ModuleAnalyzer(tree, text.splitlines(), rel_path)
    return analyzer.analyze()


def scan() -> list[Hit]:
    hits: list[Hit] = []
    repo_root = BACKEND.parent.parent
    for path in sorted(BACKEND.rglob('*.py')):
        if SKIP_DIRS & set(path.parts):
            continue
        if path in ALLOWED or is_test_file(path):
            continue
        hits.extend(scan_file(path, path.relative_to(repo_root)))
    return hits


def main() -> int:
    hits = scan()
    report_only = '--report' in sys.argv[1:]

    if report_only:
        if not hits:
            print('规范摘要守卫：未发现手写 json.dumps 摘要。')
            return 0
        print('规范摘要守卫（--report）：检测到以下 json.dumps -> 摘要/HMAC 调用：')
        for hit in hits:
            tag = ' [RATCHETED]' if str(hit.path) in RATCHET_BASELINE else ''
            print(f'  {hit.path}:{hit.line} (dumps@{hit.dumps_line}){tag}  {hit.snippet}')
        print(f'\n共 {len(hits)} 处（仅报告，不判失败）。')
        return 0

    counts = Counter(str(hit.path) for hit in hits)
    violations: list[Hit] = []
    overflows: list[tuple[str, int, int]] = []

    for hit in hits:
        rel = str(hit.path)
        if rel not in RATCHET_BASELINE:
            violations.append(hit)

    for rel, count in sorted(counts.items()):
        if rel in RATCHET_BASELINE:
            limit, _reason = RATCHET_BASELINE[rel]
            if count > limit:
                overflows.append((rel, limit, count))

    if not violations and not overflows:
        ratcheted_total = sum(counts.values())
        print(
            '规范摘要守卫通过：未发现未迁移的手写 json.dumps 摘要'
            f'（保留特殊编码器棘轮 {ratcheted_total} 处 / {len(counts)} 个文件）。'
        )
        return 0

    if violations:
        print('规范摘要守卫：以下位置仍在手写 json.dumps 摘要，请改用 common.canonical_json：')
        for hit in violations:
            print(f'  {hit.path}:{hit.line} (dumps@{hit.dumps_line})  {hit.snippet}')
    if overflows:
        print('规范摘要守卫：以下棘轮文件新增了手写 json.dumps 摘要：')
        for rel, limit, count in overflows:
            print(f'  {rel}: 基线 {limit} → 当前 {count}')

    print('\n语义等价对照见 services/backend/common/test_canonical_json.py。')
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
