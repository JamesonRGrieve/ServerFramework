# SPDX-License-Identifier: AGPL-3.0-or-later
"""Nothing synchronous touches the database on the event loop, in the
identity and access extensions (framework rule since f2a4d453).

The framework runs a plain ``def`` custom route on its threadpool and awaits
an ``async def`` one on the loop. So a custom route is a coroutine only when
it awaits real I/O (an upstream, a directory, a stream), and then every
synchronous manager or database call in it goes through
``lib.OffLoop.call_off_loop``. Each coroutine route here is listed: as
reviewed (it does so), or as pending (it still has to). A new coroutine
route fails this test until it is reviewed. A pending route that is fixed
fails it too, until it is moved from PENDING to REVIEWED (or dropped, once
it is a plain ``def``), so the pending list only shrinks.

Abilities are coroutines by convention, since their callers await them. One
whose body only calls synchronous managers is a plain ``def`` under
``@off_loop``; an ``async def`` ability is listed the same way.
"""

import ast
from pathlib import Path
from typing import FrozenSet, Iterator

EXTENSIONS = Path(__file__).resolve().parent
SECTION = (
    "acl_rbac",
    "auth_*",
    "entitlements",
    "federation",
    "secret_vault",
    "forward_auth_*",
    "kerberos_*",
    "ldap_*",
    "oauth_*",
    "proxy_auth_*",
    "radius_*",
    "saml_*",
    "scim_*",
    "webauthn_*",
    "x509_*",
)

# Coroutine routes that await real I/O and run every synchronous call off
# the loop.
REVIEWED: FrozenSet[str] = frozenset(
    {
        "proxy_auth_provider ProxyAuthManager.get_route",
        "proxy_auth_provider ProxyAuthManager.delete_route",
    }
)

# Coroutine routes still to fix: plain ``def`` when they await nothing,
# else their synchronous calls through ``call_off_loop``.
PENDING: FrozenSet[str] = frozenset(
    {
        "auth_api_keys APIKeyManager.issue_route",
        "auth_api_keys APIKeyManager.validate_route",
        "auth_api_keys APIKeyManager.rotate_route",
        "entitlements EntitlementSeatManager.purchase_route",
        "forward_auth_consumer ForwardAuthIdentityManager.login_route",
        "kerberos_consumer KerberosPrincipalManager.negotiate_route",
        "ldap_consumer LdapDirectoryManager.check_route",
        "ldap_consumer LdapDirectoryManager.lookup_route",
        "ldap_consumer LdapLoginManager.login_route",
        "oauth_consumer OAuthConsumerManager.authorize_route",
        "oauth_consumer OAuthConsumerManager.callback_route",
        "oauth_consumer OAuthConsumerManager.link_authorize_route",
        "oauth_consumer OAuthConsumerManager.link_callback_route",
        "saml_consumer SamlIdentityProviderManager.sp_metadata_route",
        "saml_consumer SamlIdentityProviderManager.login_route",
        "saml_consumer SamlIdentityProviderManager.acs_route",
        "saml_consumer SamlIdentityProviderManager.import_route",
        "saml_consumer SamlIdentityProviderManager.refresh_route",
        "saml_provider SamlIdPEndpointsManager.metadata_route",
        "saml_provider SamlIdPEndpointsManager.sso_redirect_route",
        "saml_provider SamlIdPEndpointsManager.sso_post_route",
        "saml_provider SamlIdPEndpointsManager.continue_route",
        "scim_provider ScimLinkManager.reconcile_route",
        "x509_consumer UserX509LinkManager.login_route",
        "x509_provider X509AuthorityManager.generate_route",
    }
)


# Ability coroutines that await real I/O and run every synchronous call off
# the loop.
REVIEWED_ABILITIES: FrozenSet[str] = frozenset()

# Ability coroutines still to fix.
PENDING_ABILITIES: FrozenSet[str] = frozenset(
    {
        "ldap_consumer EXT_LDAPConsumer.check_ldap_directory",
        "ldap_consumer EXT_LDAPConsumer.find_ldap_account",
        "oauth_consumer EXT_OAuthConsumer.oauth_access_token",
        "saml_provider EXT_SAMLProvider.saml_idp_metadata",
        "scim_provider EXT_SCIMProvider.push_scim_target",
        "scim_provider EXT_SCIMProvider.reconcile_scim_target",
    }
)


def _sources() -> Iterator[Path]:
    for pattern in SECTION:
        for folder in sorted(EXTENSIONS.glob(pattern)):
            for path in sorted(folder.glob("*.py")):
                if not path.name.endswith("_test.py") and path.name != "conftest.py":
                    yield path


def _decorator_name(decorator: ast.expr) -> str:
    target = decorator.func if isinstance(decorator, ast.Call) else decorator
    name = target.attr if isinstance(target, ast.Attribute) else target
    return str(getattr(name, "id", name))


def _coroutines(decorated_by: str) -> FrozenSet[str]:
    """``"<extension> <Class>.<method>"`` for every ``async def`` in the
    section decorated by ``decorated_by``."""
    found = set()
    for path in _sources():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for cls in (n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)):
            for method in cls.body:
                if isinstance(method, ast.AsyncFunctionDef) and any(
                    _decorator_name(d) == decorated_by for d in method.decorator_list
                ):
                    found.add(f"{path.parent.name} {cls.name}.{method.name}")
    return frozenset(found)


def coroutine_routes() -> FrozenSet[str]:
    return _coroutines("custom_route")


def coroutine_abilities() -> FrozenSet[str]:
    return _coroutines("ability")


def test_the_scan_sees_the_section():
    """The scan finds the reviewed coroutine routes, so an empty result
    can't pass for a clean section."""
    assert REVIEWED <= coroutine_routes()


def test_every_coroutine_route_is_reviewed_or_pending():
    unlisted = coroutine_routes() - REVIEWED - PENDING
    assert not unlisted, (
        "a coroutine custom route runs on the event loop: make it a plain "
        "def, or run its synchronous calls through call_off_loop and list "
        f"it in REVIEWED: {sorted(unlisted)}"
    )


def test_a_route_no_longer_a_coroutine_leaves_the_lists():
    stale = (REVIEWED | PENDING) - coroutine_routes()
    assert not stale, f"no longer coroutine routes; drop them: {sorted(stale)}"


def test_reviewed_and_pending_do_not_overlap():
    assert not REVIEWED & PENDING


def test_every_coroutine_ability_is_reviewed_or_pending():
    unlisted = coroutine_abilities() - REVIEWED_ABILITIES - PENDING_ABILITIES
    assert not unlisted, (
        "an ability coroutine whose body only calls synchronous managers "
        "holds the event loop: write it as a plain def under @off_loop, or "
        f"list it in REVIEWED_ABILITIES: {sorted(unlisted)}"
    )


def test_an_ability_no_longer_a_coroutine_leaves_the_lists():
    stale = (REVIEWED_ABILITIES | PENDING_ABILITIES) - coroutine_abilities()
    assert not stale, f"no longer ability coroutines; drop them: {sorted(stale)}"


def test_the_ability_scan_sees_the_section():
    assert PENDING_ABILITIES <= coroutine_abilities()
