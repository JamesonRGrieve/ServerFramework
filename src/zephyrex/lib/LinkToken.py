# SPDX-License-Identifier: AGPL-3.0-or-later
"""The link a user clicks to carry a one-time token to a client page.

A query string (``?token=``) reaches the server's access log, every proxy
on the way and the ``Referer`` the page sends on. A fragment (``#token=``)
never leaves the browser. The client pages for magic links, email
verification and device pairing read the fragment first, fall back to the
query and strip both (client set 25, auth ``ec5c54b``).

``LINK_TOKEN_IN_FRAGMENT`` switches the links to the fragment. It is off by
default, because a page from an older client set reads only the query: an
app turns it on once it pins set 25 or later. A link to the server's own
route (GET ``.../redeem``) always uses the query, since the server never
sees a fragment.
"""

from urllib.parse import quote

from zephyrex.lib.Environment import env_bool

LINK_TOKEN_IN_FRAGMENT = "LINK_TOKEN_IN_FRAGMENT"


def token_link(base: str, token: str, *, to_server: bool = False) -> str:
    """``base`` carrying ``token``: ``#token=`` when the link opens a client
    page and ``LINK_TOKEN_IN_FRAGMENT`` is on, ``?token=`` otherwise.

    ``to_server`` marks a link the server itself answers, which always
    takes the query."""
    value = quote(token, safe="")
    if not to_server and env_bool(LINK_TOKEN_IN_FRAGMENT):
        return f"{base}#token={value}"
    separator = "&" if "?" in base else "?"
    return f"{base}{separator}token={value}"
