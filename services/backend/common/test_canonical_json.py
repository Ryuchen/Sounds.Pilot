"""规范摘要的等价性测试。

这里不是测「能不能算出一个哈希」，而是钉住一件更要紧的事：本模块对每一种
历史写法都必须逐字节复现原来的摘要。已落库的证据行只会拿旧摘要来核对，
一旦字节变了，历史记录就再也对不上，等于把账本改废了。

所以每个用例都直接跟「原来那行手写 json.dumps」比对，而不是跟一个常量比对。
"""
import ast
import hashlib
import importlib.util
import json
import sys
from datetime import datetime, timezone as dt_timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from django.test import SimpleTestCase
from django.utils.crypto import salted_hmac

from common.canonical_json import canonical_json, digest

# 覆盖真实 payload 的几种形态：纯 ASCII、含中文、嵌套字典、列表、含 Decimal。
PAYLOADS = [
    {'order': 12, 'amount': 1000, 'action': 'refund'},
    ['a', 1, {'x': 2, 'y': 3}],
    {'note': '已退款', 'items': [{'name': '上分', 'qty': 2}]},
    {'nested': {'b': 2, 'a': 1}, 'list': [3, 1, 2]},
    [],
    {},
]


class DigestMatchesHistoricalFormsTest(SimpleTestCase):
    """每一种历史写法都要逐字节等值。"""

    def test_canonical_form_matches_sorted_ascii_compact(self):
        for payload in PAYLOADS:
            expected = hashlib.sha256(
                json.dumps(payload, sort_keys=True, separators=(',', ':')).encode()
            ).hexdigest()
            with self.subTest(payload=payload):
                self.assertEqual(digest(payload), expected)

    def test_explicit_ensure_ascii_true_matches_default(self):
        for payload in PAYLOADS:
            expected = hashlib.sha256(
                json.dumps(payload, sort_keys=True, ensure_ascii=True,
                           separators=(',', ':')).encode()
            ).hexdigest()
            with self.subTest(payload=payload):
                self.assertEqual(digest(payload), expected)

    def test_ascii_safe_false_matches_ensure_ascii_false(self):
        for payload in PAYLOADS:
            expected = hashlib.sha256(
                json.dumps(payload, sort_keys=True, ensure_ascii=False,
                           separators=(',', ':')).encode('utf-8')
            ).hexdigest()
            with self.subTest(payload=payload):
                self.assertEqual(digest(payload, ascii_safe=False), expected)

    def test_sorted_keys_false_matches_insertion_order(self):
        for payload in PAYLOADS:
            expected = hashlib.sha256(
                json.dumps(payload, sort_keys=False, separators=(',', ':')).encode()
            ).hexdigest()
            with self.subTest(payload=payload):
                self.assertEqual(digest(payload, sorted_keys=False), expected)

    def test_allow_nan_false_matches_strict_form(self):
        for payload in PAYLOADS:
            expected = hashlib.sha256(
                json.dumps(payload, sort_keys=True, separators=(',', ':'),
                           allow_nan=False).encode()
            ).hexdigest()
            with self.subTest(payload=payload):
                self.assertEqual(digest(payload, allow_nan=False), expected)

    def test_stringify_unknown_matches_default_str(self):
        payload = {'amount': Decimal('12.30'), 'day': '2026-12-07'}
        expected = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(',', ':'), default=str).encode()
        ).hexdigest()
        self.assertEqual(digest(payload, stringify_unknown=True), expected)

    def test_loose_separators_match_default_dumps(self):
        payload = ['a', {'x': 1, 'y': 2}]
        expected = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        self.assertEqual(digest(payload, compact=False), expected)

    def test_unsorted_utf8_combination_matches_direct_dumps(self):
        """三处「意图指纹」用 sorted_keys=False + ascii_safe=False，必须逐字节一致。"""
        for payload in PAYLOADS:
            expected = hashlib.sha256(
                json.dumps(payload, ensure_ascii=False,
                           separators=(',', ':')).encode()
            ).hexdigest()
            with self.subTest(payload=payload):
                self.assertEqual(
                    digest(payload, sorted_keys=False, ascii_safe=False), expected)


class DigestSemanticsTest(SimpleTestCase):
    """把「哪种写法会改变摘要」钉住，避免有人以为这些开关可以随便翻。"""

    def test_chinese_payload_differs_between_ascii_modes(self):
        payload = {'note': '已退款'}
        self.assertNotEqual(digest(payload), digest(payload, ascii_safe=False))

    def test_order_matters_when_keys_are_not_sorted(self):
        payload = {'b': 1, 'a': 2}
        self.assertNotEqual(digest(payload), digest(payload, sorted_keys=False))

    def test_sort_keys_only_matters_inside_dicts(self):
        # 列表本身的顺序由 payload 决定；只有列表里的多键字典会受 sort_keys 影响。
        single_key = [{'a': 2}]
        self.assertEqual(digest(single_key), digest(single_key, sorted_keys=False))

        two_keys = [{'b': 1, 'a': 2}]
        self.assertNotEqual(digest(two_keys), digest(two_keys, sorted_keys=False))

    def test_nan_is_rejected_in_strict_mode(self):
        payload = {'value': float('nan')}
        with self.assertRaises(ValueError):
            digest(payload, allow_nan=False)
        # 默认模式沿用 json 行为，把 NaN 写成字面量 NaN，历史调用依赖这一点。
        self.assertEqual(digest(payload), hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(',', ':')).encode()
        ).hexdigest())

    def test_canonical_json_is_the_input_of_digest(self):
        payload = {'z': 1, 'a': [2, 3]}
        raw = canonical_json(payload)
        self.assertEqual(raw, '{"a":[2,3],"z":1}')
        self.assertEqual(digest(payload), hashlib.sha256(raw.encode('utf-8')).hexdigest())


class MigratedCallersByteEquivalenceTest(SimpleTestCase):
    """验证已迁移的拆行 json.dumps + sha256/salted_hmac 调用逐字节等价。"""

    def test_reservation_release_and_allocation_match_original_receipts(self):
        from orders.points_funding_evidence import legacy_allocation_digest
        from orders.reservation_cancel_funding import _digest
        from stores.platform_points_funding import allocation_digest
        from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS

        facts = {'order_id': 12, 'allocations': [{'receipt': '凭证', 'amount': 105}]}
        raw = json.dumps([3, 'pilot', facts], sort_keys=True, ensure_ascii=True, separators=(',', ':'))
        self.assertEqual(_digest(3, 'pilot', facts), hashlib.sha256(raw.encode()).hexdigest())
        for unit, suffix in ((LEGACY_COIN_UNITS, []), (COIN_HUNDREDTHS, [COIN_HUNDREDTHS])):
            original = json.dumps(['77', 12, 105, *suffix], separators=(',', ':'))
            expected = hashlib.sha256(original.encode()).hexdigest()
            self.assertEqual(allocation_digest(77, 12, 105, unit), expected)
            if not suffix:
                self.assertEqual(legacy_allocation_digest(SimpleNamespace(claim_id=77), 12, 105), expected)

    def test_site_messages_notices_match_legacy_ascii_digest(self):
        from site_messages.aftersale_closure_notice import _fingerprint as closure_fp
        from site_messages.aftersale_open_notice import _fingerprint as open_fp

        samples = [
            {'status': 'OPEN', 'created_at': '2026-12-01T10:00:00+08:00', 'reason': '超时未接单'},
            {'status': 'RESOLVED', 'resolved_at': '2026-12-01T12:00:00+08:00', 'nested': {'b': 2, 'a': 1}},
        ]
        for entry in samples:
            expected = hashlib.sha256(
                json.dumps(entry, sort_keys=True, ensure_ascii=True, separators=(',', ':')).encode('ascii')
            ).hexdigest()
            with self.subTest(entry=entry):
                self.assertEqual(closure_fp(entry), expected)
                self.assertEqual(open_fp(entry), expected)

    def test_stores_closure_fingerprint_matches_legacy_utf8_digest(self):
        from stores.closure import _fingerprint

        values = {'reason': '合约期满闭店', 'days': 30, 'meta': {'z': 1, 'a': 2}}
        expected = hashlib.sha256(
            json.dumps(
                {'store_id': 7, 'operation': 'NOTICE_PUBLISH', **values},
                sort_keys=True, separators=(',', ':'), ensure_ascii=False,
            ).encode('utf-8')
        ).hexdigest()
        self.assertEqual(_fingerprint(7, 'NOTICE_PUBLISH', **values), expected)

    def test_routing_snapshot_and_domain_index_signatures_match_legacy(self):
        from stores.domain_index import SALT as DOMAIN_SALT, _signature as domain_sig
        from stores.license_snapshot import SALT as LICENSE_SALT, _signature as license_sig
        from stores.routing_snapshot import SALT as ROUTING_SALT, _signature as routing_sig

        payload = {'slug': 'shenglang', 'name': '声浪电竞', 'domains': ['a.example.com', 'b.example.com']}
        secret = 'test-snapshot-secret'
        legacy_strict = json.dumps(
            payload, sort_keys=True, ensure_ascii=True, separators=(',', ':'), allow_nan=False,
        )
        legacy_default = json.dumps(payload, sort_keys=True, ensure_ascii=True, separators=(',', ':'))

        self.assertEqual(
            routing_sig(payload, secret),
            salted_hmac(ROUTING_SALT, legacy_strict, secret=secret, algorithm='sha256').hexdigest(),
        )
        self.assertEqual(
            license_sig(payload, secret),
            salted_hmac(LICENSE_SALT, legacy_strict, secret=secret, algorithm='sha256').hexdigest(),
        )
        self.assertEqual(
            domain_sig(payload, secret),
            salted_hmac(DOMAIN_SALT, legacy_default, secret=secret, algorithm='sha256').hexdigest(),
        )

    def test_order_export_filters_digest_matches_legacy_salted_hmac(self):
        from console.order_export import _FILTER_DIGEST_SALT, filters_digest

        filters = {'status': 'COMPLETED', 'keyword': '声浪陪玩', 'nested': {'b': 2, 'a': 1}}
        legacy = json.dumps(filters, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        expected = salted_hmac(_FILTER_DIGEST_SALT, legacy, algorithm='sha256').hexdigest()
        self.assertEqual(filters_digest(filters), expected)

    def test_remaining_migrated_helpers_match_legacy_bytes(self):
        from common.compliance import rules_sha256, serialize_rules
        from console.middleware import _content_sha256
        from engagement.h5_publishing import snapshot_digest
        from integrations.wechatpay_test_callback import _content_valid
        from orders.direct_payment_inbox import _canonical as payment_canonical
        from orders.direct_refund_inbox import _canonical as refund_canonical
        from orders.grab_receipt_probe import _payload as grab_payload
        from stores.database_identity import identity_fingerprint
        from stores.guarantee import _fingerprint as guarantee_fp
        from stores.h5_contracts import _fingerprint as h5_contract_fp
        from stores.platform_closure_readiness import _digest as platform_closure_digest
        from wallet.closure_returns import _fingerprint as closure_returns_fp
        from wallet.closure_settlement_readiness import _digest as wallet_closure_digest
        from wallet.refund_priority import case_snapshot, episode_snapshot

        payload = {'note': '测试中文', 'items': [{'b': 2, 'a': 1}]}
        utf8_digest = hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
        ).hexdigest()

        self.assertEqual(
            serialize_rules(payload),
            json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':')),
        )
        self.assertEqual(rules_sha256(payload), utf8_digest)
        self.assertEqual(snapshot_digest(payload), utf8_digest)
        self.assertEqual(platform_closure_digest(payload), utf8_digest)
        self.assertEqual(wallet_closure_digest(payload), utf8_digest)
        self.assertEqual(_content_sha256(payload), utf8_digest)
        self.assertEqual(_content_sha256('纯文本内容'), hashlib.sha256('纯文本内容'.encode('utf-8')).hexdigest())
        self.assertTrue(_content_valid(payload, utf8_digest))
        self.assertEqual(
            payment_canonical(payload),
            json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode('utf-8'),
        )
        self.assertEqual(refund_canonical(payload), payment_canonical(payload))
        self.assertEqual(
            grab_payload('SINGLE', {}, 42),
            json.dumps({'kind': 'SINGLE', 'payload': {}}, ensure_ascii=True, sort_keys=True, separators=(',', ':')),
        )
        self.assertEqual(
            identity_fingerprint({'b': 2, 'a': 1}),
            hashlib.sha256(json.dumps({'b': 2, 'a': 1}, ensure_ascii=True, separators=(',', ':')).encode()).hexdigest(),
        )
        self.assertEqual(
            guarantee_fp(3, payload),
            hashlib.sha256(
                json.dumps({'store_id': 3, **payload}, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
            ).hexdigest(),
        )
        self.assertEqual(
            h5_contract_fp('SIGN', payload),
            hashlib.sha256(
                json.dumps(['SIGN', payload], sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()
            ).hexdigest(),
        )
        self.assertEqual(
            closure_returns_fp(5, 9, 'PAY', payload),
            hashlib.sha256(
                json.dumps({'store_id': 5, 'actor_id': '9', 'operation': 'PAY', 'values': payload},
                           sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
            ).hexdigest(),
        )

        now = datetime(2026, 12, 11, 6, 0, tzinfo=dt_timezone.utc)
        entry = {'created_at': now.isoformat(), 'status': 'CLOSED', 'note': '售后复开'}
        case = SimpleNamespace(
            pk=11, status='CLOSED', created_at=now, resolved_at=None,
            operator_id=9, affected_provider_account_ids=[1, 2], history=[entry],
        )
        self.assertEqual(
            case_snapshot(case)['history_sha256'],
            hashlib.sha256(
                json.dumps([entry], ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
            ).hexdigest(),
        )
        self.assertEqual(
            episode_snapshot(case, entry)['entry_sha256'],
            hashlib.sha256(
                json.dumps(entry, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
            ).hexdigest(),
        )


class CanonicalDigestAstGuardTest(SimpleTestCase):
    """确认 scripts/check_canonical_digests.py 的 AST 守卫能拦住拆行绕过且不误报。"""

    @staticmethod
    def _load_guard():
        script = Path(__file__).resolve().parents[3] / 'scripts' / 'check_canonical_digests.py'
        spec = importlib.util.spec_from_file_location('check_canonical_digests', script)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module

    def _analyze_source(self, source: str):
        guard = self._load_guard()
        tree = ast.parse(source)
        return guard._ModuleAnalyzer(tree, source.splitlines(), Path('sample.py')).analyze()

    def test_detects_inline_and_split_line_and_helper_flows(self):
        inline_hits = self._analyze_source(
            "import hashlib, json\n"
            "def f(x):\n"
            "    return hashlib.sha256(json.dumps(x).encode()).hexdigest()\n"
        )
        self.assertEqual(len(inline_hits), 1)

        split_hits = self._analyze_source(
            "import hashlib, json\n"
            "def f(x):\n"
            "    raw = json.dumps(x, sort_keys=True)\n"
            "    encoded = raw.encode('utf-8')\n"
            "    return hashlib.sha256(encoded).hexdigest()\n"
        )
        self.assertEqual(len(split_hits), 1)

        helper_hits = self._analyze_source(
            "import hashlib, json\n"
            "def _canonical(v):\n"
            "    return json.dumps(v, sort_keys=True).encode('utf-8')\n"
            "def _sha(b):\n"
            "    return hashlib.sha256(b).hexdigest()\n"
            "def f(x):\n"
            "    return _sha(_canonical(x))\n"
        )
        self.assertEqual(len(helper_hits), 1)

        hmac_hits = self._analyze_source(
            "import json\n"
            "from django.utils.crypto import salted_hmac\n"
            "def f(x):\n"
            "    raw = json.dumps(x, sort_keys=True)\n"
            "    return salted_hmac('salt', raw, algorithm='sha256').hexdigest()\n"
        )
        self.assertEqual(len(hmac_hits), 1)

    def test_ignores_signing_dumps_and_json_loads_roundtrip(self):
        clean_hits = self._analyze_source(
            "import hashlib, json\n"
            "from django.core import signing\n"
            "def f(x, body):\n"
            "    token = signing.dumps(x)\n"
            "    parsed = json.loads(json.dumps(x))\n"
            "    return hashlib.sha256(token.encode()).hexdigest(), hashlib.sha256(body).hexdigest(), parsed\n"
        )
        self.assertEqual(clean_hits, [])

    def test_repository_guard_passes_with_zero_violations(self):
        guard = self._load_guard()
        self.assertEqual(guard.main(), 0)
