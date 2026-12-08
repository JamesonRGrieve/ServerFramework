# SPDX-License-Identifier: AGPL-3.0-or-later
"""Concrete error reporters for the ``observability`` extension.

The reporter *facade* (``ErrorReporter`` ABC, ``set_error_reporter`` /
``get_error_reporter``, the ``NoopErrorReporter`` default) stays in core
``lib/Logging``. The concrete Sentry / Rollbar adapters live here so the
framework wheel never carries ``sentry_sdk`` / ``rollbar``; the extension wires
one from ``SENTRY_DSN`` / ``ROLLBAR_TOKEN`` at ``on_initialize``.
"""

from __future__ import annotations

from types import ModuleType
from typing import TYPE_CHECKING, Any, Mapping

from zephyrex.lib.Logging import ErrorReporter, logger

if TYPE_CHECKING:
    from sentry_sdk._types import DataCollectionUserOptions


def _sentry_before_send(event: Any, hint: Any) -> Any:
    """Sentry ``before_send`` hook (M-5). Scrubs known PII from the event
    message + breadcrumbs using the ``privacy`` extension's filter when loaded,
    falling back to the secrets-only redactor otherwise."""
    try:
        from zephyrex.lib.Credentials import redact
        from zephyrex.lib.Logging import scrub_query, scrub_text

        def clean(text: Any) -> Any:
            # Registered secrets, then inline ones (a URL's ?token=…).
            return scrub_text(redact(text)) if isinstance(text, str) else text

        if "message" in event:
            event["message"] = clean(event["message"])
        request = event.get("request")
        if isinstance(request, dict):
            if "url" in request:
                request["url"] = clean(request["url"])
            if "query_string" in request:
                request["query_string"] = scrub_query(request["query_string"])
        for crumb in event.get("breadcrumbs", {}).get("values", []) or []:
            if "message" in crumb:
                crumb["message"] = clean(crumb["message"])
            data = crumb.get("data")
            if isinstance(data, dict):
                for key in ("url", "http.query", "http.fragment"):
                    if key in data:
                        data[key] = clean(data[key])
    except Exception:
        return event
    # Delegate richer PII pattern coverage to the ``privacy`` extension via the
    # ``_pii_hooks["log_filter"]`` registry (core never imports the extension).
    from zephyrex.lib.Hooks import _pii_hooks

    pii_filter = _pii_hooks["log_filter"]
    if pii_filter is not None:
        try:
            pii_filter(event)
        except Exception:
            return event
    return event


# What Sentry may collect (sentry-sdk 3's ``data_collection``, which replaced
# 2.x's ``send_default_pii`` and ``include_local_variables``; 3.x collects user
# identity unless told not to). Headers and query parameters keep the SDK's
# denylist, which masks auth, token, secret, password, session and the like.
SENTRY_DATA_COLLECTION: "DataCollectionUserOptions" = {
    "user_info": False,
    "cookies": {"mode": "off"},
    "http_bodies": [],
    "gen_ai": {"inputs": False, "outputs": False},
    "stack_frame_variables": False,
}


def sentry_release() -> str:
    """The release Sentry tags events with: ``SENTRY_RELEASE`` when set (what
    the SDK would read first), else this framework's version. Naming it here
    stops the SDK guessing one by running ``git rev-parse`` with no timeout at
    init, which can hang a process whose filesystem stalls."""
    import os

    from zephyrex import get_framework_version

    return os.environ.get("SENTRY_RELEASE") or f"zephyrex@{get_framework_version()}"


class SentryErrorReporter(ErrorReporter):
    """Routes exceptions to Sentry via ``sentry_sdk``. The SDK is an optional
    dependency: if it is not installed the reporter degrades to a no-op (with a
    single ``debug`` log line on construction) rather than crashing at import.

    M-5 — initialises the SDK with ``SENTRY_DATA_COLLECTION``, so user
    identity, cookies, request bodies, AI inputs/outputs and stack-frame local
    variables (``password``, ``authorization``, …) do not exit the process. A
    ``before_send`` hook applies the ``privacy`` extension's PII filter when
    loaded.
    """

    def __init__(self) -> None:
        self._sentry_sdk: ModuleType | None
        try:
            import sentry_sdk

            self._sentry_sdk = sentry_sdk
            try:
                if not sentry_sdk.get_client().is_active():
                    sentry_sdk.init(
                        data_collection=SENTRY_DATA_COLLECTION,
                        before_send=_sentry_before_send,
                        release=sentry_release(),
                    )
            except Exception as e:
                # A refused init leaves Sentry off: say so, never silently.
                logger.warning(
                    f"SentryErrorReporter: sentry_sdk.init failed; errors will "
                    f"not reach Sentry ({type(e).__name__}: {e})"
                )
        except ImportError:
            self._sentry_sdk = None
            logger.debug(
                "SentryErrorReporter: sentry_sdk not installed; reporter will "
                "no-op until the dependency is available."
            )

    def report(self, exception: BaseException, context: Mapping[str, Any]) -> None:
        if self._sentry_sdk is None:
            return None
        try:
            with self._sentry_sdk.new_scope() as scope:
                for key, value in context.items():
                    try:
                        scope.set_extra(key, value)
                    except Exception:
                        continue
                self._sentry_sdk.capture_exception(exception)
        except Exception as e:
            logger.warning(
                "SentryErrorReporter.report: capture_exception failed; "
                f"swallowing to avoid masking the original error ({e})"
            )


class RollbarErrorReporter(ErrorReporter):
    """Routes exceptions to Rollbar via ``rollbar``. The SDK is an optional
    dependency: missing it degrades the reporter to a no-op."""

    def __init__(self) -> None:
        self._rollbar: ModuleType | None
        try:
            import rollbar

            self._rollbar = rollbar
        except ImportError:
            self._rollbar = None
            logger.debug(
                "RollbarErrorReporter: rollbar not installed; reporter will "
                "no-op until the dependency is available."
            )

    def report(self, exception: BaseException, context: Mapping[str, Any]) -> None:
        if self._rollbar is None:
            return None
        try:
            self._rollbar.report_exc_info(extra_data=dict(context))
        except Exception as e:
            logger.warning(
                "RollbarErrorReporter.report: report_exc_info failed; "
                f"swallowing to avoid masking the original error ({e})"
            )
