# SPDX-License-Identifier: AGPL-3.0-or-later
"""GGUF models on this server, run by llama.cpp: chat, raw text
completion and embeddings.

Each provider instance is one model: a ``gguf_chat`` instance chats and
completes text, a ``gguf_embedding`` instance embeds. Its files are
declared, pinned and checked as the ``local_ai`` base describes; the
first ``.gguf`` among them is loaded with the instance's
``context_length``, ``threads``, ``gpu_layers`` and ``gpu_split``. Chat
answers in the ``ai`` extension's neutral shape; a local model takes neither
images nor tools.

``gpu_layers`` set to ``auto`` offloads as many layers as fit in the memory
the NVIDIA GPUs have free when the model is loaded, a margin left alone, and
splits them by that memory (see ``local_ai.Placement``). Where there is no
such GPU, or llama.cpp was built without GPU support, it runs on the CPU.

What a model keeps of the text it has read grows with ``context_length``.
``cache_type`` ``q8_0`` or ``q4_0`` keeps it smaller, and ``cache_device``
``cpu`` keeps it off the GPU; ``auto`` counts either. ``rope_scaling`` with
``rope_factor`` stretches a model to longer texts than it was trained on:
raise ``context_length`` with it.

The extension sets up no llama.cpp prompt cache. If one is added, a
``LlamaDiskCache`` keeps its entries in ``diskcache``, which unpickles
what it reads (CVE-2025-69872, no fixed release): its directory must be
writable only by the service user, or anyone who can write there runs
code as the server.
"""

from typing import Any, ClassVar, Dict, Set

from zephyrex.extensions.local_ai.LocalAI import AbstractLocalAIExtension
from zephyrex.extensions.local_ai_gguf.GGUF import GGUF_DEPENDENCIES
from zephyrex.lib.Dependencies import Dependencies, EXT_Dependency


class EXT_Local_AI_GGUF(AbstractLocalAIExtension):
    name: ClassVar[str] = "local_ai_gguf"
    version: ClassVar[str] = "3.0.0"
    description: ClassVar[str] = (
        "GGUF models on this server through llama.cpp: chat, text completion "
        "and embeddings"
    )

    _env: ClassVar[Dict[str, Any]] = {}
    dependencies: ClassVar[Dependencies] = Dependencies(
        [
            EXT_Dependency(
                name="local_ai",
                friendly_name="Local AI",
                reason="Model declarations, verified downloads and memory",
            ),
            *GGUF_DEPENDENCIES.pip,
        ]
    )
    _abilities: ClassVar[Set[str]] = set(AbstractLocalAIExtension._abilities)
