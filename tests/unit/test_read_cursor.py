"""Unit tests for the read cursor service (pure functions).

``compute_unread_count`` was removed in the bug-fix that moved
per-thread counting into SQL -- see services/read_cursor.py docstring
for the rationale. The integration suite
(``tests/integration/test_api_read_cursor.py``) now pins the count
semantics directly against the live SQL.
"""

from __future__ import annotations

import pytest

from spirrow_conclair.exceptions import ChatroomIntegrityError
from spirrow_conclair.services.read_cursor import (
    contiguous_read_target,
    seen_range_joins_cursor,
    should_advance_cursor,
)


class TestShouldAdvanceCursor:
    def test_none_current_always_advances(self):
        # First mark_read on a never-read thread always advances.
        assert should_advance_cursor(None, "msg-001") is True
        assert should_advance_cursor(None, "msg-100") is True

    def test_requested_strictly_newer_advances(self):
        assert should_advance_cursor("msg-005", "msg-006") is True
        assert should_advance_cursor("msg-001", "msg-1000") is True

    def test_same_position_does_not_advance(self):
        assert should_advance_cursor("msg-042", "msg-042") is False

    def test_rewind_does_not_advance(self):
        # The user picked monotonic-forward only -- a request pointing
        # behind the current cursor is a silent no-op, not an error.
        assert should_advance_cursor("msg-042", "msg-010") is False
        assert should_advance_cursor("msg-1000", "msg-009") is False

    def test_malformed_requested_raises(self):
        with pytest.raises(ChatroomIntegrityError):
            should_advance_cursor("msg-005", "garbage")


class TestContiguousReadTarget:
    """T-identity-required-and-auto-read-cursor v1 §3 / v2 §3 (msg-062 / msg-064)."""

    def test_full_read_reaches_the_last_returned_msg(self):
        assert contiguous_read_target(None, [1, 2, 3], [1, 2, 3]) == 3

    def test_only_msgs_after_the_cursor_count(self):
        assert contiguous_read_target(2, [1, 2, 3, 4], [1, 2, 3, 4]) == 4

    def test_a_gap_after_the_cursor_stops_the_advance(self):
        # summary on a resolved thread: only the decide (5) came back, and
        # 3-4 were skipped, so nothing is read.
        assert contiguous_read_target(2, [1, 2, 3, 4, 5], [5]) is None

    def test_advance_stops_just_before_the_first_gap(self):
        assert contiguous_read_target(None, [1, 2, 3, 4], [1, 2, 4]) == 2

    def test_the_decide_right_after_the_cursor_is_read(self):
        assert contiguous_read_target(4, [1, 2, 3, 4, 5], [5]) == 5

    def test_a_msg_posted_after_the_read_is_not_read(self):
        # 4 exists by the time the thread is re-read, but the response
        # carried 1-3 only (Obj-1-4, msg-063).
        assert contiguous_read_target(None, [1, 2, 3, 4], [1, 2, 3]) == 3

    def test_nothing_after_the_cursor_means_no_target(self):
        assert contiguous_read_target(3, [1, 2, 3], [1, 2, 3]) is None

    def test_no_msgs_means_no_target(self):
        assert contiguous_read_target(None, [], []) is None

    def test_numeric_not_lexicographic_order(self):
        assert contiguous_read_target(9, [9, 10, 100], [10, 100]) == 100


@pytest.mark.parametrize(
    ("cursor", "seen_from", "thread_nums", "joins"),
    [
        # The next msg of the thread after the cursor starts the range.
        (3, 5, [1, 3, 5, 6], True),
        # An unread msg of this thread lies between cursor and range.
        (3, 6, [1, 3, 5, 6], False),
        # No cursor: joins only when the range starts at the first msg.
        (None, 1, [1, 2], True),
        (None, 2, [1, 2], False),
        # Range starts at or before the cursor (F <= C < U): overlaps the
        # read part and joins (Einstein advisory 3).
        (5, 3, [1, 3, 5, 6], True),
        (5, 5, [1, 3, 5, 6], True),
        # Numbers missing from thread_nums (other threads' msgs) are no gap.
        (3, 9, [1, 3, 9], True),
    ],
)
def test_seen_range_joins_cursor(cursor, seen_from, thread_nums, joins):
    assert seen_range_joins_cursor(cursor, seen_from, thread_nums) is joins
