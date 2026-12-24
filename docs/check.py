"""从规则、场景和页面原文核对唯一编号及业务归属，不生成索引。"""
from collections import Counter
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parent


def expand(prefix, expression):
    for part in expression.split('、'):
        if part == '—':
            continue
        if not prefix or part[-1].isalpha():
            yield prefix + part
            continue
        start, _, end = part.partition('–')
        if end and int(end) < int(start):
            raise ValueError(f'倒置区间 {part}')
        for number in range(int(start), int(end or start) + 1):
            yield f'{prefix}{number:02}'


def compare(label, items, expected):
    expected = set(expected)
    actual = Counter(items)
    missing = sorted(expected - actual.keys())
    extra = sorted(actual.keys() - expected)
    duplicates = sorted(key for key, count in actual.items() if count > 1)
    if missing or extra or duplicates:
        raise ValueError(f'{label} 缺少 {missing}，多出 {extra}，重复 {duplicates}')


def check():
    prd = ROOT / 'prd'
    dev = ROOT / 'development'
    checklist = (dev / '32-业务开发与验收清单.md').read_text()
    features = (dev / '18-后端剩余任务盘点.md').read_text()
    pages = (prd / '页面.md').read_text()
    scenarios = (prd / '验收场景.md').read_text()
    rules = [ident for path in prd.glob('*.md') if path.name != '验收场景.md'
             for ids in re.findall(r'^- \*\*([A-Za-z0-9、]+)\*\* +\S', path.read_text(), re.M)
             for ident in ids.split('、')]
    decisions = [*expand('D', '1–22、24–120、124–148、159、161–165、167–168、171–209'),
                 'D30A', 'D30B', 'D30C']
    approvals = [*expand('SA', '1–14'), *expand('PC', '1–9'), 'PC02a', 'C1']
    compare('规则', rules, decisions + approvals)
    features = re.findall(r'^\| (\d+) \| \S', features, re.M)
    compare('功能', ['F' + number for number in features], expand('F', '1–55'))
    compare('页面', re.findall(r'^\| ([BPA]\d+)\b', pages, re.M),
            [*expand('B', '1–35'), *expand('P', '1–20'), *expand('A', '1–55')])

    groups = list(expand('业务', '1–10'))
    flows = list(expand('验收', '1–16'))
    compare('业务及验收', re.findall(r'^#{3,4} ((?:业务|验收)\d+) ', checklist, re.M), groups + flows)
    links = re.findall(r'^#### (验收\d+) [^\n]+\n\n[^\n]*验收场景\.md#(验收\d+)', checklist, re.M)
    compare('验收链接', [name for name, target in links if name == target], flows)
    compare('验收分组', re.findall(r'^## (验收\d+)$', scenarios, re.M), flows)
    compare('场景', re.findall(r'^- \*\*(T\d+)\*\* .+ → \S', scenarios, re.M),
            expand('T', '1–32、35–57、59–177、181–184、186–207、216、218–243'))
    pending = re.findall(r'^- \*\*(Q\d+)\*\* .+ → \S', scenarios, re.M)
    compare('待核对', pending, ['Q02', 'Q03', 'Q06', 'Q08', 'Q26'])

    anchors = {re.sub(r'[^\w -]', '', title).replace(' ', '-')
               for title in re.findall(r'^#{2,3} (.+)$', checklist, re.M)}
    owners, assigned = [], []
    for name, anchor, cells in re.findall(r'^\| \[(.+?)\]\(#(.+?)\) \| (.+) \|$', checklist, re.M):
        if anchor not in anchors or (name.startswith('业务') and not anchor.startswith(name + '-')):
            raise ValueError(f'{name} 错指 {anchor}')
        owners.append(name)
        feature, decision, approval, question = cells.split(' | ')
        assigned.extend(expand('F', feature))
        assigned.extend(expand('D', decision))
        assigned.extend(expand('', approval))
        assigned.extend(expand('', question))
    compare('归属行', owners, groups + ['交付门禁', '范围外'])
    compare('编号归属', assigned, [*expand('F', '1–55'), *rules, *pending])
    print('业务规则、功能、页面、验收场景和编号归属一致。')


if __name__ == '__main__':
    check()
