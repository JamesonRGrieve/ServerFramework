# SPDX-License-Identifier: AGPL-3.0-or-later
"""Which external identifiers may key a linked account.

A sign-in through an external directory or IdP finds its local account by
the identifier the source asserts. If that identifier can later name a
different person (an email address or username reassigned, an account
renamed), the new holder signs in as the old one: an account takeover.
So a link is keyed only on an identifier that is never reassigned:

- a SAML persistent NameID (SAML Core §8.3.7: never reassigned);
- an attribute that exists to be a stable id (``STABLE_ID_ATTRIBUTES``):
  directory object GUIDs/UUIDs, SAML subject-id/pairwise-id, the eduPerson
  unique and targeted ids, Entra's object identifier, employeeNumber;
- anything else only where the source's administrator has declared it
  stable on the configuration (``subject_is_stable`` / ``id_attribute_is_stable``),
  taking responsibility that it is never reassigned.
"""

from typing import FrozenSet, Optional

NAMEID_FORMAT_PERSISTENT = "urn:oasis:names:tc:SAML:2.0:nameid-format:persistent"

STABLE_ID_ATTRIBUTES: FrozenSet[str] = frozenset(
    name.lower()
    for name in (
        # LDAP / Active Directory object ids
        "entryUUID",
        "objectGUID",
        "nsUniqueId",
        "ipaUniqueID",
        "GUID",
        "orclGUID",
        # SAML V2.0 Subject Identifier Attributes Profile
        "urn:oasis:names:tc:SAML:attribute:subject-id",
        "urn:oasis:names:tc:SAML:attribute:pairwise-id",
        "subject-id",
        "pairwise-id",
        # eduPerson: eduPersonUniqueId, eduPersonTargetedID
        "urn:oid:1.3.6.1.4.1.5923.1.1.1.13",
        "urn:oid:1.3.6.1.4.1.5923.1.1.1.10",
        "eduPersonUniqueId",
        "eduPersonTargetedID",
        # Microsoft Entra ID / ADFS
        "http://schemas.microsoft.com/identity/claims/objectidentifier",
        "objectidentifier",
        # HR-issued, not reassigned
        "employeeNumber",
        "urn:oid:2.16.840.1.113730.3.1.3",
    )
)


def is_stable_attribute(name: Optional[str]) -> bool:
    """Whether ``name`` (matched without regard to case) is an attribute
    that exists to be a never-reassigned id."""
    return bool(name) and str(name).lower() in STABLE_ID_ATTRIBUTES


def is_stable_name_id_format(name_id_format: Optional[str]) -> bool:
    """Whether a NameID of ``name_id_format`` is never reassigned: only a
    persistent one (emailAddress, unspecified, X.509 subject, Windows and
    Kerberos names all follow a rename)."""
    return name_id_format == NAMEID_FORMAT_PERSISTENT
