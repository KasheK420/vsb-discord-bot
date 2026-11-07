from pathlib import Path

from bot.utils.kb_markdown import load_directory, or_tsquery, parse_markdown

SAMPLE = """# Studium
url: https://example.org
tags: edison, zápis

Úvod o studiu.

## Zápočet
Zápočet se uděluje za cvičení.

## Prázdná sekce

## Zkouška
Zkoušku skládáš po zápočtu.
"""


def test_sections_become_separate_articles_with_shared_meta():
    docs = parse_markdown(SAMPLE, "studium.md")
    assert [d.title for d in docs] == ["Studium", "Studium - Zápočet", "Studium - Zkouška"]
    assert all(d.url == "https://example.org" for d in docs)
    assert all(d.tags == ["edison", "zápis"] for d in docs)
    assert all(d.source == "file:studium.md" for d in docs)
    assert docs[1].body == "Zápočet se uděluje za cvičení."


def test_missing_title_falls_back_to_file_name():
    docs = parse_markdown("Jen text.", "pravidla.md")
    assert docs[0].title == "pravidla"


def test_repo_kb_directory_parses_and_skips_readme():
    root = Path(__file__).resolve().parents[1] / "kb"
    docs = load_directory(root)
    assert docs, "kb/ should ship at least one article"
    assert not any(d.source == "file:README.md" for d in docs)


def test_or_tsquery_is_safe_for_punctuation_and_stems_words():
    q = or_tsquery("Jak dostanu zápočet z matiky?: !")
    assert "&" not in q and "?" not in q and "!" not in q
    parts = q.split(" | ")
    assert "zápoč:*" in parts  # "zápočet" minus two letters, prefix match
    assert not any(p.startswith("jak") for p in parts)  # stopword dropped


def test_or_tsquery_empty_for_no_words():
    assert or_tsquery("?? !!") == ""
