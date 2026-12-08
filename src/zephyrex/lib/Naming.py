# SPDX-License-Identifier: AGPL-3.0-or-later
"""Case conversion for the names the framework derives from one another.

An extension, provider or entity name becomes a class name (``BLL_<Pascal>``,
``<Pascal>Model``), a seeded row's name (``Root_<Pascal>``), a GraphQL field
(camelCase), a table or module stem (snake_case) or a package name
(spinal-case). These used ``stringcase`` 1.2.0 (last release 2017, no
longer maintained). Each function here is a port of its namesake, quirks
included, because names already written to databases and generated code
depend on its exact output (Naming_test.py holds the golden values):

- ``snakecase`` inserts ``_`` before every capital after the first character,
  so consecutive capitals split letter by letter (``HTTPClient`` ->
  ``h_t_t_p_client``) and an existing ``_`` before a capital doubles.
- ``camelcase`` capitalizes only an ASCII lowercase letter after ``-``,
  ``_``, ``.`` or whitespace, removing that separator; any other separator
  stays (``oauth2_Provider`` keeps its ``_``).
- ``camelcase`` (so ``pascalcase``) first deletes every word character,
  run of non-word characters or whitespace, word character sequence
  (``a-b`` -> ````, ``with spaces`` -> ``witpaces``): stringcase's own
  bug, ported because its output is what was stored.
- ``snakecase`` (so ``spinalcase`` and ``titlecase``) first turns ``-``,
  ``.`` and whitespace into ``_``.
- Every function takes ``str()`` of its argument; an empty value is
  returned as given.
"""

import re

_CAMEL_DROP = re.compile(r"\w[\s\W]+\w")
_CAMEL_JOIN = re.compile(r"[\-_\.\s]([a-z])")
_SNAKE_JOIN = re.compile(r"[\-\.\s]")
_CAPITAL = re.compile(r"[A-Z]")


def camelcase(string: str) -> str:
    """``foo_bar`` -> ``fooBar``."""
    string = _CAMEL_DROP.sub("", str(string))
    if not string:
        return string
    return str(string[0]).lower() + _CAMEL_JOIN.sub(
        lambda matched: matched.group(1).upper(), string[1:]
    )


def capitalcase(string: str) -> str:
    """The first character uppercased, the rest as given."""
    string = str(string)
    if not string:
        return string
    return str(string[0]).upper() + string[1:]


def pascalcase(string: str) -> str:
    """``foo_bar`` -> ``FooBar``."""
    return capitalcase(camelcase(string))


def snakecase(string: str) -> str:
    """``FooBar`` -> ``foo_bar``."""
    string = _SNAKE_JOIN.sub("_", str(string))
    if not string:
        return string
    return str(string[0]).lower() + _CAPITAL.sub(
        lambda matched: "_" + matched.group(0).lower(), string[1:]
    )


def spinalcase(string: str) -> str:
    """``FooBar`` -> ``foo-bar``."""
    return re.sub(r"_", "-", snakecase(string))


def titlecase(string: str) -> str:
    """``FooBar`` or ``foo_bar`` -> ``Foo Bar``."""
    return " ".join(capitalcase(word) for word in snakecase(string).split("_"))
