"""Sequential Alembic revision ids.

Every migration in migrations/versions is numbered with four digits (0001,
0002, ...). migrations/env.py calls next_revision_id from Alembic's
process_revision_directives hook, so a plain ``alembic revision
--autogenerate -m "..."`` names the new file after the next number;
tests/db/test_revisions.py fails if the history ever breaks the sequence.
"""

import re

REVISION_ID = re.compile(r"[0-9]{4}")


def next_revision_id(head):
    """Return the four digit id that follows head, or 0001 when there is no head yet."""
    if head is None:
        return "0001"
    if not isinstance(head, str) or not REVISION_ID.fullmatch(head):
        raise ValueError(
            f"cannot number the next migration after head {head!r}: "
            "expected a single four digit revision id such as '0002'"
        )
    if head == "9999":
        raise ValueError("cannot number the next migration after head '9999': four digit ids are exhausted")
    return f"{int(head) + 1:04d}"
