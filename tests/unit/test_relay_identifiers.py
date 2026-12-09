"""Relay identifiers are checked with fullmatch + explicit CR/LF refusal."""

import pytest

from spirrow_conclair.api.relay import build_header, check_identifiers
from spirrow_conclair.exceptions import ChatroomRelayUnprocessableError

GOOD = {
    "project": "spirrow-magickit",
    "origin": "T-origin.1",
    "target": "T_target-2",
    "persona": "Bohr",
    "head_msg_id": "msg-42",
}

BAD_SUFFIXES = ["\n", "\r\n", "\r"]
BAD_VALUES = {
    "middle_newline": lambda v: v[:1] + "\n" + v[1:],
    "comment_close": lambda v: v + "-->",
    "space": lambda v: v + " x",
    "non_ascii_digit": lambda v: v + "١",
    "leading_dash": lambda v: "-" + v,
}


def test_good_identifiers_pass() -> None:
    check_identifiers(**GOOD)


@pytest.mark.parametrize("field", list(GOOD))
@pytest.mark.parametrize("suffix", BAD_SUFFIXES, ids=repr)
def test_trailing_line_break_refused(field: str, suffix: str) -> None:
    with pytest.raises(ChatroomRelayUnprocessableError) as info:
        check_identifiers(**{**GOOD, field: GOOD[field] + suffix})
    assert info.value.error_type == "RelayIdentifierNotRepresentable"
    assert info.value.details["fields"] == [field]


@pytest.mark.parametrize("field", list(GOOD))
@pytest.mark.parametrize("mutation", list(BAD_VALUES))
def test_malformed_identifier_refused(field: str, mutation: str) -> None:
    with pytest.raises(ChatroomRelayUnprocessableError):
        check_identifiers(**{**GOOD, field: BAD_VALUES[mutation](GOOD[field])})


@pytest.mark.parametrize("value", ["msg-", "MSG-1", "msg-1a", "1"])
def test_head_msg_id_shape(value: str) -> None:
    with pytest.raises(ChatroomRelayUnprocessableError):
        check_identifiers(**{**GOOD, "head_msg_id": value})


def test_identifier_length_limit() -> None:
    check_identifiers(**{**GOOD, "target": "T" * 200})
    with pytest.raises(ChatroomRelayUnprocessableError):
        check_identifiers(**{**GOOD, "target": "T" * 201})


def test_header_is_one_line() -> None:
    header = build_header(
        project="p", origin="T-o", head_msg_id="msg-1", persona="Bohr"
    )
    assert header == "<!-- mindwire:relay v1 origin=p/T-o head=msg-1 persona=Bohr -->"


def test_header_refuses_a_line_break() -> None:
    from spirrow_conclair.exceptions import ChatroomRelayHeaderError

    with pytest.raises(ChatroomRelayHeaderError):
        build_header(project="p", origin="T-o\n", head_msg_id="msg-1", persona="Bohr")
