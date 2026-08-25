"""Turn a policy PDF into something Graphiti can ingest, and compare two revisions.

A circular is usually far too long to hand to the extractor in one call, and its
publication date -- the value the whole temporal axis hangs on -- is buried in the body
rather than in the file metadata. This module handles both, and adds one shortcut worth
taking: when two PDFs are revisions of the *same* rulebook they share an article
numbering scheme, so `parse_articles` + `diff_articles` finds what changed exactly and
for free, with no LLM guessing which clause replaced which.

Nothing here talks to an LLM or to the graph.
"""

import re
from datetime import date
from pathlib import Path
from typing import NamedTuple

# --------------------------------------------------------------------------------------
# Shared patterns
# --------------------------------------------------------------------------------------

_CN_DIGITS = {
    '〇': 0,
    '零': 0,
    '一': 1,
    '二': 2,
    '三': 3,
    '四': 4,
    '五': 5,
    '六': 6,
    '七': 7,
    '八': 8,
    '九': 9,
}
_CN_NUM = ''.join(_CN_DIGITS) + '十'
_CN_ORDINAL = '一二三四五六七八九十百零两'

_CHAPTER_LINE = re.compile(rf'^\s*第[{_CN_ORDINAL}]+[章编节]')
# Circulars number articles either 第三条 or, like the Shandong market rules, 第3.1 条.
_ARTICLE_LINE = re.compile(rf'^\s*第\s*(?:[{_CN_ORDINAL}]+|[\d.]+)\s*条')
_ARTICLE_HEAD = re.compile(rf'^\s*第\s*(?P<num>[{_CN_ORDINAL}]+|[\d.]+?)\s*条\s*(?P<body>.*)$')

# Footers land on their own line mid-paragraph, as —2—, - 2 -, 第 2 页 or a bare number.
_PAGE_NUMBER_LINE = re.compile(
    r'^\s*(?:[—–\-‐]\s*\d{1,4}\s*[—–\-‐]|第\s*\d{1,4}\s*页(?:\s*/?\s*共\s*\d{1,4}\s*页)?|\d{1,4})\s*$'
)


# --------------------------------------------------------------------------------------
# Reading the PDF
# --------------------------------------------------------------------------------------


class ScannedPdfError(RuntimeError):
    """Raised when a PDF holds page images rather than extractable text."""


# Below this, a "text" PDF is really a scan with a stray watermark or page number.
MIN_CHARS_PER_PAGE = 40


def extract_pdf_text(path: Path | str) -> str:
    """Read a PDF into plain text, refusing scans that would ingest as empty episodes."""
    try:
        from pypdf import PdfReader
    except ImportError as exc:  # pragma: no cover - depends on the environment
        raise RuntimeError(
            '需要 pypdf 才能读取 PDF：uv pip install -r examples/power_policy/requirements.txt'
        ) from exc

    reader = PdfReader(str(path))
    pages = [(page.extract_text() or '').strip() for page in reader.pages]
    text = '\n'.join(pages).strip()

    if len(text) < MIN_CHARS_PER_PAGE * max(len(pages), 1):
        raise ScannedPdfError(
            f'{path} 提取到的文字过少（{len(text)} 字符 / {len(pages)} 页），'
            '多半是扫描件。请先做 OCR 转成文字版 PDF，或直接提供文本/Word 版本。'
        )

    return text


def _strip_page_numbers(text: str) -> str:
    """Drop footer lines that pypdf splices into the running text."""
    return '\n'.join(line for line in text.splitlines() if not _PAGE_NUMBER_LINE.match(line))


def _collapse(text: str) -> str:
    """Strip all whitespace so line-wrap differences do not read as content changes."""
    return ''.join(text.split())


# --------------------------------------------------------------------------------------
# Publication date
# --------------------------------------------------------------------------------------

_ARABIC_DATE = re.compile(r'(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日')
_CHINESE_DATE = re.compile(
    rf'([{_CN_NUM}]{{4}})\s*年\s*([{_CN_NUM}]{{1,3}})\s*月\s*([{_CN_NUM}]{{1,3}})\s*日'
)
_ARABIC_MONTH = re.compile(r'(\d{4})\s*年\s*(\d{1,2})\s*月')
_CHINESE_MONTH = re.compile(rf'([{_CN_NUM}]{{4}})\s*年\s*([{_CN_NUM}]{{1,3}})\s*月')

_PUBLICATION_LABELS = ('发布日期', '印发日期', '成文日期', '发布时间', '印发时间')
_LABEL_WINDOW = 12

# Roughly the cover page: title, sub-title and the issue month sit within this much text.
COVER_CHARS = 200


def find_publication_date(text: str) -> date | None:
    """Read the issue date out of a circular's body text.

    Handles "2026年3月20日", the "二〇二六年三月二十日" form used on official letterheads,
    and the month-only "2026 年3 月" that rule compilations print on their cover.

    Returns ``None`` rather than a guess when nothing trustworthy is present: a wrong date
    silently corrupts every downstream comparison, so it is better to make the caller
    supply one.
    """
    dates = _all_dates(text)
    if dates:
        labelled = [(offset, value) for offset, value in dates if _is_labelled(text, offset)]
        if labelled:
            return labelled[0][1]

        # The signature block sits at the end, while any date earlier in the body is
        # almost always a citation of the document being amended.
        return dates[-1][1]

    # Anchoring a month-only date to the 1st keeps the version ordering right, which is
    # all the diff needs. Only the cover is trusted: a month further in is a citation of
    # some other document, and dating a revision from that would corrupt every later
    # comparison. Callers who know the exact day should pass it in explicitly.
    months = [(offset, value) for offset, value in _all_months(text) if offset < COVER_CHARS]
    return months[0][1] if months else None


def _all_dates(text: str) -> list[tuple[int, date]]:
    """Every full date in the text, as (character offset, date), ordered by position."""
    found: list[tuple[int, date]] = []

    for match in _ARABIC_DATE.finditer(text):
        parsed = _safe_date(*(int(part) for part in match.groups()))
        if parsed is not None:
            found.append((match.start(), parsed))

    for match in _CHINESE_DATE.finditer(text):
        parsed = _safe_date(*(_chinese_to_int(part) for part in match.groups()))
        if parsed is not None:
            found.append((match.start(), parsed))

    return sorted(found)


def _all_months(text: str) -> list[tuple[int, date]]:
    """Every year-month without a day, as (character offset, first of that month)."""
    found: list[tuple[int, date]] = []

    for match in _ARABIC_MONTH.finditer(text):
        parsed = _safe_date(int(match.group(1)), int(match.group(2)), 1)
        if parsed is not None:
            found.append((match.start(), parsed))

    for match in _CHINESE_MONTH.finditer(text):
        parsed = _safe_date(_chinese_to_int(match.group(1)), _chinese_to_int(match.group(2)), 1)
        if parsed is not None:
            found.append((match.start(), parsed))

    return sorted(found)


def _is_labelled(text: str, offset: int) -> bool:
    """Whether the date at ``offset`` directly follows a publication-date label."""
    preceding = text[max(0, offset - _LABEL_WINDOW) : offset]
    return any(label in preceding for label in _PUBLICATION_LABELS)


def _safe_date(year: int, month: int, day: int) -> date | None:
    """Guard against OCR noise producing impossible dates like 2026年13月40日."""
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _chinese_to_int(value: str) -> int:
    """Convert a Chinese numeral to an int.

    Years are written digit by digit ("二〇二六"), while months and days use the
    positional "十" form ("三十一", "十五", "十"), so the two need different handling.
    """
    if '十' not in value:
        return int(''.join(str(_CN_DIGITS[char]) for char in value))

    tens, _, units = value.partition('十')
    return (_CN_DIGITS[tens] if tens else 1) * 10 + (_CN_DIGITS[units] if units else 0)


# --------------------------------------------------------------------------------------
# Comparing two revisions of the same rulebook
# --------------------------------------------------------------------------------------


def parse_articles(text: str) -> dict[str, str]:
    """Index a circular by article number, e.g. ``{'1.1': '为规范山东电力市场…'}``.

    Whitespace is collapsed because pypdf wraps lines mid-word and the wrap positions
    shift between revisions even where the wording is byte-identical.
    """
    articles: dict[str, str] = {}
    number: str | None = None
    buffer: list[str] = []

    def flush() -> None:
        if number is not None:
            articles[number] = _collapse(' '.join(buffer))
        buffer.clear()

    for line in _strip_page_numbers(text).splitlines():
        head = _ARTICLE_HEAD.match(line)
        if head:
            flush()
            number = head.group('num').strip('.')
            buffer.append(head.group('body'))
        elif _CHAPTER_LINE.match(line):
            flush()
            number = None
        elif number is not None:
            buffer.append(line)

    flush()
    return articles


class ArticleDiff(NamedTuple):
    added: list[str]
    removed: list[str]
    amended: list[str]
    unchanged: list[str]


def diff_articles(old: dict[str, str], new: dict[str, str]) -> ArticleDiff:
    """Compare two revisions of the same rulebook article by article."""
    shared = old.keys() & new.keys()
    return ArticleDiff(
        added=sorted(new.keys() - old.keys(), key=_article_sort_key),
        removed=sorted(old.keys() - new.keys(), key=_article_sort_key),
        amended=sorted((k for k in shared if old[k] != new[k]), key=_article_sort_key),
        unchanged=sorted((k for k in shared if old[k] == new[k]), key=_article_sort_key),
    )


def _article_sort_key(number: str) -> tuple:
    """Order 1.2 before 1.10, and keep non-numeric numbering from blowing up."""
    try:
        return (0, tuple(int(part) for part in number.split('.')))
    except ValueError:
        return (1, number)


# --------------------------------------------------------------------------------------
# Splitting into ingestable episodes
# --------------------------------------------------------------------------------------

DEFAULT_SECTION_CHARS = 2000


def split_into_sections(text: str, max_chars: int = DEFAULT_SECTION_CHARS) -> list[str]:
    """Split a circular into pieces small enough to extract from, along article boundaries.

    Graphiti only auto-chunks entity-dense content and prose circulars fall below that
    threshold, so a long document would otherwise reach the extractor whole. Each article
    is prefixed with the chapter it sits under, because "第6.2 条 免考核带宽按 ±5% 执行"
    means something different under 偏差处理 than under 过渡安排.
    """
    if not text.strip():
        return []

    sections: list[str] = []
    preamble: list[str] = []
    buffer: list[str] = []
    chapter = ''
    in_body = False

    def flush() -> None:
        body = '\n'.join(buffer).strip()
        buffer.clear()
        if not body:
            return
        piece = f'{chapter}\n\n{body}' if chapter else body
        sections.extend(_hard_split(piece, max_chars))

    for line in _strip_page_numbers(text).splitlines():
        if _CHAPTER_LINE.match(line):
            flush()
            chapter = line.strip()
            in_body = True
        elif _ARTICLE_LINE.match(line):
            flush()
            in_body = True
            buffer.append(line)
        elif in_body:
            buffer.append(line)
        else:
            preamble.append(line)

    flush()

    # The masthead carries the document number and issuing body, which the extractor
    # needs to attribute every downstream fact.
    head = '\n'.join(preamble).strip()
    if head:
        sections[:0] = _hard_split(head, max_chars)

    return sections


def _hard_split(piece: str, max_chars: int) -> list[str]:
    """Break an oversized section at line boundaries, falling back to a blunt cut."""
    if len(piece) <= max_chars:
        return [piece]

    chunks: list[str] = []
    current: list[str] = []
    length = 0
    for line in piece.splitlines():
        if length + len(line) + 1 > max_chars and current:
            chunks.append('\n'.join(current).strip())
            current, length = [], 0
        while len(line) > max_chars:
            chunks.append(line[:max_chars])
            line = line[max_chars:]
        current.append(line)
        length += len(line) + 1

    tail = '\n'.join(current).strip()
    if tail:
        chunks.append(tail)

    return [chunk for chunk in chunks if chunk]
