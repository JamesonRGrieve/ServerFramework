# SPDX-License-Identifier: AGPL-3.0-or-later
"""What proves an account goes with it, and is never handed to another.

Passkeys, MFA methods and their recovery codes, recovery answers, pending
magic links and device pairings outlived their account's deletion, and a
merge left them on the absorbed account (recovery answers aside). Now each
table is deleted with its account, its secrets wiped, and a merge drops
the absorbed account's rows: one person's factor never starts proving
another person's account."""

import typing
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Dict, List

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.IdentityLink import DROP, IDENTITY_LINKS, IdentityLinkKind
from zephyrex.extensions.auth_device_pairing.EXT_Auth_DevicePairing import (
    EXT_Auth_DevicePairing,
)
from zephyrex.extensions.auth_magic_link.EXT_Auth_MagicLink import EXT_Auth_MagicLink
from zephyrex.extensions.auth_mfa.EXT_Auth_MFA import EXT_Auth_MFA
from zephyrex.extensions.auth_recovery_questions.EXT_Recovery_Questions import (
    AuthRecoveryQuestionsExtension,
)
from zephyrex.extensions.webauthn_consumer.EXT_WebAuthnConsumer import (
    EXT_WebAuthnConsumer,
)
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import UserManager
from zephyrex.testing.factories import create_user


def _value(annotation: Any) -> Any:
    """A value for a required column of type ``annotation``."""
    if typing.get_origin(annotation) is typing.Literal:
        return typing.get_args(annotation)[0]
    args = [a for a in typing.get_args(annotation) if a is not type(None)]
    if typing.get_origin(annotation) is not None and args:
        annotation = args[0]
    if annotation is bool:
        return False
    if annotation is int:
        return 0
    if annotation is datetime:
        return datetime.now(timezone.utc) + timedelta(hours=1)
    return f"value-{uuid.uuid4().hex[:12]}"


def _create(registry: Any, model: Any, **fields: Any) -> Any:
    """A row of ``model`` as ROOT: ``fields``, and a value for every other
    required column."""
    values: Dict[str, Any] = {}
    for name, info in model.model_fields.items():
        if info.is_required() and name not in ("id",):
            values[name] = _value(info.annotation)
    values.update(fields)
    DB = model.DB(registry.DB.manager.Base)
    return DB.create(
        requester_id=env("ROOT_ID"),
        model_registry=registry,
        return_type="dto",
        override_dto=model,
        **values,
    )


def _deleted_row(registry: Any, model: Any, row_id: Any) -> Any:
    """The row ``row_id`` when it is soft-deleted, else None. Asked for
    with ``include_deleted``: a ROOT read is live like anyone's (not every
    DTO carries ``deleted_at``, hence the filter)."""
    DB = model.DB(registry.DB.manager.Base)
    rows = DB.list(
        requester_id=env("ROOT_ID"),
        model_registry=registry,
        include_deleted=True,
        filters=[DB.id == str(row_id), DB.deleted_at.isnot(None)],
        return_type="dto",
        override_dto=model,
    )
    return rows[0] if rows else None


# The NOT NULL secret columns (by the migrations), wiped to "", not NULL.
NOT_NULL_SECRETS = {
    ("UserRecoveryQuestionModel", "answer"),
    ("MultifactorRecoveryCodeModel", "code_hash"),
    ("MultifactorRecoveryCodeModel", "code_salt"),
}


def _wiped(model: Any, column: str) -> Any:
    """What a wiped secret reads as: NULL, or "" in a NOT NULL column."""
    return "" if (model.__name__, column) in NOT_NULL_SECRETS else None


class _Authenticators(ExtensionServerMixin):
    # Columns a row of this extension needs a valid value for.
    fields: Dict[str, Any] = {}

    def _kinds(self) -> List[IdentityLinkKind]:
        assert self.extension_class is not None
        name = self.extension_class.name
        kinds = [kind for kind in IDENTITY_LINKS.values() if kind.extension == name]
        assert kinds, f"{name} registers nothing"
        assert all(kind.merge_mode == DROP for kind in kinds)
        return kinds

    def _owned(self, registry: Any, kind: IdentityLinkKind, user_id: str) -> Any:
        secrets = {column: f"secret-{uuid.uuid4().hex[:8]}" for column in kind.secrets}
        return _create(
            registry,
            kind.model,
            **self.fields,
            **{kind.user_column: user_id},
            **secrets,
        )

    def test_rows_go_with_their_account_secrets_wiped(self, server):
        registry = server.app.state.model_registry
        for kind in self._kinds():
            owner, bystander = create_user(server), create_user(server)
            mine = self._owned(registry, kind, owner.id)
            theirs = self._owned(registry, kind, bystander.id)

            UserManager(requester_id=env("ROOT_ID"), model_registry=registry).delete(
                id=owner.id
            )

            assert kind.links_of(registry, owner.id) == [], kind.model.__name__
            gone = _deleted_row(registry, kind.model, mine.id)
            assert gone is not None, kind.model.__name__
            for column in kind.secrets:
                assert getattr(gone, column) == _wiped(kind.model, column), (
                    kind.model.__name__,
                    column,
                )
            assert [row.id for row in kind.links_of(registry, bystander.id)] == [
                theirs.id
            ]

    def test_a_not_null_secret_is_wiped_to_a_value(self, server):
        """A secret column the database keeps NOT NULL is declared with the
        value it is wiped to: wiping it to NULL fails the update, and the
        row (and its account's erasure) is left whole. Read from the live
        schema, not the ORM, whose write-only fields are all Optional."""
        from sqlalchemy import inspect as sa_inspect

        from zephyrex.extensions.IdentityLink import _wipes

        registry = server.app.state.model_registry
        manager = registry.DB.manager
        inspector = sa_inspect(manager._setup_engine)
        for kind in self._kinds():
            owners = [(kind.model, kind.wipes)] + [
                (child, _wipes(secrets)) for child, _, secrets in kind.dependents
            ]
            for model, wipes in owners:
                table = model.DB(manager.Base).__table__.name
                not_null = {
                    column["name"]
                    for column in inspector.get_columns(table)
                    if not column["nullable"]
                }
                for column, value in wipes.items():
                    if column in not_null:
                        assert value is not None, (model.__name__, column)

    def test_a_merge_drops_the_absorbed_account_s_rows(self, server):
        registry = server.app.state.model_registry
        for kind in self._kinds():
            survivor, absorbed = create_user(server), create_user(server)
            kept = self._owned(registry, kind, survivor.id)
            self._owned(registry, kind, absorbed.id)

            kind.merge(
                SimpleNamespace(
                    model_registry=registry,
                    initiating_user_id=survivor.id,
                    target_user_id=absorbed.id,
                )
            )

            assert kind.links_of(registry, absorbed.id) == [], kind.model.__name__
            assert [row.id for row in kind.links_of(registry, survivor.id)] == [kept.id]


class TestPasskeys(_Authenticators):
    extension_class = EXT_WebAuthnConsumer


class TestRecoveryAnswers(_Authenticators):
    extension_class = AuthRecoveryQuestionsExtension

    def _answers_with(self, registry: Any, row_id: Any, answer: str) -> bool:
        """Whether ``answer`` matches the stored row as an answer check
        would: bcrypt over the normalized answer (a stored value that is
        not a bcrypt hash matches nothing)."""
        import bcrypt

        from zephyrex.extensions.auth_recovery_questions.BLL_Recovery_Questions import (
            UserRecoveryQuestionModel,
            _normalize_answer,
        )

        row = _deleted_row(registry, UserRecoveryQuestionModel, row_id)
        assert row is not None, "the wiped row is soft-deleted"
        try:
            return bcrypt.checkpw(
                _normalize_answer(answer).encode(), (row.answer or "").encode()
            )
        except ValueError:
            return False

    def test_a_wiped_answer_matches_no_answer_not_even_an_empty_one(self, server):
        """Wiped to "" (the column may not be NULL): an empty answer, or
        the one given, never matches it, after a deletion or a merge."""
        from zephyrex.extensions.auth_recovery_questions.BLL_Recovery_Questions import (
            UserRecoveryQuestionManager,
        )

        registry = server.app.state.model_registry
        (kind,) = self._kinds()
        rows = []
        for merged in (False, True):
            owner, survivor = create_user(server), create_user(server)
            row = UserRecoveryQuestionManager(
                requester_id=owner.id, model_registry=registry
            ).create(user_id=owner.id, question="First pet?", answer="Rex")
            assert self._answers_with_live(registry, row.id, "Rex")
            if merged:
                kind.merge(
                    SimpleNamespace(
                        model_registry=registry,
                        initiating_user_id=survivor.id,
                        target_user_id=owner.id,
                    )
                )
            else:
                UserManager(
                    requester_id=env("ROOT_ID"), model_registry=registry
                ).delete(id=owner.id)
            rows.append(row.id)
        for row_id in rows:
            for attempt in ("", " ", "Rex", "rex"):
                assert not self._answers_with(registry, row_id, attempt), attempt

    def _answers_with_live(self, registry: Any, row_id: Any, answer: str) -> bool:
        import bcrypt

        from zephyrex.extensions.auth_recovery_questions.BLL_Recovery_Questions import (
            UserRecoveryQuestionModel,
            _normalize_answer,
        )

        DB = UserRecoveryQuestionModel.DB(registry.DB.manager.Base)
        (row,) = DB.list(
            requester_id=env("ROOT_ID"),
            model_registry=registry,
            filters=[DB.id == str(row_id)],
            return_type="dto",
            override_dto=UserRecoveryQuestionModel,
        )
        return bcrypt.checkpw(_normalize_answer(answer).encode(), row.answer.encode())


class TestMagicLinks(_Authenticators):
    extension_class = EXT_Auth_MagicLink


class TestDevicePairings(_Authenticators):
    extension_class = EXT_Auth_DevicePairing


class TestMultifactor(_Authenticators):
    extension_class = EXT_Auth_MFA
    fields = {"method_type": "totp"}

    def test_an_mfa_method_s_recovery_codes_go_with_it(self, server):
        from zephyrex.extensions.auth_mfa.BLL_Auth_MFA import (
            MultifactorMethodModel,
            MultifactorRecoveryCodeModel,
        )

        registry = server.app.state.model_registry
        owner = create_user(server)
        method = _create(
            registry, MultifactorMethodModel, method_type="totp", user_id=owner.id
        )
        code = _create(
            registry,
            MultifactorRecoveryCodeModel,
            multifactor_method_id=method.id,
            code_hash="hash",
            code_salt="salt",
        )

        UserManager(requester_id=env("ROOT_ID"), model_registry=registry).delete(
            id=owner.id
        )

        gone = _deleted_row(registry, MultifactorRecoveryCodeModel, code.id)
        assert gone is not None
        assert (gone.code_hash, gone.code_salt) == (
            _wiped(MultifactorRecoveryCodeModel, "code_hash"),
            _wiped(MultifactorRecoveryCodeModel, "code_salt"),
        )
        assert "hash" not in (gone.code_hash or "")
