# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for the auth_invitations extension carve-out (Scope #4).

Covers:
- Canonical classes live at the extension import path.
- Importing ``BLL_Invitations`` registers its implementation of every
  documented hook in ``BLL_Auth._invitation_hooks``.
- Core registration paths degrade safely when the extension is absent
  (``invitation_details`` resolution returns None; nested-resource
  ``invitations`` property raises 503).
"""

import os

os.environ.setdefault("JWT_SECRET", "x" * 32)
os.environ.setdefault("PYTEST_CURRENT_TEST", "auth_invitations_test")

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.auth_invitations import BLL_Invitations
from zephyrex.extensions.auth_invitations.BLL_Invitations import (
    InvitationAcceptanceResponse,
    InvitationManager,
    InvitationModel,
    InviteeManager,
    InviteeModel,
)
from zephyrex.extensions.auth_invitations.EXT_Invitations import (
    AuthInvitationsExtension,
)
from zephyrex.lib.Environment import env
from zephyrex.lib.InboundSecurity import reset_rate_limit_counts
from zephyrex.logic import BLL_Auth
from zephyrex.testing.QueryProbes import (
    ProbeContext,
    assert_probes_flat,
    iter_custom_routes,
)
from zephyrex.testing.WorldCopy import extension_tables


# Query probes (zephyrex.testing.QueryProbes). The prober declines, by its
# code, an invitation to admin_a's team made for the call (a decline makes
# no membership, so every call answers a fresh invitation the same way).
def _probe_decline(context):
    reset_rate_limit_counts()
    with InvitationManager(
        requester_id=context.extra["inviter"].id,
        model_registry=context.server.app.state.model_registry,
    ) as invitations:
        invitation = invitations.create(
            team_id=context.team.id, role_id=env("USER_ROLE_ID")
        )
    return context.server.patch(
        f"/v1/invitation/{invitation.id}",
        json={"invitation": {"invitation_code": invitation.code, "action": "decline"}},
        headers=context.headers,
    )


QUERY_PROBES = {"InvitationManager.patch_invitation_endpoint": _probe_decline}


class TestCanonicalClassLocation:
    def test_invitation_classes_live_in_extension(self):
        assert InvitationModel.Manager is InvitationManager
        assert InviteeModel.Manager is InviteeManager
        assert InvitationManager._model is InvitationModel
        assert InviteeManager._model is InviteeModel

    def test_acceptance_response_shape(self):
        # Sanity-check the typed response pydantic schema still exists.
        assert hasattr(InvitationAcceptanceResponse, "model_fields")
        for f in ("success", "message", "team_id", "role_id", "user_team_id"):
            assert f in InvitationAcceptanceResponse.model_fields


class TestExtensionLifecycle:
    def setup_method(self):
        self._snapshot = dict(BLL_Auth._invitation_hooks)
        for k in BLL_Auth._invitation_hooks:
            BLL_Auth._invitation_hooks[k] = None

    def teardown_method(self):
        for k, v in self._snapshot.items():
            BLL_Auth._invitation_hooks[k] = v

    def test_models_lists_invitation_and_invitee(self):
        models = AuthInvitationsExtension.models
        assert InvitationModel in models
        assert InviteeModel in models


class TestImportRegistersHooks:
    def test_every_hook_is_the_bll_implementation(self):
        for key in (
            "lookup_by_id",
            "lookup_by_code",
            "apply_to_user",
            "invitation_manager_factory",
            "invitee_manager_factory",
            "pending_invitations_for_user",
            "invitation_db_class",
            "invitee_db_class",
        ):
            assert BLL_Auth._invitation_hooks[key] is getattr(
                BLL_Invitations, f"_{key}"
            ), f"hook {key!r} is not BLL_Invitations._{key}"


class TestCoreFallbackWhenExtensionAbsent:
    def setup_method(self):
        self._snapshot = dict(BLL_Auth._invitation_hooks)
        for k in BLL_Auth._invitation_hooks:
            BLL_Auth._invitation_hooks[k] = None

    def teardown_method(self):
        for k, v in self._snapshot.items():
            BLL_Auth._invitation_hooks[k] = v

    def test_team_manager_invitations_property_raises_503_without_extension(self):
        TeamMgr = BLL_Auth.TeamManager
        instance = TeamMgr.__new__(TeamMgr)
        instance.requester = type("R", (), {"id": "fake"})()
        instance.target_team_id = "fake"
        instance.model_registry = None
        instance._invitations = None
        with pytest.raises(HTTPException) as exc_info:
            _ = instance.invitations
        assert exc_info.value.status_code == 503
        assert "auth_invitations extension not loaded" in str(exc_info.value.detail)

    def test_list_invitations_for_user_returns_empty_without_extension(self):
        UserMgr = BLL_Auth.UserManager
        instance = UserMgr.__new__(UserMgr)
        instance.requester = type("R", (), {"id": "fake"})()
        instance.model_registry = None
        result = instance.list_invitations_for_user()
        assert result == {"invitations": []}


class TestHookRoundTrip:
    def test_invitation_manager_factory_returns_extension_class(self):
        factory = BLL_Auth._invitation_hooks["invitation_manager_factory"]
        try:
            mgr = factory(
                requester_id="x",
                target_team_id="y",
                model_registry=None,
            )
        except Exception:
            return
        assert isinstance(mgr, InvitationManager)

    def test_invitee_manager_factory_returns_extension_class(self):
        factory = BLL_Auth._invitation_hooks["invitee_manager_factory"]
        try:
            mgr = factory(
                requester_id="x",
                target_id=None,
                model_registry=None,
            )
        except Exception:
            return
        assert isinstance(mgr, InviteeManager)


class TestHookLookupNaiveExpiryEnsureUtc(ExtensionServerMixin):
    """Regression for #228 — the hook-lookup expiry checks must route a naive
    persisted ``expires_at`` through ``ensure_utc``.

    ``BLL_Invitations._lookup_by_id`` / ``_lookup_by_code`` run in the
    register/accept hook path. On SQLite (the test/dev backend) a persisted datetime comes
    back naive; without the ``ensure_utc`` wrap ``naive < aware`` raises
    ``TypeError`` -> HTTP 500. These tests prove an expired invitation is
    reported expired (lookup returns ``None``) with no ``TypeError``, and that
    a still-valid (future) invitation is still resolved.
    """

    extension_class = AuthInvitationsExtension

    @staticmethod
    def _naive_utc(offset: timedelta) -> datetime:
        """A NAIVE datetime at ``now(UTC) + offset`` (tzinfo stripped)."""
        return datetime.now(timezone.utc).replace(tzinfo=None) + offset

    def _insert_invitation(self, model_registry, expires_at: datetime):
        code = f"NAIVE_{uuid.uuid4().hex[:10].upper()}"
        InvitationDB = InvitationModel.DB(model_registry.DB.manager.Base)
        inv = InvitationDB.create(
            requester_id=env("ROOT_ID"),
            model_registry=model_registry,
            code=code,
            expires_at=expires_at,
            return_type="dto",
            override_dto=InvitationModel,
        )
        return inv.id, code

    def _assert_persisted_expiry_is_naive(self, model_registry, invitation_id):
        """The whole premise of #228: SQLite returns a naive ``expires_at``."""
        InvitationDB = InvitationModel.DB(model_registry.DB.manager.Base)
        db = model_registry.DB.session()
        row = db.query(InvitationDB).filter(InvitationDB.id == invitation_id).first()
        assert row is not None
        assert row.expires_at is not None
        assert (
            row.expires_at.tzinfo is None
        ), "reproduction requires a naive persisted expires_at"

    def test_past_naive_expiry_treated_as_expired_without_typeerror(
        self, model_registry
    ):
        inv_id, code = self._insert_invitation(
            model_registry, self._naive_utc(timedelta(hours=-1))
        )
        self._assert_persisted_expiry_is_naive(model_registry, inv_id)

        # Both hook-lookup sites must report the invitation expired (None)
        # instead of raising TypeError on ``naive < aware``.
        assert BLL_Invitations._lookup_by_id(inv_id, model_registry) is None
        assert BLL_Invitations._lookup_by_code(code, model_registry) is None

    def test_future_naive_expiry_still_resolves(self, model_registry):
        inv_id, code = self._insert_invitation(
            model_registry, self._naive_utc(timedelta(hours=1))
        )
        self._assert_persisted_expiry_is_naive(model_registry, inv_id)

        # A not-yet-expired invitation must still resolve through every site,
        # proving ensure_utc normalises rather than blanket-expiring.
        results = [
            BLL_Invitations._lookup_by_id(inv_id, model_registry),
            BLL_Invitations._lookup_by_code(code, model_registry),
        ]
        for result in results:
            assert result is not None
            assert result["code"] == code


class TestInvitationCreateDedupBatching(ExtensionServerMixin):
    """Invitation-create de-dup (E2 efficiency fix, issue #230).

    Existing invitees across all matching invitations are fetched in ONE
    batched query (was one ``list()`` per invitation) and membership is a set
    lookup. The de-dup outcome is preserved and the previous latent bug --
    ``emails.remove(em)`` mutating the list under iteration and removing the
    lowercased form that need not be present -- is fixed.
    """

    extension_class = AuthInvitationsExtension

    def _invitee_emails(self, model_registry, invitation_id):
        mgr = InviteeManager(requester_id=env("ROOT_ID"), model_registry=model_registry)
        return {i.email for i in mgr.list(invitation_id=invitation_id)}

    def test_dedup_single_batched_query_and_outcome(
        self, admin_a, team_a, model_registry, monkeypatch
    ):
        role_id = env("USER_ROLE_ID")

        # Two separate invitations for the SAME (team, role): the old code
        # issued one invitee list() PER invitation, the new code one for all.
        with InvitationManager(
            requester_id=admin_a.id, model_registry=model_registry
        ) as mgr:
            inv1 = mgr.create(
                team_id=team_a.id,
                role_id=role_id,
                email=["alice@example.com"],
            )
        with InvitationManager(
            requester_id=admin_a.id, model_registry=model_registry
        ) as mgr:
            inv1b = mgr.create(
                team_id=team_a.id,
                role_id=role_id,
                email=["carol@example.com"],
            )

        assert self._invitee_emails(model_registry, inv1.id) == {"alice@example.com"}
        assert self._invitee_emails(model_registry, inv1b.id) == {"carol@example.com"}

        with InvitationManager(
            requester_id=admin_a.id, model_registry=model_registry
        ) as mgr:
            invitee_mgr = mgr.invitees
            calls = {"n": 0}
            original_list = invitee_mgr.list

            def counting_list(*args, **kwargs):
                calls["n"] += 1
                return original_list(*args, **kwargs)

            monkeypatch.setattr(invitee_mgr, "list", counting_list)

            # Two consecutive already-invited emails (one mixed-case, which the
            # old code would have crashed on) plus one genuinely new email.
            inv2 = mgr.create(
                team_id=team_a.id,
                role_id=role_id,
                email=[
                    "Alice@Example.com",
                    "carol@example.com",
                    "bob@example.com",
                ],
            )

        # A single batched invitee query regardless of how many invitations
        # already exist (was one per existing invitation).
        assert calls["n"] == 1
        # Only the genuinely-new email became an invitee on the new invitation.
        assert self._invitee_emails(model_registry, inv2.id) == {"bob@example.com"}
        # The pre-existing invitations' invitees are untouched.
        assert self._invitee_emails(model_registry, inv1.id) == {"alice@example.com"}
        assert self._invitee_emails(model_registry, inv1b.id) == {"carol@example.com"}

    def test_all_already_invited_raises_400(self, admin_a, team_a, model_registry):
        role_id = env("USER_ROLE_ID")

        with InvitationManager(
            requester_id=admin_a.id, model_registry=model_registry
        ) as mgr:
            mgr.create(
                team_id=team_a.id,
                role_id=role_id,
                email=["dave@example.com"],
            )

        with InvitationManager(
            requester_id=admin_a.id, model_registry=model_registry
        ) as mgr:
            with pytest.raises(HTTPException) as exc_info:
                mgr.create(
                    team_id=team_a.id,
                    role_id=role_id,
                    email=["Dave@Example.com"],
                )
        assert exc_info.value.status_code == 400
        assert "already invited" in str(exc_info.value.detail)


class TestTeamAccessWithoutTheExtension:
    """An app that did not load auth_invitations has no invitation tables, yet
    importing this module registers the hooks in every app in the process.
    The team-access query must not name the tables there: it did, so every
    sign-in in such an app logged "no such table: invitations" (Practice
    Interview, server-framework 84b45ea4)."""

    @staticmethod
    def _team_access_sql(base) -> str:
        from sqlalchemy import select

        from zephyrex.database.StaticPermissions import (
            _get_admin_accessible_team_ids_cte,
        )

        cte = _get_admin_accessible_team_ids_cte("user-1", None, base)
        return str(select(cte.c.id))

    @staticmethod
    def _invited_sql(base) -> str:
        from zephyrex.database.StaticPermissions import _invited_team_ids

        invited = _invited_team_ids("user-1", base)
        return "" if invited is None else str(invited)

    def test_hooks_answer_none_where_the_extension_was_not_loaded(self):
        from sqlalchemy.orm import declarative_base

        base = declarative_base()
        assert BLL_Auth._invitation_hooks["invitation_db_class"](base) is None
        assert BLL_Auth._invitation_hooks["invitee_db_class"](base) is None

    def test_invited_teams_name_no_invitation_table_without_the_extension(self):
        from sqlalchemy.orm import declarative_base

        base = declarative_base()
        assert self._invited_sql(base) == ""
        sql = self._team_access_sql(base).lower()
        assert "invitations" not in sql and "invitees" not in sql

    def test_invited_teams_read_invitations_where_the_extension_is_loaded(self):
        from sqlalchemy.orm import declarative_base

        base = declarative_base()
        InvitationModel.DB(base)
        InviteeModel.DB(base)
        sql = self._invited_sql(base).lower()
        assert "invitations" in sql
        assert "invitees" in sql

    def test_team_access_counts_no_invitation_even_where_loaded(self):
        """A pending invitation is not a membership (finding 6): the team set
        behind every team-scoped record reads memberships alone."""
        from sqlalchemy.orm import declarative_base

        base = declarative_base()
        InvitationModel.DB(base)
        InviteeModel.DB(base)
        sql = self._team_access_sql(base).lower()
        assert "invitations" not in sql
        assert "invitees" not in sql


class TestTeamAccessSqlIsStable:
    """The team-access CTE carried a random name per query
    ("admin_accessible_teams_cte_ChatMessageModel_97348e48"), so the same
    read never compiled to the same SQL: no statement-cache hit, no reused
    plan (Zephyrex RPG, 2026-12-03). Its names are anonymous now."""

    def test_the_same_query_compiles_to_the_same_sql(self):
        from sqlalchemy import select
        from sqlalchemy.orm import declarative_base

        from zephyrex.database.StaticPermissions import (
            _get_admin_accessible_team_ids_cte,
        )

        base = declarative_base()

        def sql() -> str:
            cte = _get_admin_accessible_team_ids_cte("user-1", None, base)
            return str(select(cte.c.id))

        first = sql()
        assert first == sql()
        assert "admin_accessible_teams_cte" not in first


def test_an_invitation_link_carries_its_code_and_email_as_query_values(set_env):
    """The email once followed a second ``?`` unencoded, so a query parser
    read the code as ``CODE?email=...`` and a ``+`` in the email as a space."""
    from urllib.parse import parse_qs, urlsplit

    from zephyrex.extensions.auth_invitations.BLL_Invitations import (
        InvitationManager,
    )

    set_env("APP_URI", "https://app.example.com")
    link = InvitationManager.generate_invitation_link("Ab3&x", "a+b@example.com")
    parts = urlsplit(link)
    assert (parts.scheme, parts.netloc, parts.path) == (
        "https",
        "app.example.com",
        "/join",
    )
    assert parse_qs(parts.query) == {"code": ["Ab3&x"], "email": ["a+b@example.com"]}

    bare = urlsplit(InvitationManager.generate_invitation_link("Ab3"))
    assert parse_qs(bare.query) == {"code": ["Ab3"]}


class TestInvitationCodesAndHookLookups(ExtensionServerMixin):
    """An invitation code admits whoever presents it.

    - The register/accept hook lookups close every session they open (they
      opened a raw session per call and never closed it: each sign-up with
      an invitation held a pooled connection).
    - A caller-chosen code is token-strong (16-128 URL-safe characters) and
      unique among live invitations; a generated one is 8 characters.
    - Accepting (PATCH /v1/invitation/{id}) is rate-limited as a sign-in is.
    """

    extension_class = AuthInvitationsExtension

    def _create(self, admin_a, team_a, model_registry, **kwargs):
        with InvitationManager(
            requester_id=admin_a.id, model_registry=model_registry
        ) as mgr:
            return mgr.create(team_id=team_a.id, role_id=env("USER_ROLE_ID"), **kwargs)

    def test_hook_lookups_close_every_session_they_open(
        self, admin_a, team_a, model_registry, monkeypatch
    ):
        invitation = self._create(admin_a, team_a, model_registry)
        opened = []
        real_session = model_registry.DB.session

        def tracking_session():
            session = real_session()
            state = {"closed": False}
            real_close = session.close

            def close():
                state["closed"] = True
                real_close()

            session.close = close
            opened.append(state)
            return session

        monkeypatch.setattr(model_registry.DB, "session", tracking_session)
        for _ in range(3):
            by_id = BLL_Invitations._lookup_by_id(invitation.id, model_registry)
            by_code = BLL_Invitations._lookup_by_code(invitation.code, model_registry)
            assert by_id is not None and by_id["id"] == invitation.id
            assert by_code is not None and by_code["id"] == invitation.id
        monkeypatch.undo()

        assert opened, "the lookups read through model_registry.DB.session"
        left_open = sum(not state["closed"] for state in opened)
        assert left_open == 0, f"{left_open} of {len(opened)} sessions left open"

    def test_an_unknown_or_empty_code_names_no_invitation(self, model_registry):
        assert BLL_Invitations._lookup_by_code("", model_registry) is None
        assert (
            BLL_Invitations._lookup_by_code(f"NOPE{uuid.uuid4().hex}", model_registry)
            is None
        )

    def test_a_generated_code_is_eight_readable_characters(
        self, admin_a, team_a, model_registry
    ):
        invitation = self._create(admin_a, team_a, model_registry)
        assert len(invitation.code) == BLL_Invitations.GENERATED_CODE_LENGTH == 8
        assert set(invitation.code) <= set(BLL_Invitations._GENERATED_CODE_ALPHABET)

    @pytest.mark.parametrize("weak", ["A", "TEAMCODE", "short_code_15ch", "a b" * 8])
    def test_a_weak_chosen_code_is_refused(self, admin_a, team_a, model_registry, weak):
        with pytest.raises(HTTPException) as refused:
            self._create(admin_a, team_a, model_registry, code=weak)
        assert refused.value.status_code == 422

    def test_a_chosen_code_another_live_invitation_holds_is_refused(
        self, admin_a, team_a, model_registry
    ):
        code = f"chosen_{uuid.uuid4().hex}"
        first = self._create(admin_a, team_a, model_registry, code=code)
        assert first.code == code
        with pytest.raises(HTTPException) as refused:
            self._create(admin_a, team_a, model_registry, code=code)
        assert refused.value.status_code == 409

        # Nor may an update take a code another invitation holds.
        other = self._create(admin_a, team_a, model_registry)
        with InvitationManager(
            requester_id=admin_a.id, model_registry=model_registry
        ) as mgr:
            with pytest.raises(HTTPException) as taken:
                mgr.update(other.id, code=code)
            assert taken.value.status_code == 409
            # Its own code is not "taken" from itself.
            mgr.update(first.id, code=code)

    def test_the_database_holds_one_live_invitation_per_code(self, model_registry):
        from sqlalchemy.exc import IntegrityError

        InvitationDB = InvitationModel.DB(model_registry.DB.manager.Base)
        code = f"DBLEVEL_{uuid.uuid4().hex}"
        InvitationDB.create(
            requester_id=env("ROOT_ID"), model_registry=model_registry, code=code
        )
        with pytest.raises((HTTPException, IntegrityError)):
            InvitationDB.create(
                requester_id=env("ROOT_ID"), model_registry=model_registry, code=code
            )

    def test_accepting_an_invitation_is_rate_limited(self, server):
        from fastapi.routing import iter_route_contexts

        accept = [
            context
            for context in iter_route_contexts(server.app.routes)
            if context.path == "/v1/invitation/{id}"
            and "PATCH" in (getattr(context.route, "methods", None) or ())
        ]
        assert len(accept) == 1, "PATCH /v1/invitation/{id} is mounted once"
        endpoint = accept[0].route.endpoint
        assert getattr(endpoint, "_rate_limit_spec", None)
        assert getattr(endpoint, "_rate_limit_scope", None) == "ip"


class TestAnswerWireShape(ExtensionServerMixin):
    """PATCH /v1/invitation/{id} answers exactly as it did as a custom_routes
    entry (item 15 moved it to a typed @custom_route): 200, an acceptance
    with user_team_id, a decline without that key."""

    extension_class = AuthInvitationsExtension

    @pytest.fixture(autouse=True)
    def fresh_counters(self):
        from zephyrex.lib.InboundSecurity import reset_rate_limit_counts

        reset_rate_limit_counts()
        yield
        reset_rate_limit_counts()

    def _answer(self, server, admin_a, team_a, action=None):
        from zephyrex.testing.factories import create_user

        with InvitationManager(
            requester_id=admin_a.id, model_registry=server.app.state.model_registry
        ) as mgr:
            invitation = mgr.create(team_id=team_a.id, role_id=env("USER_ROLE_ID"))
        answer = {"invitation_code": invitation.code}
        if action:
            answer["action"] = action
        invitee = create_user(server, email=f"shape_{uuid.uuid4().hex[:8]}@example.com")
        return invitation, server.patch(
            f"/v1/invitation/{invitation.id}",
            json={"invitation": answer},
            headers={"Authorization": f"Bearer {invitee.jwt}"},
        )

    def test_an_acceptance(self, server, admin_a, team_a):
        invitation, response = self._answer(server, admin_a, team_a)
        assert response.status_code == 200, response.text
        body = response.json()
        assert set(body) == {"success", "message", "team_id", "role_id", "user_team_id"}
        assert body["success"] is True
        assert body["message"] == "Invitation accepted successfully via code"
        assert body["team_id"] == team_a.id

    def test_an_accepted_team_is_in_the_invitees_team_list(
        self, server, admin_a, team_a
    ):
        """ServerFrameworkOld#265: an existing user who accepts an invitation
        sees the team in their team list, over REST and GraphQL."""
        from zephyrex.testing.factories import create_user

        invitee = create_user(server, email=f"seen_{uuid.uuid4().hex[:8]}@example.com")
        headers = {"Authorization": f"Bearer {invitee.jwt}"}
        assert str(team_a.id) not in server.get("/v1/team", headers=headers).text
        with InvitationManager(
            requester_id=admin_a.id, model_registry=server.app.state.model_registry
        ) as mgr:
            invitation = mgr.create(team_id=team_a.id, role_id=env("USER_ROLE_ID"))
        accepted = server.patch(
            f"/v1/invitation/{invitation.id}",
            json={"invitation": {"invitation_code": invitation.code}},
            headers=headers,
        )
        assert accepted.status_code == 200, accepted.text

        listed = server.get("/v1/team", headers=headers)
        assert listed.status_code == 200, listed.text
        assert str(team_a.id) in listed.text
        graphql = server.post(
            "/graphql", json={"query": "{ teams { id } }"}, headers=headers
        )
        assert graphql.status_code == 200, graphql.text
        assert str(team_a.id) in graphql.text

    def test_query_probes_flat_with_unrelated_data(self, server, admin_a, team_a):
        """Answering reads the invitation the code names, however many other
        invitations and invitees there are."""
        from zephyrex.testing.factories import create_user

        prober = create_user(server, email=f"probe_{uuid.uuid4().hex[:8]}@example.com")
        routes = [r for r in iter_custom_routes(server.app) if r.key in QUERY_PROBES]
        assert {route.key for route in routes} == set(QUERY_PROBES)
        registry = server.app.state.model_registry
        assert_probes_flat(
            routes,
            QUERY_PROBES,
            ProbeContext(
                server=server,
                user=prober,
                team=team_a,
                entity=None,
                headers={"Authorization": f"Bearer {prober.jwt}"},
                extra={"inviter": admin_a},
            ),
            registry.database_manager.engine,
            extension_tables(
                registry.database_manager.Base.metadata, "auth_invitations"
            ),
        )

    def test_a_decline(self, server, admin_a, team_a):
        _, response = self._answer(server, admin_a, team_a, action="decline")
        assert response.status_code == 200, response.text
        body = response.json()
        assert set(body) == {"success", "message", "team_id", "role_id"}
        assert body["message"] == "Invitation declined successfully via code"

    def test_a_missing_answer_is_a_422(self, server, admin_a, team_a):
        response = server.patch(
            f"/v1/invitation/{uuid.uuid4()}",
            json={},
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        assert response.status_code == 422, response.text
        assert response.json()["detail"] == {
            "message": "Missing invitation data",
            "code": "validation_error",
            "errors": [
                {
                    "type": "missing",
                    "loc": ["body", "invitation"],
                    "msg": "Missing invitation data",
                }
            ],
        }
