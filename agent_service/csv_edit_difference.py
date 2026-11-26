"""Compare in-memory UTF-8 CSV snapshots without executing their contents."""

import csv
import io
import json
import re


MAX_SNAPSHOT_BYTES = 1024 * 1024
MAX_DATA_ROWS = 10_000
MAX_COLUMNS = 256
MAX_FIELD_CHARS = 65_536
MAX_CHANGES = 1_000
MAX_RESULT_BYTES = MAX_SNAPSHOT_BYTES

_QUOTED_FIELD = re.compile(r'"[^"]*(?:""[^"]*)*"(?=[,\r\n]|\Z)')


def _valid_quotes(text: str) -> bool:
    """Reject stray quotes as well as invalid quoted-field endings."""
    quote = text.find('"')
    while quote != -1:
        if quote and text[quote - 1] not in ",\r\n":
            return False
        field = _QUOTED_FIELD.match(text, quote)
        if field is None:
            return False
        quote = text.find('"', field.end())
    return True


class _InvalidSnapshot(ValueError):
    def __init__(self, reason: str, data_row: int | None = None):
        super().__init__(reason)
        self.reason = reason
        self.data_row = data_row


def _read_snapshot(snapshot: bytes) -> list[list[str]]:
    """Validate quote syntax before invoking the reader, which also limits fields."""
    if len(snapshot) > MAX_SNAPSHOT_BYTES:
        raise _InvalidSnapshot("snapshot_size_limit")
    try:
        text = snapshot.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise _InvalidSnapshot("invalid_utf8") from exc
    if not _valid_quotes(text):
        raise _InvalidSnapshot("malformed_csv")

    records: list[list[str]] = []
    with io.StringIO(text, newline="") as stream:
        reader = csv.reader(stream, dialect=csv.excel, strict=True)
        try:
            for data_row, fields in enumerate(reader):
                if data_row > MAX_DATA_ROWS:
                    raise _InvalidSnapshot("row_limit", data_row)
                if len(fields) > MAX_COLUMNS:
                    raise _InvalidSnapshot("column_limit", data_row)
                if any(len(value) > MAX_FIELD_CHARS for value in fields):
                    raise _InvalidSnapshot("field_size_limit", data_row)
                if data_row == 0 and not fields:
                    raise _InvalidSnapshot("missing_header", data_row)
                if data_row and len(fields) != len(records[0]):
                    raise _InvalidSnapshot("ragged_row", data_row)
                records.append(fields)
        except csv.Error as exc:
            raise _InvalidSnapshot("field_size_limit", len(records)) from exc
    if not records:
        raise _InvalidSnapshot("missing_header")
    return records


def compare_csv_edits(before: bytes, after: bytes) -> dict:
    """Compare comma-delimited UTF-8 snapshots with a required first header record.

    Success returns status ``identical_bytes``, ``identical_fields`` (same
    parsed text, different bytes), or ``different``, and an exhaustive
    ``changes`` list in row-major order. ``data_row`` is a 1-based logical
    data record (header excluded); ``column`` is a 1-based column in the
    original snapshot. Duplicate or empty column names are positional.
    Values are strings; embedded newline characters are preserved exactly.
    No record identity, edit intent, or authorization is inferred.

    The complete different-result fits MAX_RESULT_BYTES in standard
    non-indented JSON (including separators and ASCII-escaped Unicode).
    Refusals return ``not_comparable`` with a ``reason`` and no ``changes``.
    Snapshot errors identify the ``side`` and, where available, ``data_row``
    (0 denotes the header). A blank physical line outside quotes is a
    zero-field record, not a skipped line. A lower interpreter-wide
    ``csv.field_size_limit()`` may further restrict accepted field sizes.
    """
    if not isinstance(before, bytes) or not isinstance(after, bytes):
        raise TypeError("before and after must be bytes")

    side = "before"
    try:
        original = _read_snapshot(before)
        if before == after:
            return {"status": "identical_bytes", "changes": []}
        side = "after"
        edited = _read_snapshot(after)
    except _InvalidSnapshot as exc:
        result = {"status": "not_comparable", "reason": exc.reason, "side": side}
        if exc.data_row is not None:
            result["data_row"] = exc.data_row
        return result

    header = original[0]
    if len(header) != len(edited[0]):
        return {"status": "not_comparable", "reason": "column_count_changed"}
    if header != edited[0]:
        return {"status": "not_comparable", "reason": "header_changed"}
    if len(original) != len(edited):
        return {"status": "not_comparable", "reason": "row_count_changed"}

    changes = []
    result_bytes = len(json.dumps({"status": "different", "changes": []}))
    for data_row in range(1, len(original)):
        pairs = zip(original[data_row], edited[data_row])
        for column, (old, new) in enumerate(pairs, start=1):
            if old != new:
                if len(changes) == MAX_CHANGES:
                    return {"status": "not_comparable", "reason": "change_limit"}
                change = {"data_row": data_row, "column": column,
                          "column_name": header[column - 1], "before": old, "after": new}
                # dumps returns ASCII here, so character count is byte count.
                # Only one bounded change is serialized at a time.
                result_bytes += len(json.dumps(change, ensure_ascii=True)) + (2 if changes else 0)
                if result_bytes > MAX_RESULT_BYTES:
                    return {"status": "not_comparable", "reason": "result_size_limit"}
                changes.append(change)
    return {"status": "different" if changes else "identical_fields", "changes": changes}
