# SPDX-License-Identifier: AGPL-3.0-or-later
"""Names that fit every database's identifier limit.

PostgreSQL keeps at most 63 bytes of an identifier, and SQLAlchemy refuses
DDL whose constraint or index name is longer, so a foreign key named from
two long table names failed ``create_all`` and its migrations there. SQLite
has no limit, which is why only the PostgreSQL run saw it.

``fit_identifier`` is the one rule, for every dialect: a name that fits is
returned unchanged; a longer one is cut on a character boundary and given a
hash of the whole name, so two long names that share a prefix stay
distinct and the same name always maps to the same identifier.
"""

import hashlib

IDENTIFIER_MAX_BYTES = 63
_DIGEST_CHARS = 12


def fit_identifier(name: str, limit: int = IDENTIFIER_MAX_BYTES) -> str:
    """``name`` if it fits in ``limit`` bytes, else its head and a hash."""
    encoded = name.encode()
    if len(encoded) <= limit:
        return name
    digest = hashlib.sha1(encoded).hexdigest()[:_DIGEST_CHARS]
    head = encoded[: limit - len(digest) - 1].decode("utf-8", "ignore")
    return f"{head}_{digest}"
