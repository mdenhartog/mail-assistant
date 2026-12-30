"""The exact limits, lines and export form of the YAML category file (INT-008, C-7, C-8, ADR-0058 decision 1)."""

import pytest

from category_policy import MAX_CATEGORIES, Kind, SenderEntry
from category_policy.yaml_file import (
    FileCategory,
    FileProblem,
    FileProblems,
    ParsedList,
    dump_category_file,
    parse_category_file,
)

ONE_CATEGORY = b"schema: 1\ncategories:\n  - name: Huis\n    description: A\n"


def problems_of(data: bytes | str) -> list[FileProblem]:
    result = parse_category_file(data if isinstance(data, bytes) else data.encode())
    assert isinstance(result, FileProblems), result
    return list(result.problems)


def rules(data: bytes | str) -> list[str]:
    return [problem.rule for problem in problems_of(data)]


def nested(levels: int) -> str:
    """A file whose collections are ``levels`` deep: the root mapping and nested lists."""
    return "schema: 1\ncategories: " + "[" * (levels - 1) + "x" + "]" * (levels - 1) + "\n"


# The size limit is 256 KiB, to the byte.
def test_given_a_file_of_262144_bytes_when_parsed_then_it_is_accepted_and_one_byte_more_is_refused():
    largest = ONE_CATEGORY + b"#" * (262_144 - len(ONE_CATEGORY))

    assert isinstance(parse_category_file(largest), ParsedList)
    assert problems_of(largest + b"#") == [FileProblem("file_too_large", 1, "file")]


# The nesting limit is 8 collections.
def test_given_nesting_8_deep_when_parsed_then_the_depth_is_accepted():
    assert problems_of(nested(8)) == [FileProblem("not_map", 2, "categories[0]")]


def test_given_nesting_9_deep_when_parsed_then_only_the_depth_is_reported_with_its_place():
    assert problems_of(nested(9)) == [FileProblem("too_deep", 2, "categories[0][0][0][0][0][0][0]")]


# The limit on values is 50 000 parser events: 11 for the frame of this file and one per list item.
def test_given_exactly_the_maximum_of_values_when_parsed_then_the_count_is_accepted_and_one_more_is_refused():
    def listing(items: int) -> str:
        return "schema: 1\ncategories: [" + ",".join(["a"] * items) + "]\n"

    assert "too_many_nodes" not in rules(listing(50_000 - 11))
    assert problems_of(listing(50_000 - 10)) == [FileProblem("too_many_nodes", 3, "file")]


# At most 100 problems are listed, then one line says that more follow.
def test_given_exactly_100_problems_when_parsed_then_all_are_listed_without_a_marker():
    assert rules("schema: 1\ncategories:\n" + "  - &a x\n" * 100) == ["anchor"] * 100


def test_given_101_problems_when_parsed_then_the_marker_follows_on_the_line_of_the_last_listed_problem():
    found = problems_of("schema: 1\ncategories:\n" + "  - &a x\n" * 101)

    assert [p.rule for p in found] == ["anchor"] * 100 + ["too_many_problems"]
    assert found[-1] == FileProblem("too_many_problems", 102, "file")


# Every refusal of the whole file names the right line.
@pytest.mark.parametrize(
    ("data", "problem"),
    [
        (b"schema: 1\n\xff\n", FileProblem("not_utf8", 1, "file")),
        (b"# only a comment\n", FileProblem("empty_file", 1, "file")),
        (b"schema: 1\ncategories: []\n# a\na\x07b: 1\n", FileProblem("syntax", 4, "file")),
        (b"schema: 1\ncategories: []\n# a\n# b\n]\n", FileProblem("syntax", 5, "file")),
    ],
)
def test_given_a_file_that_cannot_be_read_when_parsed_then_the_problem_names_the_line(
    data: bytes, problem: FileProblem
):
    assert problems_of(data) == [problem]


def test_given_three_documents_when_parsed_then_reading_stops_at_the_second():
    assert problems_of("schema: 1\n---\na: 1\n---\nb: 1\n") == [FileProblem("multiple_documents", 2, "file")]


def test_given_a_category_that_is_not_a_mapping_when_parsed_then_only_that_is_reported():
    assert problems_of("schema: 1\ncategories:\n  - text\n") == [FileProblem("not_map", 3, "categories[0]")]


def test_given_a_key_that_sorts_before_the_merge_key_when_parsed_then_it_is_only_an_unknown_field():
    assert problems_of("schema: 1\n1: a\ncategories: []\n") == [FileProblem("unknown_field", 2, "root")]


def test_given_a_lower_schema_when_parsed_then_it_is_refused():
    assert problems_of("schema: 0\ncategories: []\n") == [FileProblem("schema_unsupported", 1, "schema")]


def test_given_too_many_categories_and_a_bad_name_when_parsed_then_both_are_reported():
    names = [f"C{i}" for i in range(MAX_CATEGORIES)] + ["Other"]
    text = "schema: 1\ncategories:\n" + "".join(f"  - name: {name}\n    description: A\n" for name in names)

    assert set(rules(text)) == {"list_too_many", "name_reserved"}


# The export is a file a person can edit: the fields in the documented order, block style, letters as they are.
def test_given_a_list_when_exported_then_the_file_reads_in_the_documented_order_and_style():
    exported = dump_category_file(
        ParsedList(
            general_instructions="Kijk naar één ding.",
            archive_label="Archive",
            categories=(
                FileCategory(
                    "Café", "Eten", Kind.EXTRA, (SenderEntry("example.com"), SenderEntry("example.org", True))
                ),
            ),
        )
    )

    assert exported.decode("utf-8").splitlines()[1:] == [
        "schema: 1",
        "generalInstructions: Kijk naar één ding.",
        "archiveLabel: Archive",
        "categories:",
        "- name: Café",
        "  kind: extra",
        "  description: Eten",
        "  senders:",
        "  - example.com",
        "  - entry: example.org",
        "    subdomains: true",
        "  notify: false",
    ]
