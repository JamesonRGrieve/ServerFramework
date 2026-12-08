# SPDX-License-Identifier: AGPL-3.0-or-later
"""How each object store's SDK failures are typed (``run_sdk_call``): by the
status the store answered with, so a refused request (400) surfaces at once
instead of failing over to every other instance, a 429 is a rate limit that
carries the store's wait, and a store that never answered is transient. No
message repeats the SDK's own text, which can name the bucket, the key or a
credential."""

from types import SimpleNamespace
from typing import Any, Callable, Dict, List
from unittest.mock import MagicMock

import pytest

from zephyrex.extensions.cloud.PRV_Azure import PRV_Azure_Cloud
from zephyrex.extensions.cloud.PRV_Dropbox import PRV_Dropbox_Cloud
from zephyrex.extensions.cloud.PRV_GCS import PRV_GCS_Cloud
from zephyrex.extensions.cloud.PRV_S3 import PRV_S3_Cloud
from zephyrex.extensions.ExternalErrors import (
    AuthExternalError,
    InvalidInputExternalError,
    RateLimitExternalError,
    TransientExternalError,
)
from zephyrex.logic import BLL_Providers as _bll_mod
from zephyrex.logic.BLL_Providers import reset_auth_cooldowns, reset_sticky_sessions
from zephyrex.logic.RotationTestDoubles import fake_rotation_manager

# What an SDK's own message may carry, and no typed error may repeat.
SECRET = "acme-payroll-bucket/salaries.csv?sig=AKIAZEPHYREXSECRET"
WAIT_SECONDS = 7


def _s3(status: Any, code: str, headers: Dict[str, str] | None = None) -> Exception:
    from botocore.exceptions import ClientError

    metadata: Dict[str, Any] = {"HTTPHeaders": headers or {}}
    if status is not None:
        metadata["HTTPStatusCode"] = status
    error: Exception = ClientError(
        {"Error": {"Code": code, "Message": SECRET}, "ResponseMetadata": metadata},
        "ListObjectsV2",
    )
    return error


def _s3_unreachable() -> Exception:
    from botocore.exceptions import EndpointConnectionError

    error: Exception = EndpointConnectionError(endpoint_url=f"https://{SECRET}")
    return error


def _dropbox_refused() -> Exception:
    from dropbox.exceptions import BadInputError

    error: Exception = BadInputError("request-1", SECRET)
    return error


def _dropbox_limited() -> Exception:
    from dropbox.exceptions import RateLimitError

    error: Exception = RateLimitError("request-1", backoff=WAIT_SECONDS)
    return error


def _dropbox_unanswered() -> Exception:
    from dropbox.exceptions import DropboxException

    error: Exception = DropboxException("request-1", SECRET)
    return error


class _RequestsUnreachable(OSError):
    """How requests (Dropbox's transport) reports no answer: its
    ``ConnectionError`` is a ``RequestException``, an ``OSError``."""


def _azure(status: int, headers: Dict[str, str] | None = None) -> Exception:
    from azure.core.exceptions import HttpResponseError

    error = HttpResponseError(message=SECRET)
    error.status_code = status
    setattr(error, "response", SimpleNamespace(headers=headers or {}))
    return error


def _azure_unreachable() -> Exception:
    from azure.core.exceptions import ServiceRequestError

    return ServiceRequestError(SECRET)


def _gcs_refused() -> Exception:
    from google.api_core.exceptions import BadRequest

    return BadRequest(SECRET)


def _gcs_limited() -> Exception:
    from google.api_core.exceptions import TooManyRequests

    return TooManyRequests(
        SECRET, response=SimpleNamespace(headers={"Retry-After": str(WAIT_SECONDS)})
    )


def _gcs_unreachable() -> Exception:
    from google.auth.exceptions import TransportError

    return TransportError(SECRET)


# Each store: its provider, the factory its abilities build their SDK client
# from, and what that factory returns around the client.
STORES = {
    "s3": (PRV_S3_Cloud, "_client", lambda client: (client, "bucket")),
    "dropbox": (PRV_Dropbox_Cloud, "_client", lambda client: client),
    "azure": (PRV_Azure_Cloud, "_container", lambda client: client),
    "gcs": (PRV_GCS_Cloud, "_bucket", lambda client: client),
}

REFUSED: Dict[str, Callable[[], Exception]] = {
    "s3": lambda: _s3(400, "InvalidArgument"),
    "dropbox": _dropbox_refused,
    "azure": lambda: _azure(400),
    "gcs": _gcs_refused,
}
LIMITED: Dict[str, Callable[[], Exception]] = {
    "s3": lambda: _s3(429, "TooManyRequests", {"retry-after": str(WAIT_SECONDS)}),
    "dropbox": _dropbox_limited,
    "azure": lambda: _azure(429, {"Retry-After": str(WAIT_SECONDS)}),
    "gcs": _gcs_limited,
}
UNANSWERED: Dict[str, Callable[[], Exception]] = {
    "s3": _s3_unreachable,
    "dropbox": _dropbox_unanswered,
    "azure": _azure_unreachable,
    "gcs": _gcs_unreachable,
}


@pytest.fixture(autouse=True)
def _fresh_rotation_state():
    reset_auth_cooldowns()
    reset_sticky_sessions()
    yield
    reset_auth_cooldowns()
    reset_sticky_sessions()


def _failing(
    monkeypatch: pytest.MonkeyPatch, store: str, error: Exception, seen: List[str]
) -> Any:
    """``store``'s provider, its SDK client replaced by one whose every call
    raises ``error``; each instance the provider builds a client for is
    recorded in ``seen``."""
    provider, factory, wrap = STORES[store]

    def fails(*_args: Any, **_kwargs: Any) -> Any:
        raise error

    client = SimpleNamespace(
        list_objects_v2=fails,
        files_list_folder=fails,
        walk_blobs=fails,
        list_blobs=fails,
    )

    def build(instance: Any) -> Any:
        seen.append(instance.name)
        return wrap(client)

    monkeypatch.setattr(provider, factory, build)
    return provider


def _instance(name: str) -> Any:
    instance = MagicMock()
    instance.name = name
    return instance


def _never_repeats_the_sdk(error: BaseException) -> None:
    assert SECRET not in str(error)
    assert "salaries" not in str(error)


@pytest.mark.parametrize("store", sorted(STORES))
async def test_a_refused_request_surfaces_without_failing_over(monkeypatch, store):
    async def no_wait(_seconds: float) -> None:
        return None

    monkeypatch.setattr(_bll_mod.asyncio, "sleep", no_wait)
    seen: List[str] = []
    provider = _failing(monkeypatch, store, REFUSED[store](), seen)
    rotation = fake_rotation_manager(
        monkeypatch, [_instance("first"), _instance("second")]
    )

    with pytest.raises(InvalidInputExternalError) as raised:
        await rotation.arotate(lambda instance: provider.list(instance, ""))

    assert seen == ["first"]
    assert raised.value.upstream_status == 400
    _never_repeats_the_sdk(raised.value)


@pytest.mark.parametrize("store", sorted(STORES))
async def test_a_rate_limit_carries_the_stores_wait(monkeypatch, store):
    provider = _failing(monkeypatch, store, LIMITED[store](), [])

    with pytest.raises(RateLimitExternalError) as raised:
        await provider.list(_instance("first"), "")

    assert raised.value.retry_after_seconds == WAIT_SECONDS
    _never_repeats_the_sdk(raised.value)


@pytest.mark.parametrize("store", sorted(STORES))
async def test_a_store_that_never_answered_is_transient(monkeypatch, store):
    provider = _failing(monkeypatch, store, UNANSWERED[store](), [])

    with pytest.raises(TransientExternalError) as raised:
        await provider.list(_instance("first"), "")

    assert raised.value.upstream_status is None
    _never_repeats_the_sdk(raised.value)


async def test_an_s3_refused_token_is_an_auth_failure_whatever_its_status(
    monkeypatch,
):
    """S3 answers an expired token with 400: still the credential's fault."""
    provider = _failing(monkeypatch, "s3", _s3(400, "ExpiredToken"), [])

    with pytest.raises(AuthExternalError):
        await provider.list(_instance("first"), "")


async def test_an_s3_answer_without_a_status_falls_back_to_its_code(monkeypatch):
    provider = _failing(monkeypatch, "s3", _s3(None, "NoSuchKey"), [])

    with pytest.raises(InvalidInputExternalError) as raised:
        await provider.list(_instance("first"), "")

    assert raised.value.upstream_status == 404


async def test_a_dropbox_endpoint_error_is_a_refused_request(monkeypatch):
    from dropbox.exceptions import ApiError

    error = ApiError("request-1", SECRET, None, None)
    provider = _failing(monkeypatch, "dropbox", error, [])

    with pytest.raises(InvalidInputExternalError) as raised:
        await provider.list(_instance("first"), "")

    assert raised.value.upstream_status == 409
    _never_repeats_the_sdk(raised.value)


async def test_gcs_credentials_refused_on_refresh_are_an_auth_failure(monkeypatch):
    from google.auth.exceptions import RefreshError

    provider = _failing(monkeypatch, "gcs", RefreshError(SECRET), [])

    with pytest.raises(AuthExternalError) as raised:
        await provider.list(_instance("first"), "")

    _never_repeats_the_sdk(raised.value)


async def test_dropbox_transport_never_answering_is_transient(monkeypatch):
    error = _RequestsUnreachable(f"HTTPSConnectionPool(host='{SECRET}')")
    provider = _failing(monkeypatch, "dropbox", error, [])

    with pytest.raises(TransientExternalError) as raised:
        await provider.list(_instance("first"), "")

    assert raised.value.upstream_status is None
    _never_repeats_the_sdk(raised.value)
