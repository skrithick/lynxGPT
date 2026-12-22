from __future__ import annotations

from lynxlib.retrieval import TextChunk, chunk_text


def test_chunks_follow_heading_path() -> None:
    md = "# Admissions\nIntro\n## Fees\nPay by Friday\n## Hostel\nRooms\n# Exams\nSchedule"
    got = [(c.headings, c.text) for c in chunk_text(md, max_tokens=4)]  # too small to merge
    assert got == [
        (("Admissions",), "Intro"),
        (("Admissions", "Fees"), "Pay by Friday"),
        (("Admissions", "Hostel"), "Rooms"),
        (("Exams",), "Schedule"),
    ]


def test_small_paragraphs_pack_together_and_tables_stay_whole() -> None:
    table = "| a | b |\n|---|---|\n| 1 | 2 |"
    [only] = chunk_text(f"## Fees\nOne.\n\nTwo.\n\n{table}")
    assert only.text == f"One.\n\nTwo.\n\n{table}"
    assert only.tokens > 0


def test_oversized_text_is_split_under_the_limit() -> None:
    paragraphs = "\n\n".join(f"paragraph {i} " + "word " * 10 for i in range(5))
    giant_line = "word " * 200
    for text in (paragraphs, giant_line):
        pieces = chunk_text(text, max_tokens=20)
        assert len(pieces) > 1
        assert all(len(p.text) <= 20 * 4 for p in pieces)
        assert " ".join(p.text for p in pieces).split() == text.split()  # nothing lost


def test_plain_text_and_empty_input() -> None:
    assert chunk_text("") == []
    assert chunk_text("   \n") == []
    assert chunk_text("just text") == [TextChunk("just text", (), 2)]


def test_small_sibling_sections_merge_under_their_parent() -> None:
    md = (
        "# Departments\nIntro\n## [Civil](https://x/civil)\nBridges\n## Chemistry\nLabs\n# Exams\nS"
    )
    got = [(c.headings, c.text) for c in chunk_text(md)]
    assert got == [
        (("Departments",), "Intro"),
        (("Departments",), "Civil\nBridges\n\nChemistry\nLabs"),  # link URL dropped
        (("Exams",), "S"),
    ]


def test_siblings_that_do_not_fit_stay_apart() -> None:
    md = "## A\n" + "a" * 30 + "\n## B\n" + "b" * 30
    assert [c.headings for c in chunk_text(md, max_tokens=10)] == [("A",), ("B",)]


def test_images_keep_only_alt_text_and_body_links_stay() -> None:
    [only] = chunk_text(
        "![](https://x/a.jpg)\n![ARCH](https://x/b.jpg) See [form](https://x/f.pdf)"
    )
    assert only.text == "ARCH See [form](https://x/f.pdf)"


def test_paragraph_wrapped_in_a_heading_is_kept_as_text() -> None:
    para = "**About** The Department of Electrical Engineering was started in 1964. " * 3
    [only] = chunk_text(f"# EEE\n\n#### {para}")
    assert only.headings == ("EEE",)
    assert "started in 1964" in only.text
