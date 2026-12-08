# SPDX-License-Identifier: AGPL-3.0-or-later
"""SendGrid's management API (its contact, template and campaign external
models), called the way the external API client calls it: a failure is the
typed error its status maps to, so a 429 is a rate limit carrying SendGrid's
wait and a 5xx is transient (both retried and rotated, never permanent); no
message repeats the HTTP client's own text, which can carry the request, the
account's data or a credential; and an id is one path segment, never a query
or a second id."""

from types import SimpleNamespace
from typing import Any, Callable, List

import pytest

from zephyrex.extensions.AbstractExternalModel import _unwrap_provider_call
from zephyrex.extensions.email.PRV_SendGrid_EMail import (
    SendGrid_CampaignModel,
    SendGrid_ContactModel,
    SendGrid_TemplateModel,
    SendgridProvider,
)
from zephyrex.extensions.ExternalErrors import (
    InvalidInputExternalError,
    RateLimitExternalError,
    TransientExternalError,
)

SECRET = "SG.zephyrex-secret-key for payroll@acme.example"
WAIT_SECONDS = 7
MODELS = [SendGrid_ContactModel, SendGrid_TemplateModel, SendGrid_CampaignModel]


class _Refused(Exception):
    """The shape of the SendGrid HTTP client's error for a non-2xx answer:
    ``(status_code, reason, body, headers)``; its text echoes the request."""

    def __init__(self, status_code: int, headers: Any = None) -> None:
        super().__init__(SECRET)
        self.status_code = status_code
        self.reason = "refused"
        self.body = SECRET.encode()
        self.headers = headers or {}


class _Unreachable(OSError):
    """No answer at all, as urllib reports it (a ``URLError`` is an
    ``OSError``)."""


class _Api:
    """SendGrid's fluent client: any path, ``_(<segment>)``, then a verb,
    which ``answer`` serves; every call is recorded."""

    def __init__(self, answer: Callable[[], Any], calls: List[str]) -> None:
        self._answer = answer
        self._calls = calls

    def __getattr__(self, name: str) -> "_Api":
        return self

    def _(self, segment: str) -> "_Api":
        return self

    def _verb(self, *_args: Any, **_kwargs: Any) -> Any:
        self._calls.append("called")
        return self._answer()

    get = post = put = patch = delete = _verb


def _serving(monkeypatch: pytest.MonkeyPatch, answer: Callable[[], Any]) -> List[str]:
    """SendGrid's API replaced by one ``answer`` serves; the calls made."""
    calls: List[str] = []
    bonded = SimpleNamespace(sdk=SimpleNamespace(_client=_Api(answer, calls)))
    monkeypatch.setattr(SendgridProvider, "bond_instance", lambda _instance: bonded)
    return calls


def _raises(error: BaseException) -> Callable[[], Any]:
    def answer() -> Any:
        raise error

    return answer


def _answers(status: int, body: bytes) -> Callable[[], Any]:
    return lambda: SimpleNamespace(status_code=status, body=body, headers={})


def _list(model: Any) -> Any:
    return _unwrap_provider_call(
        model, "list", model.list_via_provider, SimpleNamespace()
    )


def _never_repeats_the_client(error: BaseException) -> None:
    assert SECRET not in str(error)
    assert "payroll" not in str(error)


@pytest.mark.parametrize("model", MODELS, ids=lambda m: m.__name__)
def test_a_rate_limit_is_retried_after_sendgrids_wait(monkeypatch, model):
    _serving(
        monkeypatch,
        _raises(_Refused(429, {"Retry-After": str(WAIT_SECONDS)})),
    )

    with pytest.raises(RateLimitExternalError) as raised:
        _list(model)

    assert raised.value.retry_after_seconds == WAIT_SECONDS
    _never_repeats_the_client(raised.value)


@pytest.mark.parametrize("model", MODELS, ids=lambda m: m.__name__)
def test_a_server_error_is_transient(monkeypatch, model):
    _serving(monkeypatch, _raises(_Refused(503)))

    with pytest.raises(TransientExternalError) as raised:
        _list(model)

    assert raised.value.upstream_status == 503
    _never_repeats_the_client(raised.value)


@pytest.mark.parametrize("model", MODELS, ids=lambda m: m.__name__)
def test_no_answer_is_transient(monkeypatch, model):
    _serving(monkeypatch, _raises(_Unreachable(SECRET)))

    with pytest.raises(TransientExternalError) as raised:
        _list(model)

    _never_repeats_the_client(raised.value)


@pytest.mark.parametrize("model", MODELS, ids=lambda m: m.__name__)
def test_a_missing_one_is_not_found(monkeypatch, model):
    _serving(monkeypatch, _raises(_Refused(404)))

    with pytest.raises(InvalidInputExternalError) as raised:
        _unwrap_provider_call(
            model, "get", model.get_via_provider, SimpleNamespace(), "abc-123"
        )

    assert raised.value.upstream_status == 404
    _never_repeats_the_client(raised.value)


def test_a_listing_reads_sendgrids_json_answer(monkeypatch):
    _serving(monkeypatch, _answers(200, b'{"result": [{"id": "c1"}]}'))

    assert _list(SendGrid_ContactModel) == [{"id": "c1"}]


@pytest.mark.parametrize(
    "external_id", ["c1' OR email LIKE '%", "c1,c2", "../templates"]
)
@pytest.mark.parametrize("model", MODELS, ids=lambda m: m.__name__)
def test_an_id_is_one_path_segment(monkeypatch, model, external_id):
    calls = _serving(monkeypatch, _answers(200, b"{}"))

    with pytest.raises(InvalidInputExternalError):
        model.get_via_provider(SimpleNamespace(), external_id)
    with pytest.raises(InvalidInputExternalError):
        model.delete_via_provider(SimpleNamespace(), external_id)

    assert calls == []


def test_an_unbonded_instance_is_transient(monkeypatch):
    monkeypatch.setattr(SendgridProvider, "bond_instance", lambda _instance: None)

    with pytest.raises(TransientExternalError, match="could not bond"):
        _list(SendGrid_ContactModel)
