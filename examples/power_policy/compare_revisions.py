"""Compare two revisions of the same rulebook, article by article.

When two PDFs are revisions of one document they share an article numbering scheme, so
the change list can be computed exactly from the text -- no LLM, no cost, no guessing
which clause replaced which. Run this before any graph ingestion: it tells you what
actually changed, and lets you feed Graphiti only those articles instead of all 800.

    uv run python compare_revisions.py OLD.pdf NEW.pdf
    uv run python compare_revisions.py OLD.pdf NEW.pdf --full --out changes.md

What it cannot do is match a clause that moved to a different chapter and was renumbered:
that shows up here as one deletion plus one addition. Resolving those is what the graph
and the LLM are for.
"""

import argparse
import difflib
import sys
from pathlib import Path

from pdf_loader import (
    ScannedPdfError,
    diff_articles,
    extract_pdf_text,
    find_publication_date,
    parse_articles,
)

# Longer than this and an inline diff is harder to read than the two texts side by side.
INLINE_DIFF_BUDGET = 400


def describe_change(old: str, new: str, budget: int = INLINE_DIFF_BUDGET) -> str:
    """Render an amendment as just its changed fragments."""
    fragments: list[str] = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old, new).get_opcodes():
        if tag == 'delete':
            fragments.append(f'【删除】{old[i1:i2]}')
        elif tag == 'insert':
            fragments.append(f'【新增】{new[j1:j2]}')
        elif tag == 'replace':
            fragments.append(f'【改为】{old[i1:i2]} → {new[j1:j2]}')

    rendered = ' '.join(fragments)
    return rendered if len(rendered) <= budget else rendered[:budget] + ' …'


def render_report(old_pdf: Path, new_pdf: Path, full: bool) -> str:
    old_text, new_text = extract_pdf_text(old_pdf), extract_pdf_text(new_pdf)
    old_articles, new_articles = parse_articles(old_text), parse_articles(new_text)
    changes = diff_articles(old_articles, new_articles)

    lines = [
        '# 政策版本对照',
        '',
        f'- 旧版：`{old_pdf.name}`　发布 {find_publication_date(old_text)}　共 {len(old_articles)} 条',
        f'- 新版：`{new_pdf.name}`　发布 {find_publication_date(new_text)}　共 {len(new_articles)} 条',
        '',
        f'新增 **{len(changes.added)}** 条，删除 **{len(changes.removed)}** 条，'
        f'修改 **{len(changes.amended)}** 条，未变 {len(changes.unchanged)} 条。',
        '',
    ]

    if changes.added:
        lines += ['## 新增条款', '']
        lines += [f'- **第{num}条** {new_articles[num]}' for num in changes.added]
        lines.append('')

    if changes.removed:
        lines += ['## 删除条款', '']
        lines += [f'- **第{num}条** {old_articles[num]}' for num in changes.removed]
        lines += ['', '> 删除的条款可能是被移到了别的章节并重新编号，请与新增条款对照确认。', '']

    if changes.amended:
        lines += ['## 修改条款', '']
        for num in changes.amended:
            lines.append(f'### 第{num}条')
            lines.append('')
            if full:
                lines += [f'- 修改前：{old_articles[num]}', f'- 修改后：{new_articles[num]}', '']
            else:
                lines += [describe_change(old_articles[num], new_articles[num]), '']

    return '\n'.join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('old_pdf', type=Path, help='较早的版本')
    parser.add_argument('new_pdf', type=Path, help='较新的版本')
    parser.add_argument(
        '--full', action='store_true', help='输出修改条款的完整前后文，而非差异片段'
    )
    parser.add_argument('--out', type=Path, help='写入 Markdown 文件，默认打印到终端')
    args = parser.parse_args()

    try:
        report = render_report(args.old_pdf, args.new_pdf, args.full)
    except ScannedPdfError as exc:
        print(f'错误：{exc}', file=sys.stderr)
        return 2

    if args.out:
        args.out.write_text(report, encoding='utf-8')
        print(f'已写入 {args.out}')
    else:
        print(report)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
