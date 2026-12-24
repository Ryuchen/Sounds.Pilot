"""Validate the hand-maintained decision ledger without writing to it."""
from collections import Counter
from pathlib import Path
import re

from generate_trace import rows


OUT = Path(__file__).with_name('19-产品决策实现状态.md')


def main():
    expected = [ident for ident, _ in rows('D')]
    if len(set(expected)) != len(expected) or not expected:
        raise ValueError('missing or duplicate decision IDs in PRD 20')
    entries = {}
    for line in OUT.read_text(encoding='utf-8').splitlines():
        if not re.match(r'^\|\s*D', line):
            continue
        ident, status, note = (value.strip() for value in line.strip('|').split('|', 2))
        if ident in entries or not status or not note:
            raise ValueError(f'{ident}: duplicate decision or empty record')
        if note == '—' and status != '待核验':
            raise ValueError(f'{ident}: missing evidence or reason')
        entries[ident] = status
    if entries.keys() != set(expected):
        raise ValueError(f'missing {sorted(set(expected) - entries.keys())}, '
                         f'unknown {sorted(entries.keys() - set(expected))}')
    print(f'{OUT}: {dict(Counter(entries.values()))}')


if __name__ == '__main__':
    main()
