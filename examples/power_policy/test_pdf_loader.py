"""Unit tests for turning a policy PDF into ingestable episodes.

Only the pure text handling is covered here -- reading the PDF itself needs a real file
and is exercised by the loader's own error path.

Run from the repository root with:

    uv run pytest examples/power_policy/test_pdf_loader.py
"""

from datetime import date

import pytest
from pdf_loader import (
    ScannedPdfError,
    diff_articles,
    extract_pdf_text,
    find_publication_date,
    parse_articles,
    split_into_sections,
)


def test_text_without_a_date_yields_nothing_rather_than_a_guess():
    assert find_publication_date('本细则由示例省电力交易中心负责解释。') is None


def test_reads_an_arabic_numeral_date():
    assert find_publication_date('发布日期：2026年3月20日') == date(2026, 3, 20)


def test_reads_the_chinese_numeral_date_used_on_official_letterheads():
    assert find_publication_date('示例省能源局\n二〇二六年三月二十日') == date(2026, 3, 20)


def test_prefers_the_letterhead_date_over_a_date_cited_in_the_body():
    """Circulars routinely cite the document they amend before signing off themselves."""
    text = (
        '根据《示例省电力中长期交易实施细则》（示能源〔2020〕5号，2020年12月1日印发）'
        '的有关要求，制定本细则。\n\n第一条 ...\n\n示例省能源局\n二〇二六年三月二十日\n'
    )

    assert find_publication_date(text) == date(2026, 3, 20)


def test_an_explicit_label_beats_a_later_date_in_the_text():
    text = '发布日期：2026年3月20日\n\n第五条 过渡安排自2027年1月1日起执行。\n'

    assert find_publication_date(text) == date(2026, 3, 20)


def test_reads_chinese_numeral_days_in_the_teens_and_tens():
    assert find_publication_date('二〇二五年十月十五日') == date(2025, 10, 15)
    assert find_publication_date('二〇二五年一月三十一日') == date(2025, 1, 31)
    assert find_publication_date('二〇二五年十二月十日') == date(2025, 12, 10)


def test_month_only_date_falls_back_to_the_first_of_the_month():
    """《山东电力市场规则》 is dated '2026 年3 月' with no day at all."""
    assert find_publication_date('山东电力市场规则（试行）\n（征求意见稿）\n2026 年3 月') == date(
        2026, 3, 1
    )


def test_month_cited_deep_in_the_body_is_not_mistaken_for_the_publication_month():
    """A wrong date corrupts every later comparison, so refuse rather than guess."""
    text = (
        '山东电力市场规则（试行）\n\n'
        + '正文内容。' * 300
        + '\n依据〈电力交易规则〉（2020 年9 月）执行。'
    )

    assert find_publication_date(text) is None


def test_a_full_date_still_wins_over_a_month_only_one():
    text = '2026 年3 月\n\n发布日期：2026年3月20日'

    assert find_publication_date(text) == date(2026, 3, 20)


def test_blank_document_produces_no_sections():
    assert split_into_sections('   \n\n  ') == []


CIRCULAR = """示例省电力中长期交易实施细则
文号：示能源〔2026〕15号

第一章 总则

第一条 为规范示例省电力中长期交易，制定本细则。

第二条 本细则适用于全省市场主体。

第二章 偏差处理

第三条 发电企业免考核偏差带宽按 ±3% 执行。
"""


def test_each_article_becomes_its_own_section():
    sections = split_into_sections(CIRCULAR)

    articles = [s for s in sections if '第一条' in s or '第二条' in s or '第三条' in s]
    assert len(articles) == 3


def test_every_article_carries_the_chapter_it_sits_under():
    sections = split_into_sections(CIRCULAR)

    deviation = next(s for s in sections if '±3%' in s)
    general = next(s for s in sections if '为规范示例省电力中长期交易' in s)

    assert '第二章 偏差处理' in deviation
    assert '第一章 总则' in general


def test_masthead_is_not_dropped():
    """The document number is what every extracted fact is traced back to."""
    sections = split_into_sections(CIRCULAR)

    assert any('示能源〔2026〕15号' in s for s in sections)


def test_no_text_is_lost_when_splitting():
    sections = split_into_sections(CIRCULAR)

    rejoined = ''.join(''.join(s.split()) for s in sections)
    for sentence in [
        '为规范示例省电力中长期交易，制定本细则。',
        '发电企业免考核偏差带宽按±3%执行。',
    ]:
        assert ''.join(sentence.split()) in rejoined


def test_scanned_pdf_fails_loudly_instead_of_yielding_empty_episodes(tmp_path):
    """A scanned circular extracts to nothing; ingesting it would quietly build an empty graph."""
    pypdf = pytest.importorskip('pypdf')
    writer = pypdf.PdfWriter()
    for _ in range(2):
        writer.add_blank_page(width=595, height=842)
    scanned = tmp_path / 'scanned.pdf'
    writer.write(scanned)

    with pytest.raises(ScannedPdfError, match='OCR'):
        extract_pdf_text(scanned)


SHANDONG_STYLE = """第一章 总则
第1.1 条 为规范山东电力市场运营和管理，制定本规则。
第1.2 条 本规则所称电力市场交易类型包括电能量交易、容量交易等。
第二章 市场成员
第2.1 条 经营主体包括发电企业、售电公司和电力用户。
"""


def test_splits_articles_numbered_in_the_chapter_dot_index_style():
    """《山东电力市场规则》 numbers articles 第1.1 条 rather than 第一条."""
    sections = split_into_sections(SHANDONG_STYLE)

    assert len(sections) == 3
    assert '第二章 市场成员' in next(s for s in sections if '第2.1 条' in s)


def test_page_numbers_embedded_mid_sentence_are_removed():
    """pypdf splices the footer into the running text: '...合法权益，\n—2—\n推进...'."""
    text = '第一章 总则\n第1.1 条 为规范山东电力市场，\n—2—\n依法维护合法权益。\n'

    sections = split_into_sections(text)

    assert '—2—' not in '\n'.join(sections)
    assert '依法维护合法权益。' in '\n'.join(sections)


def test_articles_are_keyed_by_their_number_and_span_wrapped_lines():
    articles = parse_articles(SHANDONG_STYLE)

    assert sorted(articles) == ['1.1', '1.2', '2.1']
    assert articles['1.2'].startswith('本规则所称电力市场交易类型')


def test_article_text_ignores_the_line_wrapping_pypdf_introduces():
    """pypdf breaks lines mid-word, so comparison has to be whitespace-insensitive."""
    wrapped = '第1.1 条 为规范山东电力市场运营和管\n理，制定本规则。\n'
    flat = '第1.1 条 为规范山东电力市场运营和管理，制定本规则。\n'

    assert parse_articles(wrapped) == parse_articles(flat)


def test_diff_reports_added_removed_and_amended_articles():
    old = parse_articles('第1.1 条 甲。\n第1.2 条 乙。\n第1.3 条 丙。\n')
    new = parse_articles('第1.1 条 甲。\n第1.2 条 乙改。\n第1.4 条 丁。\n')

    result = diff_articles(old, new)

    assert result.added == ['1.4']
    assert result.removed == ['1.3']
    assert result.amended == ['1.2']
    assert result.unchanged == ['1.1']


def test_an_oversized_article_is_broken_up():
    long_article = '第一条 ' + '规定内容。' * 500

    sections = split_into_sections(long_article, max_chars=200)

    assert len(sections) > 1
    assert all(len(s) <= 200 for s in sections)
