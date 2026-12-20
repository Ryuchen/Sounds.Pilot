"""Generate PRD-to-engineering handoff index; mappings are curated, not test results."""
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[2]
OUT = Path(__file__).with_name('11-需求与验收追踪.md')
CHECKLIST = OUT.with_name('32-业务开发与验收清单.md')
FEATURES = OUT.with_name('18-后端剩余任务盘点.md')
APPROVALS = ROOT / 'docs/prd/39-SaaS缺口整改审批单.md'
SOURCES = {
    'D': ROOT / 'docs/prd/20-产品决策逐项复核.md',
    'G': ROOT / 'docs/prd/07-差距待决与验收.md',
    'T': ROOT / 'docs/prd/07-差距待决与验收.md',
}
DOCS = {
    'E01': '01-架构权限与多租户.md',
    'E02': '06-配置会员活动与运营.md',
    'E03': '03-定价钱包与积分.md',
    'E04': '04-抢单预约与履约.md',
    'E05': '05-售后结算押金与提现.md',
    'E06': '06-配置会员活动与运营.md',
    'E07': '07-薪资客服与通知.md',
    'E08': '08-房间加购与历史切换.md',
    'E09': '10-测试发布与回滚.md#4-逐店上线',
    'E10': '10-测试发布与回滚.md',
}


def numbers(expression):
    result = set()
    for part in expression.split(','):
        part = part.strip()
        if '-' in part:
            first, last = map(int, part.split('-', 1))
            result.update(range(first, last + 1))
        elif part:
            result.add(int(part))
    return result


# Curated primary and cross-domain owners. Each item must have at least one
# owner; coverage is checked below and never equated with implementation.
MAP = {
 'D': {
  'E01': '1-11,35,48,49,52,53,185,186,188-190',
  'E02': '6,7,13,14,19,22,24,30,38,39,62,64-66,81,89,91,104,113,128,129,139,145,146,166-169,202',
  'E03': '12-18,24-28,39,41-43,51-55,60,61,95,96,99-101,105,111-117,119,127,130,132,133,137,143,147,148,155,163-165,171,172,174-180,185-197,200,203-207,209',
  'E04': '10,11,23,36-40,44,45,51,62,64,66,79-82,84-86,89-94,97,98,102-104,110,118,120-125,128,129,137,144,152,156,159-162,170-184,200,201,202,204-206,209',
  'E05': '19-23,40-43,55-57,61,77,78,83,87,88,92,97,98,101,105-112,114,126,132,149-155,163,164,174-181,185-197,200,203-206,208-209',
  'E06': '23-35,61,63,65,70-76,95,99,104,113,115-117,119,124,125,127-129,165-169,198,199,201-203',
  'E07': '14,21,35,46-50,53,54,58-60,67-69,83,95,96,100,121-123,126,133,137,185-190,207-208',
  'E08': '128-148,157,158,202',
  'E09': '92,149-158,160,169,170',
 },
 'G': {
  'E01': '1-3,7,8,13,16-18,20-22,29,32,33,51,54,65',
  'E02': '3-5,10,14,18,23-29,38-40,47,48,55-57,59,62,63,65-71,73,75,84,99-102,107,110-113',
  'E03': '4-6,11,19,23,24,26,30,37,39-42,44,46,49,50,53,54,58,61,69,75,86,87,90,97,99-101,109,110,113,115,118-120',
  'E04': '7-11,15,23,28,36,44,46,47,55,57-59,65,69,71,75,76,78,81,84,85,88,89,96,102-105,107,108,111,115,117,120',
  'E05': '6,10-13,15,21-23,40-45,48,49,52,53,60,64,68,71-74,76,77,81-83,87-94,95,97,98,106,109,116,118-120',
  'E06': '4,5,19,23-26,29,33-35,37,38,47,53,56,58,62-64,66-70,87,99-101,105,107,110,112-114',
  'E07': '12-14,16,21,27,31,32,38,46,50-52,54,60,61,64,77,79,80,82-83,86,104,106',
  'E08': '107-115',
  'E09': '1,8,10,16,18,21-23,28,40,43,45,58,65,81,95,116',
 },
 'T': {
  'E01': '1-4,10,23-25,28,31,32,38,48,56,65,70,77,80,91,98,117,118,128,178-180,184-186,194,210,215,231',
  'E02': '4,6,10,14,21,22,28,31,32,38,39,41-44,55,57,63,65,68,70-72,78,83,84,88,89,91-93,101-104,106,108,110,112,114,119-121,123-126,130-134,140,142,151,152,156,162,163,168,170-172,175,176,187-189,191,193,199,201,203-207,211,212',
  'E03': '5-9,14,16-18,26,29,30,33-40,43,44,55,56,58-62,64,67,69,73-76,80,82,97,104,112,115,123,135,138,139,144-149,153-155,159,166-172,174,176,183,190-193,197,201,203-207,208,213,220-228,233,236-243',
  'E04': '10-13,15,17,18,33,34,44,52,65,70,74,81,83,84,87,88,90,91,104,109,110,112,113,116,119-127,130-134,136,137,140-143,147,150,151,158,161,163-165,173,175,177-182,185-189,194,197,202,210,214,216-219,222-230,232,241,243',
  'E05': '8,13-20,26,28,29,33-37,54,58-60,64-69,71,72,75,78,81,82,85-87,104,107,108,111,114-116,122,127-129,142-145,148,149,152-167,169,174,181,184,190,192,197,202,208,209,211-213,215,220-239,241-243',
  'E06': '5-7,11,15,23,27,30,32,36,38-43,49-51,53,57,61,63,64,69,70,74,76,88-94,101-106,135,144-146,168,170-172,174,176,181-183,187,188,190,191,193,199,201,203-207',
  'E07': '2,3,14,19-23,28,31,32,38,45-48,54,55,64,67,69,72,73,76,77,79,85,86,90,94-100,111,117,118,128,129,139,144,145,178-180,184,185,192,193,195,196,200,213,215,231,242',
  'E08': '190-207,215,235',
  'E09': '10,14,25,28,31-34,52,55-60,63-69,81,83,127,150,161,186,202,208-215,217',
 },
}

# Suffix decisions are independent requirements, not aliases of D30.
SUPPLEMENTAL_D = {
    'D30A': ('E03', 'E05', 'E06'),
    'D30B': ('E03', 'E04', 'E05'),
    'D30C': ('E02', 'E05'),
}


def rows(kind):
    found = []
    for line in SOURCES[kind].read_text(encoding='utf-8').splitlines():
        suffix = r'[A-Z]?' if kind == 'D' else ''
        match = re.match(r'\|\s*(' + kind + r'\d+' + suffix + r')\s*\|\s*([^|]+)', line)
        if not match:
            continue
        ident, title = match.groups()
        title = re.sub(r'\[([^\]]+)\]\([^)]*\)', r'\1', title).strip()
        found.append((ident, title))
    return found


def grouped_items(expression, kind):
    if expression == '—':
        return []
    if kind in ('approval', 'Q'):
        return expression.split('、')

    entries = []
    for token in expression.split('、'):
        if kind == 'D' and re.fullmatch(r'\d+[A-Z]', token):
            entries.append(kind + token)
            continue
        first, *rest = map(int, token.split('–'))
        last = rest[0] if rest else first
        if len(rest) > 1 or first > last:
            raise ValueError(f'{kind}: invalid range {token}')
        entries.extend(f'{kind}{index:02d}' for index in range(first, last + 1))
    return entries


def acceptance_index(expected):
    checklist = CHECKLIST.read_text(encoding='utf-8')
    mapping_text = checklist.split('\n## 原编号归并\n', 1)[1]
    anchors = {re.sub(r'[^\w\s-]', '', title.lower()).replace(' ', '-')
               for title in re.findall(r'^#{1,6} (.+)$', checklist, re.MULTILINE)}
    index = {kind: {} for kind in expected}
    targets = {}
    group_names = set()
    scenario_names = set()
    mapping_rows = re.findall(r'^\| \[([^\]]+)\]\(#([^)]+)\) \| (.+) \|$', mapping_text, re.MULTILINE)
    for name, anchor, cells in mapping_rows:
        fields = cells.split(' | ')
        if len(fields) == 1:
            kinds, names = ('T',), scenario_names
        else:
            kinds, names = ('F', 'D', 'G', 'approval', 'Q'), group_names
        if anchor not in anchors or name in names:
            raise ValueError(f'{name}: missing heading or duplicate group')
        if name.startswith(('业务', '验收')) and not anchor.startswith(name + '-'):
            raise ValueError(f'{name}: link points to a different group')
        names.add(name)
        if targets.setdefault(name, anchor) != anchor:
            raise ValueError(f'{name}: inconsistent acceptance links')
        for kind, expression in zip(kinds, fields, strict=True):
            for ident in grouped_items(expression, kind):
                if ident in index[kind]:
                    raise ValueError(f'{ident}: duplicate primary group')
                index[kind][ident] = name

    for kind, identifiers in expected.items():
        actual = index[kind].keys()
        if actual != set(identifiers):
            raise ValueError(f'{kind}: missing {sorted(set(identifiers) - actual)}, unknown {sorted(actual - set(identifiers))}')
    if {name for name in group_names if name.startswith('业务')} != {f'业务{i:02d}' for i in range(1, 11)}:
        raise ValueError('expected 10 business groups')
    if {name for name in scenario_names if name.startswith('验收')} != {f'验收{i:02d}' for i in range(1, 17)}:
        raise ValueError('expected 16 acceptance journeys')
    return index, targets


def package_links():
    return ' · '.join(f'[{key}]({doc})' for key, doc in DOCS.items())


def main():
    source_rows = {kind: rows(kind) for kind in ('D', 'G', 'T')}
    feature_entries = re.findall(r'^\| (\d\d) \| ([^|]+)', FEATURES.read_text(encoding='utf-8'), re.MULTILINE)
    feature_rows = dict(feature_entries)
    if len(feature_entries) != 55 or set(feature_rows) != {f'{i:02d}' for i in range(1, 56)}:
        raise ValueError('expected feature inventory 01–55 with no duplicates')
    approvals = re.findall(r'^### ((?:SA\d+|PC\d+[a-z]?|C\d+)(?:/PC\d+[a-z]?)?) ',
                           APPROVALS.read_text(encoding='utf-8'), re.MULTILINE)
    pending = re.findall(r'^\| (Q\d+) \|', SOURCES['G'].read_text(encoding='utf-8'), re.MULTILINE)
    primary, targets = acceptance_index({
        **{kind: [ident for ident, _ in entries] for kind, entries in source_rows.items()},
        'F': [f'F{ident}' for ident in feature_rows],
        'approval': [ident for heading in approvals for ident in heading.split('/')],
        'Q': pending,
    })
    parts = [
        '# 需求与验收索引', '',
        '[产品决定 D](../prd/20-产品决策逐项复核.md) · [差距 G、场景 T 与原问题 Q](../prd/07-差距待决与验收.md) · [功能 F](18-后端剩余任务盘点.md) · [审批](../prd/39-SaaS缺口整改审批单.md)', '',
        '按编号查工作包和主验收。验收归属只在[开发 32](32-业务开发与验收清单.md#原编号归并)维护。实现证据查[开发 19](19-产品决策实现状态.md)。由 [generate_trace.py](generate_trace.py) 生成。', '',
        '首版按空库初始化。旧单接管只作历史追溯。KOOK 与企业微信付费集成后置，保留站内、公众号 H5 和短信。', '',
        package_links(), '',
    ]
    expected = {'D': 209, 'G': 120, 'T': 243}
    labels = {'D': '产品决策', 'G': '历史差距', 'T': '验收场景'}
    for kind in ('D', 'G', 'T'):
        entries = source_rows[kind]
        identifiers = [i for i, _ in entries]
        if len(identifiers) != len(set(identifiers)):
            raise ValueError(f'{kind}: duplicate PRD IDs')
        ids = [int(i[1:]) for i in identifiers if i[1:].isdigit()]
        if sorted(ids) != list(range(1, expected[kind] + 1)):
            raise ValueError(f'{kind}: missing, duplicate, or new PRD IDs; update mapping')
        if kind == 'D' and {i for i in identifiers if not i[1:].isdigit()} != set(SUPPLEMENTAL_D):
            raise ValueError('D: missing or unassigned suffix decisions')
        mapped = {key: numbers(expr) for key, expr in MAP[kind].items()}
        for owner, indices in mapped.items():
            unexpected = indices - set(ids)
            if unexpected:
                raise ValueError(f'{kind}/{owner}: unknown PRD IDs {sorted(unexpected)}')
        parts.extend([f'## {labels[kind]}（{len(entries)} 项）', '',
                      '| 主验收 | 工作包 | 编号 |', '| --- | --- | --- |'])
        groups = {}
        for ident, _ in entries:
            owners = SUPPLEMENTAL_D.get(ident)
            if owners is None:
                owners = tuple(key for key in sorted(mapped) if int(ident[1:]) in mapped[key])
            if not owners or not set(owners) <= DOCS.keys():
                raise ValueError(f'{ident}: invalid engineering owner')
            groups.setdefault((primary[kind][ident], owners), []).append(ident)
        for (link, owners), ids in sorted(groups.items()):
            parts.append(f'| [{link}] | {"、".join(owners)} | {"、".join(ids)} |')
        parts.append('')
    parts.extend(['## 功能、审批与原问题', '', '| 主验收 | 编号 |', '| --- | --- |'])
    groups = {}
    for kind in ('F', 'approval', 'Q'):
        for ident, link in primary[kind].items():
            groups.setdefault(link, []).append(ident)
    for link, ids in sorted(groups.items()):
        parts.append(f'| [{link}] | {"、".join(ids)} |')
    parts.append('')
    parts.extend(f'[{name}]: {CHECKLIST.name}#{anchor}' for name, anchor in sorted(targets.items()))
    parts.append('')
    OUT.write_text('\n'.join(parts), encoding='utf-8')
    print('Generated:', OUT)
    print('Mapped numeric ID coverage:', ', '.join(f'{kind}={expected[kind]}' for kind in expected),
          f'; D suffix={len(SUPPLEMENTAL_D)}')
    print('Primary groups:', ', '.join(f'{kind}={len(items)}' for kind, items in primary.items()))


if __name__ == '__main__':
    main()
