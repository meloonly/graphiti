"""Turn the Shandong market-rules PDF into Graphiti episodes, one per group of articles.

Articles are numbered 第<chapter>.<section>.<n> 条, so the article number alone locates a
clause in the chapter/section hierarchy. Chapter and section titles are recovered from
heading lines in the body and attached to each episode as context, because an article read
in isolation often omits the subject the heading supplies.
"""

import re
from dataclasses import dataclass

import pypdf

CN_NUM = '零一二三四五六七八九十'

# Most articles are 第<chapter>.<section>.<n> 条, but later chapters (e.g. 第二十章) drop the
# section level and use 第<chapter>.<n> 条. Matching only the three-level form silently
# swallows every later chapter into the final article.
ARTICLE_RE = re.compile(r'第\s*(\d+)\.(\d+)(?:\.(\d+))?\s*条')
CHAPTER_RE = re.compile(r'^第([一二三四五六七八九十]+)章\s*(\S.*)$', re.MULTILINE)
SECTION_RE = re.compile(r'^第([一二三四五六七八九十]+)节\s*(\S.*)$', re.MULTILINE)
PAGE_FURNITURE_RE = re.compile(r'^\s*—\s*\d+\s*—\s*$', re.MULTILINE)


def cn_to_int(text: str) -> int:
    if text == '十':
        return 10
    if text.startswith('十'):
        return 10 + CN_NUM.index(text[1])
    if '十' in text:
        head, _, tail = text.partition('十')
        return CN_NUM.index(head) * 10 + (CN_NUM.index(tail) if tail else 0)
    return CN_NUM.index(text)


@dataclass
class Article:
    number: str
    chapter: int
    section: int
    body: str


@dataclass
class Episode:
    name: str
    body: str
    articles: list[str]


def read_pdf(path: str) -> str:
    reader = pypdf.PdfReader(path)
    raw = '\n'.join(page.extract_text() or '' for page in reader.pages)
    # Strip the "—123—" page markers that otherwise land mid-sentence.
    return PAGE_FURNITURE_RE.sub('', raw)


def build_heading_titles(text: str) -> tuple[dict[int, str], dict[tuple[int, int], str]]:
    """Map chapter/section numbers to their titles.

    The table of contents repeats every heading with trailing dot leaders and a page
    number; those lines are rejected so body headings win.
    """
    chapters: dict[int, str] = {}
    sections: dict[tuple[int, int], str] = {}
    current_chapter = 0

    for line in text.splitlines():
        line = line.strip()
        if '...' in line or line.endswith(tuple('0123456789')) and '.' in line:
            continue  # table-of-contents entry
        chapter_match = CHAPTER_RE.match(line)
        if chapter_match:
            current_chapter = cn_to_int(chapter_match.group(1))
            chapters.setdefault(current_chapter, chapter_match.group(2).strip())
            continue
        section_match = SECTION_RE.match(line)
        if section_match and current_chapter:
            key = (current_chapter, cn_to_int(section_match.group(1)))
            sections.setdefault(key, section_match.group(2).strip())

    return chapters, sections


def split_long_body(body: str, max_chars: int) -> list[str]:
    """Break an over-long article on line boundaries.

    A handful of articles embed long enumerations or parameter tables. Sending one as a
    single episode buries the extractable relations in noise and risks the output token
    ceiling, so split them while keeping whole lines intact.
    """
    if len(body) <= max_chars:
        return [body]

    parts: list[str] = []
    current: list[str] = []
    size = 0
    for line in body.splitlines():
        if current and size + len(line) > max_chars:
            parts.append('\n'.join(current))
            current, size = [], 0
        current.append(line)
        size += len(line) + 1
    if current:
        parts.append('\n'.join(current))
    return parts


def split_articles(text: str, max_article_chars: int = 3000) -> list[Article]:
    hits = list(ARTICLE_RE.finditer(text))
    articles: list[Article] = []
    for i, hit in enumerate(hits):
        end = hits[i + 1].start() if i + 1 < len(hits) else len(text)
        body = re.sub(r'\n{2,}', '\n', text[hit.start() : end]).strip()
        number = hit.group(0).replace(' ', '')
        chapter = int(hit.group(1))
        # Two-level numbering (第20.1条) has no section component.
        section = int(hit.group(3) and hit.group(2) or 0)
        for part_index, part in enumerate(split_long_body(body, max_article_chars)):
            articles.append(
                Article(
                    number=number if part_index == 0 else f'{number}({part_index + 1})',
                    chapter=chapter,
                    section=section,
                    body=part,
                )
            )
    return articles


def pack_episodes(path: str, target_chars: int = 2000) -> list[Episode]:
    text = read_pdf(path)
    chapters, sections = build_heading_titles(text)
    articles = split_articles(text)

    episodes: list[Episode] = []
    bucket: list[Article] = []

    def flush() -> None:
        if not bucket:
            return
        head = bucket[0]
        chapter_title = chapters.get(head.chapter, '')
        section_title = sections.get((head.chapter, head.section), '')
        heading = f'《山东电力市场规则（试行）》 第{head.chapter}章 {chapter_title}'
        if section_title:
            heading += f' 第{head.section}节 {section_title}'
        span = bucket[0].number if len(bucket) == 1 else f'{bucket[0].number}–{bucket[-1].number}'
        episodes.append(
            Episode(
                name=f'{span}',
                body=heading + '\n\n' + '\n'.join(a.body for a in bucket),
                articles=[a.number for a in bucket],
            )
        )
        bucket.clear()

    for article in articles:
        same_group = bucket and (bucket[0].chapter, bucket[0].section) == (
            article.chapter,
            article.section,
        )
        projected = sum(len(a.body) for a in bucket) + len(article.body)
        if bucket and (not same_group or projected > target_chars):
            flush()
        bucket.append(article)
    flush()

    return episodes


if __name__ == '__main__':
    import sys

    eps = pack_episodes(sys.argv[1] if len(sys.argv) > 1 else 'rule.pdf')
    lengths = sorted(len(e.body) for e in eps)
    print(f'episodes : {len(eps)}')
    print(f'长度分布 : min={lengths[0]} p50={lengths[len(lengths) // 2]} max={lengths[-1]}')
    print(f'总字符   : {sum(lengths):,}')
    print('\n--- 前 2 个 episode ---')
    for ep in eps[:2]:
        print(f'\n### {ep.name}  ({len(ep.body)} 字, {len(ep.articles)} 条)')
        print(ep.body[:500])
    print('\n--- 最长的 episode ---')
    longest = max(eps, key=lambda e: len(e.body))
    print(f'### {longest.name}  ({len(longest.body)} 字)')
    print(longest.body[:300])
