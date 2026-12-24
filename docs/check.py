"""从规则、场景和页面原文核对唯一编号及业务归属，不生成索引。"""
from collections import Counter
from pathlib import Path
import re
import urllib.parse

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


def heading_anchor(title):
    return re.sub(r'[^\w -]', '', title).replace(' ', '-').lower()


def check_links():
    repo = ROOT.parent
    excluded = {'.git', '.agents', 'node_modules', '.venv', '__pycache__', 'dist', 'build', '.tower', '.runtime'}
    markdown = [path for path in repo.rglob('*.md')
                if not excluded.intersection(path.relative_to(repo).parts)]
    anchors = {}
    for path in markdown:
        text = path.read_text()
        ids = {value.lower() for value in re.findall(r'<a id="([^"]+)"', text)}
        ids.update(heading_anchor(title) for title in re.findall(r'^#{1,6} (.+?)\s*$', text, re.M))
        anchors[path.resolve()] = ids
    problems = []
    for path in markdown:
        for raw_target in re.findall(r'\[[^\]]*\]\(([^)]+)\)', path.read_text()):
            target = urllib.parse.unquote(raw_target.strip('<>').split(' "')[0])
            if target.startswith(('http://', 'https://', 'mailto:')):
                continue
            if target.startswith('#'):
                if target[1:].lower() not in anchors[path.resolve()]:
                    problems.append(f'{path.relative_to(repo)} -> {target}')
                continue
            target_path, _, fragment = target.partition('#')
            if not target_path:
                continue
            destination = (path.parent / target_path).resolve()
            if not destination.exists():
                problems.append(f'{path.relative_to(repo)} -> {target}')
                continue
            if fragment and destination in anchors and fragment.lower() not in anchors[destination]:
                problems.append(f'{path.relative_to(repo)} -> {target}')
    if problems:
        raise ValueError('本地 Markdown 链接或锚点失效：' + '；'.join(problems))
    license_path = ROOT / 'licenses' / 'shadcn-vue' / 'LICENSE'
    for relative in set(re.findall(r'(?:\.\./)+LICENSE', license_path.read_text())):
        if not (license_path.parent / relative).resolve().exists():
            raise ValueError(f'许可正文相对路径失效：{relative}')


def check():
    prd = ROOT / 'prd'
    dev = ROOT / 'development'
    checklist = (dev / '32-业务开发与验收清单.md').read_text()
    features = (dev / '18-功能状态与验收要求.md').read_text()
    pages = (prd / '页面.md').read_text()
    scenarios = (prd / '验收场景.md').read_text()
    config = (prd / '配置.md').read_text()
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
    # 页面路由集合与三端 fronted App.tsx/navigation.ts 的对照不做静态强制，待生成只读索引后再校验。
    config_gaps = {'F05'}
    expected_config = [ident for ident in [
        *expand('S', '1–11'), *expand('C', '1–19'), *expand('F', '1–12'),
        *expand('V', '1–13'), *expand('P', '1–14'), *expand('W', '1–9'), *expand('I', '1–11'),
    ] if ident not in config_gaps]
    compare('配置编号', re.findall(r'^\| ([SCFVWIP]\d{2}[a-z]?) ', config, re.M), expected_config)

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
    check_links()
    print('业务规则、功能、页面、验收场景、配置编号、本地链接和编号归属一致。')


if __name__ == '__main__':
    check()
