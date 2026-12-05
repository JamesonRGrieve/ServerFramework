# SPDX-License-Identifier: AGPL-3.0-or-later
"""The harness's Faker is not imported until something asks it for data."""

import subprocess
import sys

from zephyrex.testing import fake


def test_holding_a_lazy_faker_imports_no_faker() -> None:
    """In a fresh interpreter: making stand-ins imports nothing of faker;
    the first value asked for imports it once, for every stand-in."""
    script = (
        "import sys\n"
        "from zephyrex.testing.fake import lazy_faker\n"
        "a, b = lazy_faker(), lazy_faker()\n"
        "print('faker' in sys.modules, 'faker.config' in sys.modules)\n"
        "assert '@' in a.email()\n"
        "print('faker' in sys.modules)\n"
        "from zephyrex.testing.fake import shared_faker\n"
        "print(type(shared_faker()).__name__, shared_faker().locales)\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=120
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == ["False False", "True", "Faker ['en_US']"]


def test_stand_ins_share_one_faker() -> None:
    first, second = fake.lazy_faker(), fake.lazy_faker()
    assert first.random is second.random is fake.shared_faker().random
