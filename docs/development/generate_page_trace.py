"""Generate page-to-work-package mapping from the PRD's page matrix."""
from pathlib import Path
import re
from generate_trace import DOCS, numbers, package_links

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / 'docs/prd/08-页面接口追踪.md'
OUTPUT = Path(__file__).with_name('15-三端页面开发追踪.md')
MAP = {
 'B': {
  'E01': '1-4,10-12,20-22,33-35',
  'E02': '2,5-9,13,19,24,25,28,30-32',
  'E03': '9,13,15,16,18,23,28,30,32',
  'E04': '4,9-15,17-19,27',
  'E05': '14-16,23,31',
  'E06': '2,5-9,16,24-32',
  'E07': '3,15,20,33-35',
  'E08': '9,15',
  'E09': '14,15',
 },
 'P': {
  'E01': '1,2,11-13,16-20',
  'E02': '2,10,12,13,15',
  'E03': '8,10,15',
  'E04': '2-7,10-14,19,20',
  'E05': '2,3,7-11,14',
  'E06': '10,13-15',
  'E07': '16-18',
  'E09': '3,4,5,7,8,10',
 },
 'A': {
  'E01': '1-3,14,16,18,46-48',
  'E02': '3,15,17,19-29,32-38,44,45,49,50',
  'E03': '6,9-12,15,20-24,28,29,33,44,55',
  'E04': '5-8,16-18,20-22,41-43,45',
  'E05': '6-10,12,13,16,18,19,41',
  'E06': '14,15,20-37,41,49',
  'E07': '4-6,9,11-13,30,31,38-40,45-55',
  'E08': '6,21,22',
  'E09': '6-9,12,16,18,20,48',
 },
}


def main():
    pages = {'B': [], 'P': [], 'A': []}
    for line in SOURCE.read_text(encoding='utf-8').splitlines():
        m = re.match(r'\|\s*([BPA]\d+)\s+([^|]+)\|', line)
        if m:
            ident, route = m.groups()
            pages[ident[0]].append((ident, route.strip()))
    expected = {'B': 35, 'P': 20, 'A': 55}
    sections = {'B': '老板端', 'P': '陪玩端', 'A': '管理后台'}
    output = [
        '# 页面与工作包', '',
        '页面、路由和动作只在 [PRD 08](../prd/08-页面接口追踪.md) 维护。实测查[三端矩阵](../../fronted/verification-matrix.md)。此表由 [generate_page_trace.py](generate_page_trace.py) 生成。', '',
        'A33 的 KOOK 分栏、A45 群派单及企微集成后置。首版仍验站内派单、普通客服名片和站内咨询。', '',
        package_links(), '',
    ]
    for kind in ('B', 'P', 'A'):
        ids = [int(i[1:]) for i, _ in pages[kind]]
        if sorted(ids) != list(range(1, expected[kind] + 1)):
            raise ValueError(f'{kind}: duplicate or missing page IDs: {ids}')
        index = {key: numbers(value) for key, value in MAP[kind].items()}
        for owner, indices in index.items():
            extra = indices - set(ids)
            if extra:
                raise ValueError(f'{kind}/{owner}: unknown IDs {sorted(extra)}')
        output += [f'## {sections[kind]}（{len(ids)} 项）', '', '| 页面 | 工作包 |', '| --- | --- |']
        for ident, _ in pages[kind]:
            owners = [key for key in sorted(index) if int(ident[1:]) in index[key]]
            if not owners or not set(owners) <= DOCS.keys():
                raise ValueError(f'{ident}: invalid engineering owner')
            output.append(f'| {ident} | {"、".join(owners)} |')
        output.append('')
    OUTPUT.write_text('\n'.join(output), encoding='utf-8')
    print('Generated', OUTPUT, '; page entries:', sum(map(len, pages.values())))


if __name__ == '__main__':
    main()
