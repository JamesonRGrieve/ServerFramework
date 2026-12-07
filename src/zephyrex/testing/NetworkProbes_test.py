# SPDX-License-Identifier: AGPL-3.0-or-later
"""No test module probes a third-party site to decide whether to run.

The old guard (``reachable()``: an ``xfail`` unless a HEAD at collection
time succeeded) sent a request to every host it named on every
collection, let a site answering 503 through to fail the test, and
offline tested nothing. Provider tests now answer from a stand-in
(``zephyrex.testing.network.stand_in``) and call the real site only with
``ZEPHYREX_TEST_LIVE=1`` (``live``).

``STILL_PROBING`` lists the modules not yet moved over. A module may leave
it, never join it: a new probe fails here, and so does a listed module
that no longer probes (take it off the list)."""

import re
from pathlib import Path

_SOURCE_ROOT = Path(__file__).resolve().parents[2]

# A request sent to find out whether a site answers.
PROBE = re.compile(r"\b(?:httpx|requests)\.head\(")

STILL_PROBING = {
    # GGUF stays untested (operator, 2026-12-05): left as it is.
    "zephyrex/extensions/local_ai_gguf/EXT_Local_AI_GGUF_test.py",
}


def probing() -> set:
    found = set()
    for path in (_SOURCE_ROOT / "zephyrex").rglob("*_test.py"):
        if PROBE.search(path.read_text(encoding="utf-8")):
            found.add(path.relative_to(_SOURCE_ROOT).as_posix())
    return found


def test_no_new_module_probes_a_site():
    assert probing() - STILL_PROBING == set(), (
        "answer from zephyrex.testing.network.stand_in and mark real calls "
        "with live(); see this module's docstring"
    )


def test_a_module_that_stopped_probing_leaves_the_list():
    assert STILL_PROBING - probing() == set()


def test_the_converted_modules_stay_converted():
    """The modules moved to stand-ins (2026-12-07) define no probe."""
    for module in (
        "zephyrex/extensions/source/EXT_Source_test.py",
        "zephyrex/extensions/social/EXT_Social_test.py",
        "zephyrex/extensions/contacts/EXT_Contacts_test.py",
        "zephyrex/extensions/crypto/EXT_Crypto_test.py",
        "zephyrex/extensions/calendar/EXT_Calendar_test.py",
        "zephyrex/extensions/ecommerce/Providers_test.py",
        "zephyrex/extensions/ai/Providers_test.py",
        "zephyrex/extensions/ai_tuning/EXT_AI_Tuning_test.py",
        "zephyrex/extensions/automotive/EXT_Automotive_test.py",
        "zephyrex/extensions/cloud/BLL_Cloud_test.py",
        "zephyrex/extensions/cloud/EXT_Cloud_test.py",
        "zephyrex/extensions/maps/BLL_Maps_test.py",
        "zephyrex/extensions/maps/EXT_Maps_test.py",
        "zephyrex/extensions/math/EXT_Math_test.py",
        "zephyrex/extensions/messaging/EXT_Messaging_test.py",
        "zephyrex/extensions/payment/PRV_Helcim_Payment_test.py",
        "zephyrex/extensions/payment/PRV_Stripe_Payment_test.py",
        "zephyrex/extensions/sms/EXT_SMS_test.py",
        "zephyrex/extensions/wearable/EXT_Wearable_test.py",
        "zephyrex/extensions/websearch/EXT_Websearch_test.py",
        "zephyrex/extensions/wiki/EXT_Wiki_test.py",
        "zephyrex/lib/MetaGraph_test.py",
        "zephyrex/extensions/local_ai_torch/EXT_Local_AI_Torch_test.py",
    ):
        text = (_SOURCE_ROOT / module).read_text(encoding="utf-8")
        assert "def reachable(" not in text and "_online(" not in text, module
        assert not PROBE.search(text), module
