# SPDX-License-Identifier: AGPL-3.0-or-later
"""What a model is asked about one section of a file, and what it answered.

The file is anyone's text, so it goes to the model as data
(``lib.UntrustedText``): the section, and a little of the file around it. Only
the asker's own instruction is spoken as theirs. The answer is a suggestion:
nothing here writes it anywhere."""

import re
from typing import Any, Dict, List, Literal, Optional, Tuple

from zephyrex.lib.UntrustedText import UNTRUSTED_NOTICE, untrusted

SectionAction = Literal["improve", "explain"]

# The longest section one question is about, in characters.
MAX_SECTION = 20_000
# How much of the file before and after it the model sees.
AROUND = 4_000

INSTRUCTIONS: Dict[str, str] = {
    "improve": "You improve one section of a file. Answer with the new text of "
    "that section and nothing else: no comment, no code fence, none of the "
    "text around it. Keep its language, its indentation and whatever needs no "
    "change.",
    "explain": "You explain one section of a file to its reader, briefly and in "
    "plain words. Do not rewrite it.",
}
_FENCED = re.compile(r"\A\s*```[^\n`]*\n(.*?)\n?```\s*\Z", re.DOTALL)


def section_of(content: str, first_line: int, last_line: int) -> Tuple[str, str, str]:
    """``content`` before the section, the section, and after it. Lines are
    counted from 1, both ends included, and end at ``\\n``."""
    lines = content.split("\n")
    return (
        "\n".join(lines[: first_line - 1]),
        "\n".join(lines[first_line - 1 : last_line]),
        "\n".join(lines[last_line:]),
    )


def question(
    action: SectionAction,
    path: str,
    parts: Tuple[str, str, str],
    instruction: Optional[str] = None,
) -> List[Dict[str, Any]]:
    before, section, after = parts
    shown = [untrusted("file name", path)]
    if before:
        shown.append(untrusted("text before the section", before[-AROUND:]))
    shown.append(untrusted("section", section))
    if after:
        shown.append(untrusted("text after the section", after[:AROUND]))
    if instruction and instruction.strip():
        shown.append(f"What I want: {instruction.strip()}")
    return [
        {
            "role": "system",
            "content": f"{INSTRUCTIONS[action]}\n\n{UNTRUSTED_NOTICE}",
        },
        {"role": "user", "content": "\n\n".join(shown)},
    ]


def suggested(section: str, answer: str) -> str:
    """The new section out of ``answer``: models put a code fence around text
    all the same, which goes unless the section had one itself."""
    fenced = _FENCED.match(answer)
    text = fenced.group(1) if fenced and "```" not in section else answer
    # Lines the answer begins or ends with that the section didn't.
    if not section.startswith("\n"):
        text = text.lstrip("\n")
    return text if section.endswith("\n") else text.rstrip("\n")
