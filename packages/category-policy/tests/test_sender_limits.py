"""The exact limits of sender entries and the ``From`` header, and the value objects (INT-008, C-4, ADR-0054)."""

from dataclasses import FrozenInstanceError

import pytest

from category_policy import Kind, SenderCategory, SenderEntry, build_matcher, parse_entry, validate_entries
from category_policy.yaml_file import FileCategory, FileProblem, FileProblems, ParsedList


def topic_of(entries: tuple[SenderEntry, ...], sender: str) -> str | None:
    found = build_matcher([SenderCategory("Energy", Kind.TOPIC, entries)])(sender)
    return found.topic.entry if found and found.topic else None


def domain_of_length(length: int) -> str:
    """Three labels of 63 characters and one that fills up to ``length``."""
    head = ".".join(["a" * 63] * 3) + "."
    return head + "b" * (length - len(head))


def test_given_a_domain_of_253_characters_when_parsed_then_it_is_accepted_and_254_is_refused():
    assert parse_entry(domain_of_length(253), subdomains=False) is not None
    assert parse_entry(domain_of_length(254), subdomains=False) is None


def test_given_a_local_part_of_64_characters_when_parsed_then_it_is_accepted_and_65_is_refused():
    assert parse_entry("a" * 64 + "@example.nl", subdomains=False) is not None
    assert parse_entry("a" * 65 + "@example.nl", subdomains=False) is None


def test_given_a_from_header_of_998_characters_when_matched_then_it_is_read_and_999_is_ignored():
    address = " <info@example.nl>"
    entries = (SenderEntry("example.nl"),)

    assert topic_of(entries, "x" * (998 - len(address)) + address) == "example.nl"
    assert topic_of(entries, "x" * (999 - len(address)) + address) is None


def test_given_an_invalid_entry_before_a_valid_one_when_matched_then_the_valid_one_still_counts():
    assert topic_of((SenderEntry("not a domain"), SenderEntry("example.nl")), "info@example.nl") == "example.nl"


@pytest.mark.parametrize("sender", ["a@mail.shop.nl", "a@zmail.shop.nl"])
def test_given_no_subdomain_opt_in_when_the_sender_is_a_subdomain_then_its_spelling_does_not_matter(sender: str):
    assert topic_of((SenderEntry("shop.nl"),), sender) is None


def test_given_the_value_objects_when_changed_then_they_refuse():
    category = SenderCategory("Energy", Kind.TOPIC, (SenderEntry("example.nl"), SenderEntry("bad entry")))
    match = build_matcher([category])("info@example.nl")
    assert match is not None
    assert match.topic is not None
    values: list[tuple[object, str]] = [
        (category, "name"),
        (category.entries[0], "text"),
        (parse_entry("example.nl", subdomains=False), "value"),
        (validate_entries([category])[0], "rule"),
        (match, "topic"),
        (match.topic, "category"),
        (FileCategory("Huis", "A"), "name"),
        (ParsedList("", "Archive", ()), "archive_label"),
        (FileProblem("syntax", 1, "file"), "rule"),
        (FileProblems(()), "problems"),
    ]

    for value, name in values:
        with pytest.raises(FrozenInstanceError):
            setattr(value, name, None)
