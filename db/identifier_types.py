"""Changing whether an identifier type is hard.

user_identifiers.is_hard is a copy of identifier_types.is_hard, kept so the
partial unique index can stop a hard identifier from belonging to more than one
user. set_identifier_type_hardness is the only supported way to change the
flag: it updates the type and every copy in the caller's transaction.

Turning a hard type into a not-hard one is always allowed. Turning a not-hard
type into a hard one is refused with HardnessConflictError while any identifier
of that type is linked to more than one user, and nothing is changed.

The type row is locked with SELECT ... FOR UPDATE, so code that links
identifiers should read the type's is_hard with FOR SHARE in its own
transaction to never copy a flag that is being changed.
"""

import logging

from sqlalchemy import func, select, update

from db.models import identifier_types, identifiers, user_identifiers

logger = logging.getLogger(__name__)


class HardnessConflictError(ValueError):
    """Raised when a type cannot become hard because identifiers are shared."""


def shared_identifier_ids(connection, identifier_type_id):
    """Return the ids of identifiers of the type linked to more than one user."""
    return connection.execute(
        select(user_identifiers.c.identifier_id)
        .join(identifiers, identifiers.c.id == user_identifiers.c.identifier_id)
        .where(identifiers.c.identifier_type_id == identifier_type_id)
        .group_by(user_identifiers.c.identifier_id)
        .having(func.count() > 1)
        .order_by(user_identifiers.c.identifier_id)
    ).scalars().all()


def set_identifier_type_hardness(connection, identifier_type_id, is_hard):
    """Set a type's is_hard and every user_identifiers copy of it.

    Runs on the given connection inside its current transaction; the caller
    commits or rolls back. Raises LookupError when the type does not exist and
    HardnessConflictError, before any change, when the type would become hard
    while one of its identifiers is linked to more than one user. Returns the
    number of user_identifiers rows updated.
    """
    current = connection.execute(
        select(identifier_types.c.is_hard)
        .where(identifier_types.c.id == identifier_type_id)
        .with_for_update()
    ).scalar_one_or_none()
    if current is None:
        raise LookupError(f"identifier type {identifier_type_id} does not exist")
    shared = shared_identifier_ids(connection, identifier_type_id) if is_hard else []
    if shared:
        raise HardnessConflictError(
            f"identifier type {identifier_type_id} cannot become hard: "
            f"{len(shared)} identifier(s) are linked to more than one user: "
            + ", ".join(str(identifier_id) for identifier_id in shared)
        )
    connection.execute(
        update(identifier_types)
        .where(identifier_types.c.id == identifier_type_id)
        .values(is_hard=is_hard)
    )
    updated = connection.execute(
        update(user_identifiers)
        .where(
            user_identifiers.c.identifier_id.in_(
                select(identifiers.c.id).where(
                    identifiers.c.identifier_type_id == identifier_type_id
                )
            ),
            user_identifiers.c.is_hard.is_distinct_from(is_hard),
        )
        .values(is_hard=is_hard)
    ).rowcount
    logger.info(
        "identifier type hardness set, pending caller commit "
        "identifier_type_id=%s was_hard=%s is_hard=%s user_identifiers_updated=%d",
        identifier_type_id,
        current,
        is_hard,
        updated,
    )
    return updated
