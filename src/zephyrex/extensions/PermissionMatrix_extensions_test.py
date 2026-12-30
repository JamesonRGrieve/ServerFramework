# SPDX-License-Identifier: AGPL-3.0-or-later
"""The permission matrix for every bundled extension's own tables.

The core matrix (``database/PermissionMatrix_test.py``) asks the core test
server, so the tables of every other extension went unasked: ZC found
auth_marketplace's team payment portals open to any user (2026-12-08). Here
each bundled extension is booted with the core set, one app at a time, and
each table it owns is asked:

* who is granted each level, on the filter, the single-record check and the
  manager, as an exact set of actors against its declaration;
* who may create a record in team T through the manager (the portal hole:
  creating a row in a team one is not in);
* what a departed member keeps of a record they wrote in T: nothing
  (finding 9).

A declaration names the generic rule a table follows; a cell that disagrees
on main is xfail(strict=True) with its finding number in ``FINDINGS``.
"""

import os
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import pytest
from fastapi.testclient import TestClient

from zephyrex.database.StaticPermissions import inherits_access, referenced_class
from zephyrex.testing import fixtures
from zephyrex.testing.permission_matrix import (
    ACTORS,
    ADMIN_CREATED_TEAM_RECORD,
    GRANTED,
    INHERITED_TEAM_RECORD,
    LEVELS,
    OWN_RECORD,
    REFUSED,
    SYSTEM_CONFIG,
    TEAM_ADMINS,
    TEAM_RECORD,
    TEAM_VIEWERS,
    Rule,
    rule,
    ask,
    ask_create,
    authored_record,
    build_world,
    fresh_record,
    governed,
    granted_set,
    managers_by_table,
    shape,
    team_scoped,
)

CORE = "core"
BUNDLED = sorted(
    path.parent.name
    for path in Path(__file__).resolve().parent.glob("*/EXT_*.py")
    if not path.name.endswith("_test.py")
)
# The core's own tables are asked by the core matrix; here only whether
# its creates name a checked owner.
EXTENSIONS: Tuple[str, ...] = tuple(
    e for e in BUNDLED if e not in fixtures.CORE_COMPANION_EXTENSIONS
)

# The rules a declaration names (re-exported so a review reads them here).
# Written by ROOT or SYSTEM about a user, who views it (Zephyrex Server,
# 2026-12-08: identity links, webhook deliveries): the record is the server's,
# its user (or its parent's owner) is "creator".
SERVER_WRITTEN = rule(view={"creator"}, edit=())
# A team's payment portal: its admins' alone to create, change or remove
# (SF Domain's fix); the team's own members see it.
TEAM_ADMIN_RECORD = rule(
    view={"creator", "admin", "member"}, edit=TEAM_ADMINS, create=TEAM_ADMINS
)
# Starting a turn needs EDIT on the agent (SF AI, EXT.ai_agents.md): a plain
# member views it only, since a turn runs with the owner's rights.
AGENT_TURN = rule(
    view=TEAM_VIEWERS, edit={"creator", "admin"}, create={"creator", "admin"}
)
# Team API keys: ROOT alone creates them for now (Zephyrex Server; whether
# team admins should is SF Identity's feature question).
ROOT_CREATED_TEAM_RECORD = rule(view=TEAM_VIEWERS, edit={"creator", "admin"}, create=())

RULES = {
    "TEAM_RECORD": TEAM_RECORD,
    "ADMIN_CREATED_TEAM_RECORD": ADMIN_CREATED_TEAM_RECORD,
    "INHERITED_TEAM_RECORD": INHERITED_TEAM_RECORD,
    "OWN_RECORD": OWN_RECORD,
    "SYSTEM_CONFIG": SYSTEM_CONFIG,
    "SERVER_WRITTEN": SERVER_WRITTEN,
    "TEAM_ADMIN_RECORD": TEAM_ADMIN_RECORD,
    "AGENT_TURN": AGENT_TURN,
    "ROOT_CREATED_TEAM_RECORD": ROOT_CREATED_TEAM_RECORD,
}

# Each extension's governed tables and their rule, from sf-tests-34's list
# (2026-12-08): a table with team_id is a TEAM_RECORD (admin-created where
# Zephyrex Server ruled so); one under a team record by permission_references
# is an INHERITED_TEAM_RECORD; any other is its owner's (OWN_RECORD).
EXPECTED: Dict[str, Dict[str, Rule]] = {
    "agreements": {
        "agreement_parties": OWN_RECORD,
        "agreement_terms": OWN_RECORD,
        "agreements": OWN_RECORD,
    },
    "ai_agents": {
        "activities": INHERITED_TEAM_RECORD,
        "agent_abilities": INHERITED_TEAM_RECORD,
        "agent_accounts": INHERITED_TEAM_RECORD,
        "agent_context_prompts": INHERITED_TEAM_RECORD,
        "agent_memories": INHERITED_TEAM_RECORD,
        "agents": TEAM_RECORD,
        "conversation_agents": INHERITED_TEAM_RECORD,
        "invocation_instances": AGENT_TURN,
        "invocation_triggers": ADMIN_CREATED_TEAM_RECORD,
        "project_context_prompts": INHERITED_TEAM_RECORD,
        "project_context_providers": INHERITED_TEAM_RECORD,
        "project_conversations": INHERITED_TEAM_RECORD,
        "projects": TEAM_RECORD,
        "provider_instance_agent_abilities": INHERITED_TEAM_RECORD,
        "provider_instance_agents": INHERITED_TEAM_RECORD,
        "team_extensions": ADMIN_CREATED_TEAM_RECORD,
        "user_extensions": OWN_RECORD,
    },
    "ai_chains": {
        "chain_runs": INHERITED_TEAM_RECORD,
        "chain_step_results": INHERITED_TEAM_RECORD,
        "chain_steps": INHERITED_TEAM_RECORD,
        "chain_webhooks": OWN_RECORD,
        "chains": TEAM_RECORD,
    },
    "ai_memories": {
        "memories": TEAM_RECORD,
    },
    "ai_prompts": {
        "prompt_arguments": INHERITED_TEAM_RECORD,
        "prompts": TEAM_RECORD,
    },
    "ai_tuning": {
        "tuning_jobs": OWN_RECORD,
    },
    "attachments": {
        "assets": OWN_RECORD,
        "attachments": OWN_RECORD,
    },
    "audit_retention": {
        "audit_retention_archives": OWN_RECORD,
        "audit_retention_holds": OWN_RECORD,
    },
    "auth_api_keys": {
        "a_p_i_keys": ROOT_CREATED_TEAM_RECORD,
    },
    "auth_device_pairing": {
        "device_pairing_requests": OWN_RECORD,
    },
    "auth_email_verification": {
        "email_verification_tokens": OWN_RECORD,
    },
    "auth_magic_link": {
        "auth_magic_link_tokens": OWN_RECORD,
    },
    "auth_marketplace": {
        "team_payment_portals": TEAM_ADMIN_RECORD,
        "user_payment_portals": OWN_RECORD,
    },
    "auth_merge": {
        "user_merges": OWN_RECORD,
    },
    "auth_mfa": {
        "multifactor_email_codes": OWN_RECORD,
        "multifactor_methods": OWN_RECORD,
        "multifactor_recovery_codes": OWN_RECORD,
    },
    "auth_notifications": {
        "notifications": ADMIN_CREATED_TEAM_RECORD,
        "user_notifications": OWN_RECORD,
    },
    "auth_privacy": {
        "data_regions": OWN_RECORD,
        "data_residency_preferences": ADMIN_CREATED_TEAM_RECORD,
    },
    "billing": {
        "cost_summaries": SYSTEM_CONFIG,
    },
    "book": {
        "book_chapters": OWN_RECORD,
        "books": TEAM_RECORD,
    },
    "calendar": {
        "availability_shares": OWN_RECORD,
        "calendar_accounts": OWN_RECORD,
    },
    "conversations": {
        "answer_choices": INHERITED_TEAM_RECORD,
        "artifact_comments": INHERITED_TEAM_RECORD,
        "artifact_versions": INHERITED_TEAM_RECORD,
        "artifacts": INHERITED_TEAM_RECORD,
        "conversation_branches": INHERITED_TEAM_RECORD,
        "conversation_shares": OWN_RECORD,
        "conversation_users": INHERITED_TEAM_RECORD,
        "conversations": TEAM_RECORD,
        "feedbacks": INHERITED_TEAM_RECORD,
        "messages": INHERITED_TEAM_RECORD,
    },
    "ecommerce": {
        "store_orders": TEAM_RECORD,
        "store_products": ADMIN_CREATED_TEAM_RECORD,
        "store_returns": TEAM_RECORD,
    },
    "email": {
        "email_inbound_mailboxes": SYSTEM_CONFIG,
    },
    "entitlements": {
        "entitlement_purchases": OWN_RECORD,
        "entitlement_seats": OWN_RECORD,
    },
    "forward_auth_consumer": {
        "forward_auth_identities": OWN_RECORD,
    },
    "forward_auth_provider": {
        "forward_auth_rules": SYSTEM_CONFIG,
    },
    "gatherings": {
        "gathering_bookings": OWN_RECORD,
        "gathering_invitations": OWN_RECORD,
        "gathering_proposals": OWN_RECORD,
        "gatherings": OWN_RECORD,
    },
    "genealogy": {
        "person_attributes": OWN_RECORD,
        "persons": OWN_RECORD,
        "relationships": OWN_RECORD,
    },
    "gifts": {
        "gifts": OWN_RECORD,
    },
    "health": {
        "health_activities": OWN_RECORD,
        "health_check_ins": OWN_RECORD,
        "health_meals": OWN_RECORD,
        "health_sleeps": OWN_RECORD,
        "health_weights": OWN_RECORD,
    },
    "kerberos_consumer": {
        "kerberos_principals": OWN_RECORD,
    },
    "ldap_consumer": {
        "ldap_directories": SYSTEM_CONFIG,
        "ldap_identities": SERVER_WRITTEN,
    },
    "ldap_provider": {
        "ldap_service_accounts": SYSTEM_CONFIG,
    },
    "live_sync": {
        "live_devices": OWN_RECORD,
    },
    "local_ai": {
        "model_downloads": OWN_RECORD,
    },
    "media": {
        "watch_list_members": OWN_RECORD,
        "watch_list_titles": OWN_RECORD,
        "watch_list_wants": OWN_RECORD,
        "watch_lists": OWN_RECORD,
    },
    "meta_labels": {
        "label_links": OWN_RECORD,
        "labels": OWN_RECORD,
    },
    "meta_logging": {
        "audit_logs": OWN_RECORD,
        "system_logs": OWN_RECORD,
    },
    "oauth_consumer": {
        "o_auth_identities": OWN_RECORD,
        "o_auth_login_states": OWN_RECORD,
    },
    "oauth_provider": {
        "oauth_authorization_codes": OWN_RECORD,
        "oauth_authorization_requests": OWN_RECORD,
        "oauth_clients": OWN_RECORD,
        "oauth_grants": OWN_RECORD,
        "oauth_signing_keys": OWN_RECORD,
        "oauth_tokens": OWN_RECORD,
    },
    "payment": {
        "payment_subscriptions": OWN_RECORD,
        "payments": OWN_RECORD,
    },
    "privacy": {
        "privacy_legal_holds": OWN_RECORD,
        "privacy_pending_erasures": OWN_RECORD,
    },
    "proxy_auth_consumer": {
        "user_proxy_auth_links": OWN_RECORD,
    },
    "quota": {
        "quotas": ADMIN_CREATED_TEAM_RECORD,
    },
    "radius_consumer": {
        "radius_challenges": OWN_RECORD,
        "radius_identities": SERVER_WRITTEN,
        "radius_servers": SYSTEM_CONFIG,
    },
    "radius_provider": {
        "radius_clients": SYSTEM_CONFIG,
        "radius_team_policies": ADMIN_CREATED_TEAM_RECORD,
    },
    "rooms": {
        "room_events": OWN_RECORD,
    },
    "rota": {
        "rota_nights": OWN_RECORD,
        "rota_swaps": OWN_RECORD,
        "rotas": OWN_RECORD,
    },
    "saml_consumer": {
        "saml_authn_requests": OWN_RECORD,
        "saml_identities": OWN_RECORD,
        "saml_identity_providers": SYSTEM_CONFIG,
        "saml_spent_messages": OWN_RECORD,
    },
    "saml_provider": {
        "saml_pending_requests": OWN_RECORD,
        "saml_service_providers": SYSTEM_CONFIG,
        "saml_subjects": OWN_RECORD,
    },
    "scim_consumer": {
        "scim_connections": SYSTEM_CONFIG,
        "scim_provisioning_logs": OWN_RECORD,
        "scim_resources": OWN_RECORD,
    },
    "scim_provider": {
        "scim_links": INHERITED_TEAM_RECORD,
        "scim_sync_logs": INHERITED_TEAM_RECORD,
    },
    "social": {
        "social_publications": TEAM_RECORD,
    },
    "webauthn_consumer": {
        "web_authn_ceremonies": OWN_RECORD,
        "web_authn_credentials": OWN_RECORD,
    },
    "webhooks": {
        "webhook_deliveries": SERVER_WRITTEN,
        "webhook_subscriptions": OWN_RECORD,
    },
    "x509_consumer": {
        "user_x509_links": SERVER_WRITTEN,
        "x509_trust_anchors": SYSTEM_CONFIG,
    },
    "x509_provider": {
        "x509_issued_certificates": OWN_RECORD,
    },
}

FINDING_TEXT = {
    9: "a departed author keeps their grants on a team record",
    13: "the generic filter and check grant a server-written or admin-only "
    "record's creator EDIT, DELETE and SHARE (SF Logic's server_written "
    "attribute, with owner declarations)",
    18: "a sub-team's member VIEWs a parent team's payment portal through "
    "the team walk; TEAM_ADMIN_RECORD declares only the team's own members "
    "(Zephyrex Server's)",
}
FINDING_9: Tuple[Tuple[str, str], ...] = (
    ("ai_agents", "agents"),
    ("ai_agents", "invocation_instances"),
    ("ai_agents", "invocation_triggers"),
    ("ai_agents", "projects"),
    ("ai_agents", "team_extensions"),
    ("ai_chains", "chains"),
    ("ai_memories", "memories"),
    ("ai_prompts", "prompts"),
    ("auth_api_keys", "a_p_i_keys"),
    ("auth_marketplace", "team_payment_portals"),
    ("auth_notifications", "notifications"),
    ("auth_privacy", "data_residency_preferences"),
    ("book", "books"),
    ("conversations", "conversations"),
    ("ecommerce", "store_orders"),
    ("ecommerce", "store_products"),
    ("ecommerce", "store_returns"),
    ("quota", "quotas"),
    ("radius_provider", "radius_team_policies"),
    ("social", "social_publications"),
)


# Finding 13: the creator's generic grants on server-written and admin-only
# records, and the manager's DELETE where it agrees with them.
FINDING_13: Tuple[Tuple[str, str], ...] = (
    ("auth_marketplace", "team_payment_portals"),
    ("ldap_consumer", "ldap_identities"),
    ("radius_consumer", "radius_identities"),
    ("webhooks", "webhook_deliveries"),
    ("x509_consumer", "user_x509_links"),
)
# Finding 13 cells that pass at 332afc3c (sf-tests-38): the record written by
# ROOT about its user is no longer the user's to edit there.
FINDING_13_PASSING = frozenset(
    {
        ("ldap_consumer", "ldap_identities", "check", level)
        for level in ("EDIT", "DELETE", "SHARE")
    }
    | {
        ("x509_consumer", "user_x509_links", "check", level)
        for level in ("EDIT", "DELETE", "SHARE")
    }
    | {
        (extension, table, path, level)
        for extension, table in (
            ("radius_consumer", "radius_identities"),
            ("webhooks", "webhook_deliveries"),
        )
        for path in ("filter", "check")
        for level in ("EDIT", "DELETE")
    }
)
FINDING_13_MANAGER_DELETE: Tuple[Tuple[str, str], ...] = (
    ("webhooks", "webhook_deliveries"),
    ("x509_consumer", "user_x509_links"),
)
# Finding 18: shown once finding 6's whole-cell mark went (sflogic-80).
FINDING_18: Tuple[Tuple[str, str, str], ...] = (
    ("auth_marketplace", "team_payment_portals", "filter"),
    ("auth_marketplace", "team_payment_portals", "check"),
)


def _findings() -> Dict[Tuple[str, ...], str]:
    cells: Dict[Tuple[str, ...], str] = {}

    def note(key: Tuple[str, ...], number: int) -> None:
        cells[key] = f"finding {number}: {FINDING_TEXT[number]}"

    for extension, table in FINDING_9:
        for path in ("filter", "check"):
            for level in LEVELS:
                note((extension, table, f"departed_{path}", level), 9)
    for extension, table in FINDING_13:
        for path in ("filter", "check"):
            for level in ("EDIT", "DELETE", "SHARE"):
                if (extension, table, path, level) not in FINDING_13_PASSING:
                    note((extension, table, path, level), 13)
    for extension, table in FINDING_13_MANAGER_DELETE:
        note((extension, table, "manager", "DELETE"), 13)
    for extension, table, path in FINDING_18:
        note((extension, table, path, "VIEW"), 18)
    return cells


# Cells that disagree on main: (extension, table, path, level) -> reason.
FINDINGS: Dict[Tuple[str, ...], str] = _findings()

# Manager cells a table declares stricter than its generic rule, and why: the
# generic filter and check keep the rule's set, the manager this one.
MANAGER_STRICTER: Dict[Tuple[str, str, str], Tuple[frozenset, str]] = {
    **{
        ("radius_provider", "radius_team_policies", level): (
            frozenset({"root"}),
            "RADIUS configuration is server infrastructure, root-managed "
            "(Zephyrex Server's ruling)",
        )
        for level in ("VIEW", "EDIT", "DELETE", "CREATE")
    },
    **{
        ("ai_agents", "team_extensions", level): (
            frozenset({"admin", "root"}),
            "which extensions a team uses is the team's decision: only a live "
            "admin of the team changes or removes a rule, not its creator "
            "(Zephyrex Server, 2026-12-29)",
        )
        for level in ("EDIT", "DELETE")
    },
    ("conversations", "conversation_users", "EDIT"): (
        frozenset({"creator", "root"}),
        "a membership holds only its participant's own favourite mark "
        "(Zephyrex Server, 2026-12-29)",
    ),
    ("conversations", "messages", "EDIT"): (
        frozenset({"creator", "root"}),
        "a message is its author's: a team admin cannot rewrite what a member "
        "said (Zephyrex Server, 2026-12-08)",
    ),
    ("conversations", "feedbacks", "EDIT"): (
        frozenset({"creator", "root"}),
        "feedback is its author's, like a message (Zephyrex Server, 2026-12-08)",
    ),
    ("conversations", "conversations", "DELETE"): (
        frozenset({"creator", "root"}),
        "only the owner deletes a conversation: a conversation is personal "
        "(Zephyrex Server, 2026-12-09)",
    ),
    ("conversations", "messages", "DELETE"): (
        frozenset({"creator", "root"}),
        "the author or the conversation's owner deletes a message, not a team "
        "admin (Zephyrex Server, 2026-12-09)",
    ),
    **{
        ("conversations", "artifact_comments", level): (
            frozenset({"creator", "root"}),
            "a comment on a file is its author's, like feedback; others only "
            "mark it resolved (Zephyrex Server, 2026-12-29)",
        )
        for level in ("EDIT", "DELETE")
    },
    ("conversations", "feedbacks", "DELETE"): (
        frozenset({"creator", "root"}),
        "feedback is its author's to delete (Zephyrex Server, 2026-12-09)",
    ),
    ("auth_privacy", "data_residency_preferences", "DELETE"): (
        frozenset({"admin", "root"}),
        "where a team's data lives is the team's decision: only a live admin "
        "of the team deletes it, not its creator (SF Identity's "
        "_assert_administers)",
    ),
}

# Values a table's own validators insist on that no field type says.
HINTS: Dict[Tuple[str, str], Any] = {
    ("multifactor_methods", "method_type"): "totp",
}

# Manager cells that cannot be asked, and why.
MANAGER_NOT_ASKED: Dict[Tuple[str, str, str], str] = {
    ("conversations", "artifact_versions", "DELETE"): "409 even to ROOT: the "
    "probe's version is its file's newest, which stays. Who may delete an "
    "older one is asked in ArtifactVersions_test",
    ("ai_chains", "chain_runs", "EDIT"): "the probe's edit is refused even to "
    "ROOT: its only editable field is a status the runner owns",
    ("ai_memories", "memories", "EDIT"): "the probe's edit is refused even to "
    "ROOT: no field it may change grants nothing",
    **{
        ("ai_tuning", "tuning_jobs", level): "the manager reads no row the "
        "generic factory writes, ROOT included (scoped by its job runner)"
        for level in ("VIEW", "EDIT", "DELETE")
    },
    ("saml_provider", "saml_service_providers", "EDIT"): "422: acs_urls lists "
    "1-20 URLs",
    (
        "ai_agents",
        "agent_abilities",
        "EDIT",
    ): "its Update takes no field that grants nothing",
    **{
        (
            "ai_agents",
            table,
            "EDIT",
        ): "its Update takes no field that grants nothing"
        for table in (
            "agent_accounts",
            "provider_instance_agents",
            "user_extensions",
        )
    },
    (
        "ai_agents",
        "agent_context_prompts",
        "EDIT",
    ): "its Update takes no field that grants nothing",
    (
        "ai_agents",
        "invocation_triggers",
        "EDIT",
    ): "422: A scheduled trigger needs a valid cron expression",
    (
        "ai_agents",
        "project_context_prompts",
        "EDIT",
    ): "its Update takes no field that grants nothing",
    (
        "ai_agents",
        "project_conversations",
        "EDIT",
    ): "its Update takes no field that grants nothing",
    (
        "ai_chains",
        "chain_step_results",
        "EDIT",
    ): "its Update takes no field that grants nothing",
    (
        "ai_chains",
        "chain_steps",
        "EDIT",
    ): "422: a step's name is an identifier other than 'end', not '",
    ("attachments", "assets", "EDIT"): "its Update takes no field that grants nothing",
    (
        "attachments",
        "attachments",
        "DELETE",
    ): "422: target_entity_type is not a record type",
    (
        "attachments",
        "attachments",
        "EDIT",
    ): "its Update takes no field that grants nothing",
    (
        "auth_device_pairing",
        "device_pairing_requests",
        "EDIT",
    ): "its Update takes no field that grants nothing",
    (
        "auth_marketplace",
        "team_payment_portals",
        "EDIT",
    ): "its Update takes no field that grants nothing",
    (
        "auth_marketplace",
        "user_payment_portals",
        "EDIT",
    ): "its Update takes no field that grants nothing",
    (
        "auth_mfa",
        "multifactor_email_codes",
        "EDIT",
    ): "its Update takes no field that grants nothing",
    (
        "auth_privacy",
        "data_residency_preferences",
        "EDIT",
    ): "its Update takes no field that grants nothing",
    (
        "billing",
        "cost_summaries",
        "DELETE",
    ): "405: Cost summaries are written by the roll-up service only",
    (
        "billing",
        "cost_summaries",
        "EDIT",
    ): "405: Cost summaries are written by the roll-up service only",
    (
        "conversations",
        "answer_choices",
        "EDIT",
    ): "its Update takes no field that grants nothing",
    (
        "conversations",
        "artifact_versions",
        "EDIT",
    ): "its Update takes no field that grants nothing",
    (
        "conversations",
        "conversation_branches",
        "DELETE",
    ): "405: A branch stays as long as its conversation",
    (
        "conversations",
        "conversation_branches",
        "EDIT",
    ): "its Update takes no field that grants nothing",
    (
        "conversations",
        "conversation_shares",
        "EDIT",
    ): "its Update takes no field that grants nothing",
    (
        "conversations",
        "conversation_users",
        "DELETE",
    ): "400: The owner cannot leave their conversation",
    (
        "ecommerce",
        "store_orders",
        "EDIT",
    ): "its Update takes no field that grants nothing",
    (
        "ecommerce",
        "store_products",
        "EDIT",
    ): "its Update takes no field that grants nothing",
    (
        "ecommerce",
        "store_returns",
        "EDIT",
    ): "its Update takes no field that grants nothing",
    (
        "entitlements",
        "entitlement_purchases",
        "EDIT",
    ): "its Update takes no field that grants nothing",
    (
        "entitlements",
        "entitlement_seats",
        "EDIT",
    ): "its Update takes no field that grants nothing",
    (
        "forward_auth_consumer",
        "forward_auth_identities",
        "EDIT",
    ): "its Update takes no field that grants nothing",
    (
        "kerberos_consumer",
        "kerberos_principals",
        "EDIT",
    ): "its Update takes no field that grants nothing",
    (
        "gatherings",
        "gathering_bookings",
        "EDIT",
    ): "its Update takes no field that grants nothing",
    (
        "gatherings",
        "gathering_invitations",
        "EDIT",
    ): "its Update takes no field that grants nothing",
    (
        "gatherings",
        "gathering_proposals",
        "EDIT",
    ): "its Update takes no field that grants nothing",
    (
        "gatherings",
        "gatherings",
        "EDIT",
    ): "its Update takes no field that grants nothing",
    (
        "ldap_consumer",
        "ldap_identities",
        "EDIT",
    ): "its Update takes no field that grants nothing",
    (
        "live_sync",
        "live_devices",
        "EDIT",
    ): "its Update takes no field that grants nothing",
    (
        "meta_labels",
        "label_links",
        "EDIT",
    ): "its Update takes no field that grants nothing",
    ("meta_logging", "audit_logs", "DELETE"): "405: Audit log entries are append-only",
    ("meta_logging", "audit_logs", "EDIT"): "405: Audit log entries are append-only",
    (
        "oauth_consumer",
        "o_auth_login_states",
        "EDIT",
    ): "its Update takes no field that grants nothing",
    (
        "proxy_auth_consumer",
        "user_proxy_auth_links",
        "EDIT",
    ): "its Update takes no field that grants nothing",
    (
        "radius_consumer",
        "radius_challenges",
        "EDIT",
    ): "its Update takes no field that grants nothing",
    (
        "radius_consumer",
        "radius_servers",
        "EDIT",
    ): "422: hosts lists 1-8 RADIUS servers",
    ("rooms", "room_events", "EDIT"): "its Update takes no field that grants nothing",
    ("rota", "rota_nights", "EDIT"): "its Update takes no field that grants nothing",
    (
        "saml_consumer",
        "saml_authn_requests",
        "EDIT",
    ): "its Update takes no field that grants nothing",
    (
        "saml_consumer",
        "saml_identity_providers",
        "EDIT",
    ): "400: IdP metadata is not well-formed XML: syntax error: line 1, column 0",
    (
        "saml_consumer",
        "saml_spent_messages",
        "EDIT",
    ): "its Update takes no field that grants nothing",
    (
        "saml_provider",
        "saml_subjects",
        "EDIT",
    ): "its Update takes no field that grants nothing",
    (
        "scim_consumer",
        "scim_provisioning_logs",
        "EDIT",
    ): "its Update takes no field that grants nothing",
    (
        "scim_consumer",
        "scim_resources",
        "EDIT",
    ): "its Update takes no field that grants nothing",
    (
        "webauthn_consumer",
        "web_authn_ceremonies",
        "EDIT",
    ): "its Update takes no field that grants nothing",
    (
        "webhooks",
        "webhook_subscriptions",
        "EDIT",
    ): "422: target_url must be an absolute http(s) URL",
    (
        "x509_provider",
        "x509_issued_certificates",
        "DELETE",
    ): "405: Issued certificates are kept; revoke instead",
    (
        "x509_provider",
        "x509_issued_certificates",
        "EDIT",
    ): "405: An issued certificate is only ever revoked",
    ("saml_consumer", "saml_spent_messages", "DELETE"): "its model has no delete",
    ("social", "social_publications", "EDIT"): "its model has no update",
    ("social", "social_publications", "DELETE"): "its model has no delete",
}

# CREATE cells that cannot be asked here, and why.
CREATE_NOT_ASKED: Dict[Tuple[str, str], str] = {
    ("saml_provider", "saml_service_providers"): "422: acs_urls lists 1-20 " "URLs",
    ("radius_provider", "radius_clients"): "400: address is an IP address, or "
    "a network in CIDR form with no host bits set",
    (
        "ai_agents",
        "invocation_triggers",
    ): "422: A scheduled trigger needs a valid cron expression",
    (
        "billing",
        "cost_summaries",
    ): "405: Cost summaries are written by the roll-up service only",
    (
        "ldap_provider",
        "ldap_service_accounts",
    ): "422: A service account secret is at least 16 characters",
    ("radius_consumer", "radius_servers"): "422: hosts lists 1-8 RADIUS servers",
    (
        "saml_consumer",
        "saml_identity_providers",
    ): "400: IdP metadata is not well-formed XML: syntax error: line 1, column 0",
    (
        "scim_consumer",
        "scim_connections",
    ): "400: Register a connection: POST /v1/scim/connection/register",
    ("x509_consumer", "x509_trust_anchors"): "400: No PEM certificate found",
    ("ecommerce", "store_orders"): "its Create takes no team_id",
    ("ecommerce", "store_products"): "its Create takes no team_id",
    ("ecommerce", "store_returns"): "its Create takes no team_id",
    ("ai_memories", "memories"): "its Create names an agent, not in this app",
    ("quota", "quotas"): "it has no manager",
}


def _server_written(world: Any, table: str) -> str:
    """A record ROOT writes about the creator: its user is the creator, and
    the records it hangs under are the creator's."""
    factory = world.factory
    db_cls = factory.classes()[table]
    creator, team = world.ids["creator"], world.team
    values: Dict[str, Any] = factory.parent_placement(table, world.ids["root"], team)
    if "user_id" in db_cls.__table__.columns:
        values["user_id"] = creator
    if inherits_access(db_cls):
        for name in db_cls.permission_references:
            parent = referenced_class(db_cls, name)
            if parent is None or f"{name}_id" not in db_cls.__table__.columns:
                continue
            values[f"{name}_id"] = factory.write(
                parent.__tablename__,
                factory.parent_placement(parent.__tablename__, creator, team),
                creator,
                team,
            )
    return str(factory.write(table, values, world.ids["root"], team))


class _Worlds:
    """One extension's app and world at a time: asking for another disposes
    the last (the parameters are ordered by extension)."""

    def __init__(self) -> None:
        self.extension: Optional[str] = None
        self.app: Any = None
        self.world: Any = None
        self.managers: Dict[str, Any] = {}
        self.records: Dict[str, str] = {}

    def get(self, extension: str) -> "_Worlds":
        if extension != self.extension:
            self.close()
            from zephyrex.pydantic2.sqlalchemy import prepare_test_registry
            from zephyrex.testing.apps import _instance

            prepare_test_registry()
            names = list(fixtures.CORE_COMPANION_EXTENSIONS)
            if extension != CORE:
                names.insert(0, extension)
            worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
            self.app = _instance(
                db_prefix=f"test.pmx.{worker}.{extension}",
                extensions=",".join(names),
            )
            self.extension = extension
            self.world = build_world(
                TestClient(self.app), self.app.state.model_registry, HINTS
            )
            self.managers = managers_by_table(self.world)
            self.records = {}
        return self

    def owned(self) -> Dict[str, Any]:
        """The governed tables this extension owns (for core, those of the
        core and its companion extensions)."""
        core_owners = set(fixtures.CORE_COMPANION_EXTENSIONS) | {None}
        found = {}
        for name, db_cls in self.world.factory.classes().items():
            if not governed(db_cls):
                continue
            owner = db_cls.__table__.info.get("extension")
            if (self.extension == CORE and owner in core_owners) or (
                owner == self.extension
            ):
                found[name] = db_cls
        return found

    def record(self, table: str) -> str:
        if table not in self.records:
            assert self.extension is not None
            declared = EXPECTED[self.extension][table]
            if declared is SYSTEM_CONFIG:
                # Written by ROOT or SYSTEM, as it is in use.
                self.records[table] = authored_record(self.world, table, "root")
            elif declared is SERVER_WRITTEN:
                self.records[table] = _server_written(self.world, table)
            else:
                self.records[table] = fresh_record(self.world, table)
        return self.records[table]

    def close(self) -> None:
        if self.app is not None:
            fixtures.dispose_test_app(self.app)
        self.app = self.world = self.extension = None
        # They hold the app: kept, it would live on beside the next one.
        self.managers = {}
        self.records = {}


@pytest.fixture(scope="module")
def worlds() -> Iterator[_Worlds]:
    held = _Worlds()
    yield held
    held.close()


@pytest.fixture(scope="module")
def extension(request) -> str:
    """The extension a cell asks. Module-scoped and indirect, so pytest runs
    each extension's cells together (one boot each), and grouped per
    extension under ``--dist loadgroup`` so the extensions spread across
    workers."""
    return str(request.param)


def _mark(key: Tuple[str, ...]) -> List[Any]:
    marks: List[Any] = [pytest.mark.xdist_group(name=f"pmx-{key[0]}")]
    reason = FINDINGS.get(key)
    if reason:
        marks.append(pytest.mark.xfail(strict=True, reason=reason))
    return marks


def _extension_cells(extensions: Tuple[str, ...]) -> List[Any]:
    return [pytest.param(e, id=e, marks=_mark((e,))) for e in extensions]


@pytest.mark.parametrize("extension", _extension_cells(EXTENSIONS), indirect=True)
def test_every_owned_table_is_declared(worlds, extension):
    held = worlds.get(extension)
    owned = held.owned()
    declared = EXPECTED.get(extension, {})
    missing = sorted(set(owned) - set(declared))
    extra = sorted(set(declared) - set(owned))
    assert not missing and not extra, (
        f"{extension} undeclared: "
        + "; ".join(
            f"{t} ({shape(owned[t])}; manager: "
            f"{'yes' if t in held.managers else 'no'})"
            for t in missing
        )
        + f" | declared but not owned: {extra}"
    )


# Tables that name a team or a user and declare no permission_references,
# so check_access_to_all_referenced_entities answers True at create without
# looking at either (SF Domain, from the portal fix): the static form of the
# CREATE finding. Listed from sf-tests-34 (2026-12-08) for review with
# Zephyrex Server; a new one fails until it is listed.
UNCHECKED_AT_CREATE: Dict[str, Tuple[str, ...]] = {
    "agreements": ("agreement_parties",),
    "ai_agents": (
        "agents",
        "projects",
        "team_extensions",
        "user_extensions",
    ),
    "ai_chains": (
        "chain_webhooks",
        "chains",
    ),
    "ai_memories": ("memories",),
    "ai_prompts": ("prompts",),
    "ai_tuning": ("tuning_jobs",),
    "auth_api_keys": ("a_p_i_keys",),
    "auth_email_verification": ("email_verification_tokens",),
    "auth_magic_link": ("auth_magic_link_tokens",),
    "auth_marketplace": (
        "team_payment_portals",
        "user_payment_portals",
    ),
    "auth_mfa": ("multifactor_methods",),
    "auth_notifications": (
        "notifications",
        "user_notifications",
    ),
    "auth_privacy": ("data_residency_preferences",),
    "book": ("books",),
    "conversations": (
        "conversation_shares",
        "conversations",
    ),
    "core": (
        "access_denials",
        "failed_login_attempts",
        "invitations",
        "invitees",
        "metadata",
        "permissions",
        "provider_instances",
        "roles",
        "rotations",
        "sessions",
        "user_credentials",
        "user_recovery_questions",
        "user_teams",
    ),
    "ecommerce": (
        "store_orders",
        "store_products",
        "store_returns",
    ),
    "entitlements": (
        "entitlement_purchases",
        "entitlement_seats",
    ),
    "forward_auth_consumer": ("forward_auth_identities",),
    "gatherings": (
        "gathering_bookings",
        "gathering_invitations",
        "gathering_proposals",
    ),
    "health": (
        "health_activities",
        "health_check_ins",
        "health_meals",
        "health_sleeps",
        "health_weights",
    ),
    "kerberos_consumer": ("kerberos_principals",),
    "ldap_consumer": ("ldap_identities",),
    "local_ai": ("model_downloads",),
    "meta_logging": (
        "audit_logs",
        "system_logs",
    ),
    "oauth_consumer": ("o_auth_identities",),
    "oauth_provider": (
        "oauth_authorization_codes",
        "oauth_authorization_requests",
        "oauth_clients",
        "oauth_grants",
        "oauth_tokens",
    ),
    "payment": (
        "payment_subscriptions",
        "payments",
    ),
    "privacy": (
        "privacy_legal_holds",
        "privacy_pending_erasures",
    ),
    "proxy_auth_consumer": ("user_proxy_auth_links",),
    "quota": ("quotas",),
    "radius_provider": ("radius_team_policies",),
    "rota": ("rota_nights",),
    "saml_consumer": ("saml_identities",),
    "social": ("social_publications",),
    "webauthn_consumer": (
        "web_authn_ceremonies",
        "web_authn_credentials",
    ),
    "webhooks": ("webhook_subscriptions",),
    "x509_consumer": ("user_x509_links",),
    "x509_provider": ("x509_issued_certificates",),
}


@pytest.mark.parametrize(
    "extension", _extension_cells((CORE,) + EXTENSIONS), indirect=True
)
def test_every_create_names_a_checked_owner(worlds, extension):
    held = worlds.get(extension)
    unchecked = sorted(
        name
        for name, db_cls in held.owned().items()
        if {"team_id", "user_id"} & set(db_cls.__table__.columns.keys())
        and not getattr(db_cls, "permission_references", None)
    )
    assert unchecked == sorted(
        UNCHECKED_AT_CREATE.get(extension, ())
    ), f"{extension}: team_id or user_id with no permission_references: " + "; ".join(
        f"{t} ({shape(held.owned()[t])})" for t in unchecked
    )


def _level_cells() -> List[Any]:
    cells = []
    for extension in EXTENSIONS:
        for table, declared in sorted(EXPECTED.get(extension, {}).items()):
            for path in ("filter", "check", "manager"):
                for level in LEVELS:
                    if path == "manager" and (
                        level == "SHARE"
                        or (extension, table, level) in MANAGER_NOT_ASKED
                    ):
                        continue
                    key = (extension, table, path, level)
                    cells.append(
                        pytest.param(
                            *key,
                            declared[level],
                            id="-".join(key),
                            marks=_mark(key),
                        )
                    )
    return cells


@pytest.mark.parametrize(
    "extension, table, path, level, want", _level_cells(), indirect=["extension"]
)
def test_level(worlds, extension, table, path, level, want):
    held = worlds.get(extension)
    if path == "manager" and table not in held.managers:
        pytest.skip(f"{table} has no manager")
    if path == "manager" and (extension, table, level) in MANAGER_STRICTER:
        want = MANAGER_STRICTER[(extension, table, level)][0]
    got = granted_set(
        held.world, held.managers, table, lambda: held.record(table), path, level
    )
    why = {
        actor: held.world.refusals[(table, level, actor)]
        for actor in sorted(want - got)
        if (table, level, actor) in held.world.refusals
    }
    assert got == want, (
        f"{level} on {table} via {path}: granted {sorted(got)}, "
        f"declared {sorted(want)}; extra {sorted(got - want)}, "
        f"missing {sorted(want - got)}" + (f"; refused with {why}" if why else "")
    )


def _create_cells() -> List[Any]:
    cells = []
    for extension in EXTENSIONS:
        for table, declared in sorted(EXPECTED.get(extension, {}).items()):
            if "CREATE" not in declared or (extension, table) in CREATE_NOT_ASKED:
                continue
            key = (extension, table, "manager", "CREATE")
            cells.append(
                pytest.param(
                    extension,
                    table,
                    declared["CREATE"],
                    id="-".join(key),
                    marks=_mark(key),
                )
            )
    return cells


@pytest.mark.parametrize(
    "extension, table, want", _create_cells(), indirect=["extension"]
)
def test_create(worlds, extension, table, want):
    """The payment-portal hole: creating a record in a team one may not
    create in; for system configuration, creating one at all (finding 10
    if a user can)."""
    held = worlds.get(extension)
    manager = held.managers[table]
    if (extension, table, "CREATE") in MANAGER_STRICTER:
        want = MANAGER_STRICTER[(extension, table, "CREATE")][0]
    got = frozenset(
        actor
        for actor in ACTORS
        if ask_create(
            held.world,
            manager,
            actor,
            in_team=EXPECTED[extension][table] is not SYSTEM_CONFIG,
        )
        != REFUSED
    )
    assert (
        got == want
    ), f"CREATE in T on {table}: granted {sorted(got)}, declared {sorted(want)}"


def _departed_cells() -> List[Any]:
    cells = []
    for extension in EXTENSIONS:
        for table in sorted(EXPECTED.get(extension, {})):
            for path in ("filter", "check"):
                for level in LEVELS:
                    key = (extension, table, f"departed_{path}", level)
                    cells.append(
                        pytest.param(
                            extension,
                            table,
                            path,
                            level,
                            id="-".join(key),
                            marks=_mark(key),
                        )
                    )
    return cells


@pytest.mark.parametrize(
    "extension, table, path, level", _departed_cells(), indirect=["extension"]
)
def test_a_departed_author_keeps_nothing(worlds, extension, table, path, level):
    """Finding 9 (Zephyrex Server, 2026-12-08): on a team record, its owner
    and creator grants need a live membership of the team."""
    held = worlds.get(extension)
    db_cls = held.world.factory.classes()[table]
    if not team_scoped(db_cls):
        pytest.skip(f"{table} is in no team")
    record = authored_record(held.world, table, "departed")
    got = ask(held.world, held.managers, table, lambda: record, path, level, "departed")
    assert got == REFUSED, f"the departed author: {got} {level} on {table} via {path}"


# The team-key routes beside generic CRUD (SF Identity, 1e978b05): a key with
# a team_id is a team admin's to issue, rotate and revoke; a key held by a
# user is theirs alone, which they may still revoke after losing admin; ROOT
# may do all of it.
TEAM_KEY_ROUTES: Dict[str, frozenset] = {
    "issue_for_team": frozenset({"admin", "root"}),
    "issue_for_self_on_team": frozenset({"admin", "root"}),
    "rotate_team_key": frozenset({"admin", "root"}),
    "revoke_team_key": frozenset({"admin", "root"}),
    # A key with a user_id is that user's (ROOT aside): its plain-member
    # holder may revoke it but not rotate it, and a team admin may revoke a
    # member's key on the team but not rotate it (SF Identity, 6b8c4ade).
    "rotate_held_team_key": frozenset({"root"}),
    "revoke_held_team_key": frozenset({"admin", "creator", "root"}),
}


def _team_key_answer(held: "_Worlds", action: str, actor: str) -> str:
    from fastapi import HTTPException

    from zephyrex.extensions.auth_api_keys.BLL_Auth_APIKeys import APIKeyManager
    from zephyrex.lib.Environment import env

    world = held.world

    def manager(who: str) -> Any:
        return APIKeyManager(
            requester_id=world.ids[who], model_registry=world.model_registry
        )

    team = world.team
    # A fresh key per question, so a revoke never answers the next one. A
    # held key is the creator's own on T (minted while they were an admin;
    # here ROOT mints it for them).
    if action in ("rotate_team_key", "revoke_team_key"):
        key = manager("admin").issue_key(name="pmx team key", team_id=team).id
    elif action in ("rotate_held_team_key", "revoke_held_team_key"):
        key = (
            APIKeyManager(
                requester_id=env("ROOT_ID"), model_registry=world.model_registry
            )
            .issue_key(name="pmx held key", user_id=world.ids["creator"], team_id=team)
            .id
        )
    try:
        if action == "issue_for_team":
            manager(actor).issue_key(name="pmx", team_id=team)
        elif action == "issue_for_self_on_team":
            manager(actor).issue_key(name="pmx", user_id=world.ids[actor], team_id=team)
        elif action.startswith("rotate"):
            manager(actor).rotate_key(key)
        else:
            manager(actor).revoke_key(key)
    except HTTPException as refused:
        if refused.status_code in (403, 404):
            return REFUSED
        raise AssertionError(
            f"{action} answered {refused.status_code}: {refused.detail}"
        )
    return GRANTED


@pytest.mark.parametrize(
    "extension", _extension_cells(("auth_api_keys",)), indirect=True
)
@pytest.mark.parametrize("action", sorted(TEAM_KEY_ROUTES))
def test_team_key_routes(worlds, extension, action):
    held = worlds.get(extension)
    got = frozenset(
        actor for actor in ACTORS if _team_key_answer(held, action, actor) != REFUSED
    )
    want = TEAM_KEY_ROUTES[action]
    assert got == want, f"{action}: granted {sorted(got)}, declared {sorted(want)}"
