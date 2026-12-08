# SPDX-License-Identifier: AGPL-3.0-or-later
import pytest
from zephyrex.testing.fake import lazy_faker

from zephyrex.endpoints.EP_Auth_test import (
    TestUserAndSessionEndpoints as CoreUserAndSessionEndpointTests,
)
from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.auth_mfa.EXT_Auth_MFA import EXT_Auth_MFA

# Initialize faker
faker = lazy_faker()


@pytest.mark.ep
@pytest.mark.auth
@pytest.mark.mfa
class TestAuth_MFA_UserAndSessionEndpoints(
    CoreUserAndSessionEndpointTests, ExtensionServerMixin
):
    extension_class = EXT_Auth_MFA
