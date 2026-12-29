# SPDX-License-Identifier: AGPL-3.0-or-later
"""What every local model format shares: the provider shape (an
``AbstractAIProvider`` whose instances are models on this server, so the
``ai`` extension's neutral chat and embedding shapes hold for them too)
and the abilities each format's extension offers over its models.

Each provider instance is one model, declared by its settings: the
source, repository, pinned revision and per-file SHA-256 its files are
downloaded and checked against (see ``LocalModels``), and the bounds on
what one call may ask of it (``max_tokens``, ``timeout_seconds``). Its
files are downloaded the first time it is used, or ahead of time with
``download_model``; it is loaded into memory on first use and stays until
``unload_model`` (or until room is needed for another).

An app does not boot without a format's packages; ``check_requirements``
reports them and the GPU (see ``Requirements``).

Generation is bounded: a call asks for at most the instance's
``max_tokens`` (a larger request is cut to it) and stops when its
``timeout_seconds`` run out, answering what it has with finish reason
``length``.
"""

import asyncio
import gc
import threading
from abc import abstractmethod
from pathlib import Path
from typing import (
    Any,
    Callable,
    ClassVar,
    Dict,
    List,
    Optional,
    Sequence,
    Set,
    Tuple,
    Type,
    TypeVar,
)

from zephyrex.extensions.AbstractExtensionProvider import (
    AbstractStaticExtension,
    InstanceSetting,
    ability,
)
from zephyrex.extensions.ai.UsableInstances import usable_instances
from zephyrex.extensions.ai.EXT_AI import (
    CHAT,
    EMBEDDINGS,
    TEXT_COMPLETION,
    AbstractAIProvider,
    checked_messages,
    checked_texts,
    completion_answer,
)
from zephyrex.extensions.ExternalErrors import (
    BaseExternalError,
    InvalidInputExternalError,
    PermanentExternalError,
    TransientExternalError,
)
from zephyrex.extensions.local_ai.LocalModels import (
    LOADED_MODELS,
    LoadedModel,
    ModelSpec,
    download_verified,
    holds,
    misconfigured,
    model_spec,
    models_root,
)
from zephyrex.extensions.local_ai.Requirements import (
    GPURuntime,
    explain,
    gpu_requirement,
    package_requirements,
)
from zephyrex.lib.Dependencies import Dependencies
from zephyrex.lib.Logging import logger
from zephyrex.logic.BLL_Providers import ProviderInstanceModel
from zephyrex.lib.OffLoop import off_loop

DEFAULT_MAX_TOKENS = 512
MAX_TOKENS_CEILING = 32768
DEFAULT_TIMEOUT_SECONDS = 120.0
MAX_TIMEOUT_SECONDS = 3600.0
# How long past its own deadline a call may run before it is abandoned:
# generation checks the deadline between tokens, so a call overruns it by
# at most one token (and loading, the first time).
DEADLINE_GRACE_SECONDS = 60.0
MAX_TEMPERATURE = 2.0

T = TypeVar("T")

LOCAL_MODEL_SETTINGS: Tuple[InstanceSetting, ...] = (
    InstanceSetting(
        "source",
        "Where the files are downloaded from: one of LOCAL_AI_MODEL_SOURCES",
        default="https://huggingface.co",
    ),
    InstanceSetting("repo", "The model's repository, owner/name", field="model_name"),
    InstanceSetting("revision", "The commit the files are pinned to (40 hex digits)"),
    InstanceSetting(
        "files",
        'The files to download, as JSON: {"path": "sha256", ...}',
        multiline=True,
    ),
    InstanceSetting(
        "source_token",
        "Access token for a gated repository",
        env="HF_TOKEN",
        secret=True,
        field="api_key",
        optional=True,
    ),
    InstanceSetting(
        "max_tokens", "The most tokens one call may generate", default="512"
    ),
    InstanceSetting(
        "timeout_seconds", "The longest one call may generate for", default="120"
    ),
)

LINEAR, YARN = "linear", "yarn"
MAX_ROPE_FACTOR = 64.0
# For a format whose models can read texts longer than they were trained on.
ROPE_SETTINGS: Tuple[InstanceSetting, ...] = (
    InstanceSetting(
        "rope_scaling",
        "Stretch the model to texts longer than it was trained on: yarn, or "
        "linear for a model tuned that way (empty: as the model says). "
        "Answers get less exact the further it is stretched",
    ),
    InstanceSetting(
        "rope_factor",
        "With rope_scaling, how many times longer, such as 4",
    ),
)


def bounded_number(
    value: Optional[str], default: float, ceiling: float, what: str, provider: str
) -> float:
    try:
        number = float(value) if value else default
    except ValueError as exc:
        raise misconfigured(f"{what} is a number", provider) from exc
    if not 0 < number <= ceiling:
        raise misconfigured(f"{what} is above 0 and at most {ceiling:g}", provider)
    return number


def checked_temperature(temperature: Optional[float]) -> Optional[float]:
    if temperature is not None and not 0 <= temperature <= MAX_TEMPERATURE:
        raise InvalidInputExternalError(
            f"temperature is between 0 and {MAX_TEMPERATURE:g}"
        )
    return temperature


class AbstractLocalAIProvider(AbstractAIProvider):
    """A model format run on this server; each instance is one model."""

    instance_settings: ClassVar[Tuple[InstanceSetting, ...]] = LOCAL_MODEL_SETTINGS
    _env: ClassVar[Dict[str, Any]] = {}

    @classmethod
    def spec(cls, instance: ProviderInstanceModel) -> ModelSpec:
        return model_spec(
            cls.setting(instance, "source"),
            cls.setting(instance, "repo"),
            cls.setting(instance, "revision"),
            cls.setting(instance, "files"),
            cls.name,
        )

    @classmethod
    def model(cls, instance: ProviderInstanceModel) -> str:
        return cls.spec(instance).repo

    @classmethod
    def max_tokens(
        cls, instance: ProviderInstanceModel, requested: Optional[int]
    ) -> int:
        """How many tokens a call may generate: what it asks for, at most
        the instance's ``max_tokens``."""
        cap = int(
            bounded_number(
                cls.setting(instance, "max_tokens"),
                DEFAULT_MAX_TOKENS,
                MAX_TOKENS_CEILING,
                "max_tokens",
                cls.name,
            )
        )
        if requested is None:
            return cap
        if requested < 1:
            raise InvalidInputExternalError("max_tokens is at least 1")
        return min(requested, cap)

    @classmethod
    def timeout_seconds(cls, instance: ProviderInstanceModel) -> float:
        return bounded_number(
            cls.setting(instance, "timeout_seconds"),
            DEFAULT_TIMEOUT_SECONDS,
            MAX_TIMEOUT_SECONDS,
            "timeout_seconds",
            cls.name,
        )

    @classmethod
    def one_of(
        cls, instance: ProviderInstanceModel, key: str, choices: Sequence[str]
    ) -> str:
        """The setting ``key``, one of ``choices``: the first when unset."""
        chosen = (cls.setting(instance, key) or choices[0]).strip().lower()
        if chosen not in choices:
            raise misconfigured(f"{key} is one of {', '.join(choices)}", cls.name)
        return chosen

    @classmethod
    def rope_scaling(
        cls, instance: ProviderInstanceModel
    ) -> Optional[Tuple[str, float]]:
        """How the model is stretched to longer texts (``ROPE_SETTINGS``):
        the method and how many times; None as the model says."""
        method = cls.setting(instance, "rope_scaling")
        factor = cls.setting(instance, "rope_factor")
        if not method and not factor:
            return None
        if not method or not factor:
            raise misconfigured("rope_scaling and rope_factor go together", cls.name)
        times = bounded_number(factor, 1.0, MAX_ROPE_FACTOR, "rope_factor", cls.name)
        if times <= 1:
            raise misconfigured("rope_factor is above 1", cls.name)
        return cls.one_of(instance, "rope_scaling", (LINEAR, YARN)), times

    @classmethod
    def directory(cls, instance: ProviderInstanceModel) -> Path:
        return cls.spec(instance).directory(models_root(), cls.name)

    @classmethod
    async def ensure_files(
        cls,
        instance: ProviderInstanceModel,
        on_file: Optional[Callable[[int, str], None]] = None,
    ) -> Path:
        """The model's directory, its files downloaded and checked.
        ``on_file`` is told, off the event loop, how many are ready and
        which is next; what it raises ends the download."""
        spec, root = cls.spec(instance), models_root()
        for ready, file in enumerate(spec.files):
            if on_file is not None:
                await asyncio.to_thread(on_file, ready, file.path)
            target = spec.local_path(root, file, cls.name)
            if await asyncio.to_thread(holds, target, file.sha256):
                continue
            await download_verified(
                spec.url(file),
                target,
                file.sha256,
                provider=cls.name,
                token=cls.setting(instance, "source_token"),
            )
        return spec.directory(root, cls.name)

    @classmethod
    def files_present(cls, instance: ProviderInstanceModel) -> bool:
        spec, root = cls.spec(instance), models_root()
        return all(spec.local_path(root, f, cls.name).is_file() for f in spec.files)

    @classmethod
    @abstractmethod
    def load_model(cls, instance: ProviderInstanceModel, directory: Path) -> Any:
        """The model in ``directory`` loaded into memory (runs off the
        event loop)."""

    @classmethod
    def wants_gpu(cls, instance: ProviderInstanceModel) -> bool:
        """Whether the instance's settings ask to run on an NVIDIA GPU (or,
        for a format that offloads, on any)."""
        return False

    @classmethod
    def gpu_runtime(cls) -> Optional[GPURuntime]:
        """What the format's installed runtime can use of a GPU; None for a
        format that never uses one. May import the runtime (runs off the
        event loop)."""
        return None

    @classmethod
    def check_runnable(cls, instance: ProviderInstanceModel) -> None:
        """Raise when this server can't run the instance as it is set up:
        asked before its files are downloaded."""

    @classmethod
    def close_model(cls, value: Any) -> None:
        """Release a loaded model's memory."""
        del value
        gc.collect()

    @classmethod
    async def loaded(cls, instance: ProviderInstanceModel) -> LoadedModel:
        """The instance's model in memory, downloaded and loaded if it is
        not yet, and pinned: nothing evicts or closes it until the caller
        passes it to ``LOADED_MODELS.release``."""
        found = LOADED_MODELS.pin(str(instance.id))
        if found is not None:
            return found
        await asyncio.to_thread(cls.check_runnable, instance)
        directory = await cls.ensure_files(instance)
        try:
            return await asyncio.to_thread(
                LOADED_MODELS.load,
                str(instance.id),
                instance.name,
                cls.name,
                lambda: cls.load_model(instance, directory),
                cls.close_model,
                True,
            )
        except (OSError, ValueError, RuntimeError) as exc:
            raise PermanentExternalError(
                f"{instance.name} could not be loaded: {type(exc).__name__}",
                provider=cls.name,
                cause=exc,
            ) from exc

    @classmethod
    async def run(cls, instance: ProviderInstanceModel, work: Callable[[Any], T]) -> T:
        """``work`` on the instance's loaded model, off the event loop and
        alone on that model, abandoned if it overruns its deadline.

        The model stays pinned from lookup until ``work`` returns, so no
        eviction or unload closes it in between. Whichever of the task and
        this call claims the pin first releases it: the task once its work
        is done (even after this call stopped waiting), or this call when
        the task never started."""
        budget = cls.timeout_seconds(instance) + DEADLINE_GRACE_SECONDS
        loaded = await cls.loaded(instance)
        claim = threading.Lock()

        def task() -> T:
            if not claim.acquire(blocking=False):
                raise TransientExternalError(
                    f"{instance.name} was abandoned before it started",
                    provider=cls.name,
                )
            try:
                with loaded.lock:
                    LOADED_MODELS.touch(loaded)
                    return work(loaded.value)
            finally:
                LOADED_MODELS.release(loaded)

        try:
            return await asyncio.wait_for(asyncio.to_thread(task), budget)
        except TimeoutError as exc:
            raise TransientExternalError(
                f"{instance.name} did not answer within {budget:g} seconds",
                provider=cls.name,
            ) from exc
        finally:
            if claim.acquire(blocking=False):
                LOADED_MODELS.release(loaded)

    @classmethod
    def plain_messages(
        cls,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]],
    ) -> List[Dict[str, str]]:
        """Checked neutral messages as ``{role, content}`` text turns: a
        local text model takes neither images nor tool calls."""
        if tools:
            raise cls.unsupported("tool calls")
        plain: List[Dict[str, str]] = []
        for message in messages:
            if message.get("images"):
                raise cls.unsupported("images")
            if message["role"] == "tool" or message.get("tool_calls"):
                raise cls.unsupported("tool calls")
            plain.append({"role": message["role"], "content": message["content"] or ""})
        return plain

    @classmethod
    async def continue_text(
        cls,
        instance: ProviderInstanceModel,
        prompt: str,
        max_tokens: Optional[int],
        temperature: Optional[float],
        params: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """``prompt`` continued as raw text: a :func:`completion_answer`
        (a local model takes no extra request fields)."""
        raise cls.unsupported("text completion")

    @classmethod
    async def download(cls, instance: ProviderInstanceModel) -> Dict[str, Any]:
        await cls.ensure_files(instance)
        return cls.describe(instance)

    @classmethod
    async def load(cls, instance: ProviderInstanceModel) -> Dict[str, Any]:
        LOADED_MODELS.release(await cls.loaded(instance))
        return cls.describe(instance)

    @classmethod
    async def unload(cls, instance: ProviderInstanceModel) -> Dict[str, Any]:
        await asyncio.to_thread(LOADED_MODELS.unload, str(instance.id))
        return cls.describe(instance)

    @classmethod
    def describe(cls, instance: ProviderInstanceModel) -> Dict[str, Any]:
        """The instance's model: what it is, and whether its files are here
        and it is in memory, or on its way there."""
        spec = cls.spec(instance)
        return {
            "id": str(instance.id),
            "name": instance.name,
            "provider": cls.name,
            "abilities": sorted(cls._abilities),
            "repo": spec.repo,
            "revision": spec.revision,
            "files": [f.path for f in spec.files],
            "downloaded": cls.files_present(instance),
            "loading": LOADED_MODELS.is_loading(str(instance.id)),
            "loaded": LOADED_MODELS.get(str(instance.id)) is not None,
        }


class AbstractLocalAIExtension(AbstractStaticExtension):
    """The abilities a local model format's extension offers over its
    models. ``model`` names one model instance (its name or id); without
    it a call goes to the first model in the rotation that can answer.
    Listing, downloading, loading and unloading models act for the user
    named by ``requester_id``, on the model instances that user can see.

    Named for the base extension so that defining it inspects that
    extension's folder; it is never registered (the loader matches a
    folder to the class of the same name in that folder's EXT_ module)."""

    name: ClassVar[str] = "local_ai"
    _env: ClassVar[Dict[str, Any]] = {}
    dependencies: ClassVar[Dependencies] = Dependencies([])
    _abilities: ClassVar[Set[str]] = {
        "check_requirements",
        "list_local_models",
        "download_model",
        "load_model",
        "unload_model",
        "chat",
        "generate_text",
        "complete_text",
        "embed",
    }

    @classmethod
    def on_initialize(cls) -> bool:
        """Refuse to boot without the packages this format runs on: they are
        imported on first use, so nothing else would say so until then."""
        missing = [
            r
            for r in package_requirements(cls.dependencies.pip)
            if r.required and not r.ok
        ]
        if missing:
            logger.error("%s can't run here: %s", cls.name, explain(missing))
            return False
        return super().on_initialize()

    @classmethod
    @ability("check_requirements")
    @off_loop
    def check_requirements(cls, requester_id: str) -> Dict[str, Any]:
        """What this format needs and whether this server has it: its
        packages, and a GPU its runtime can use (required once a model the
        user can see is set to run on it). What is missing says how to
        install it. ``ok`` is False when anything required is missing."""
        found = package_requirements(cls.dependencies.pip)
        if all(r.ok or not r.required for r in found):
            users: Dict[GPURuntime, List[str]] = {}
            for provider in cls._local_providers():
                runtime = provider.gpu_runtime()
                if runtime is not None:
                    users.setdefault(runtime, [])
            for provider, instance, _ in cls._visible_models(requester_id):
                runtime = provider.gpu_runtime()
                if runtime is not None and provider.wants_gpu(instance):
                    users[runtime].append(instance.name)
            found += [gpu_requirement(r, names) for r, names in users.items()]
        return {
            "ok": all(r.ok or not r.required for r in found),
            "requirements": [r.summary() for r in found],
        }

    @classmethod
    def _local_providers(cls) -> List[Type[AbstractLocalAIProvider]]:
        return [p for p in cls.providers if issubclass(p, AbstractLocalAIProvider)]

    @classmethod
    def _visible_models(
        cls, requester_id: str
    ) -> List[
        Tuple[Type[AbstractLocalAIProvider], ProviderInstanceModel, Dict[str, Any]]
    ]:
        """The model instances the user can use (the shared rule: visible,
        live, enabled, of one of these providers), each with its entry in
        ``instances_of``."""
        root = cls.root
        if root is None:
            return []
        entries = {entry["id"]: entry for entry in cls.instances_of(requester_id)}
        usable = usable_instances(
            root.model_registry,
            requester_id,
            list(entries),
            providers=cls._local_providers(),
        )
        return [(p, instance, entries[instance.id]) for p, instance in usable]

    @classmethod
    async def _call(
        cls,
        model: Optional[str],
        capability: str,
        method: str,
        *args: Any,
        requester_id: Optional[str] = None,
    ) -> Any:
        """Run ``method`` on the named ``model`` (an instance's id or name),
        looked up as ``requester_id`` so a user reaches only instances they
        can see (without it, as ROOT: the server's own work), else on any
        instance able to."""
        if model:
            return await cls.rotate_on_instance(
                model, method, *args, requester_id=requester_id
            )
        return await cls.rotate_capable(capability, method, *args)

    @classmethod
    @ability("list_local_models")
    @off_loop
    def list_local_models(cls, requester_id: str) -> List[Dict[str, Any]]:
        """The models of this format the user can see, with whether each is
        downloaded and loaded; one not (or wrongly) configured names why."""
        found = []
        for provider, instance, entry in cls._visible_models(requester_id):
            try:
                found.append(provider.describe(instance))
            except BaseExternalError as exc:
                found.append({**entry, "error": exc.message})
        return found

    @classmethod
    @ability("download_model")
    async def download_model(cls, requester_id: str, model: str) -> Dict[str, Any]:
        """Download a model's files ahead of its first use."""
        result: Dict[str, Any] = await cls.rotate_on_instance(
            model, "download", requester_id=requester_id
        )
        return result

    @classmethod
    @ability("load_model")
    async def load_model(cls, requester_id: str, model: str) -> Dict[str, Any]:
        """Load a model into memory ahead of its first use."""
        result: Dict[str, Any] = await cls.rotate_on_instance(
            model, "load", requester_id=requester_id
        )
        return result

    @classmethod
    @ability("unload_model")
    async def unload_model(cls, requester_id: str, model: str) -> Dict[str, Any]:
        """Release a model's memory; it loads again when next used."""
        result: Dict[str, Any] = await cls.rotate_on_instance(
            model, "unload", requester_id=requester_id
        )
        return result

    @classmethod
    @ability("chat")
    async def chat(
        cls,
        messages: List[Dict[str, Any]],
        max_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
        model: Optional[str] = None,
        requester_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """One chat turn over the ``ai`` extension's neutral message shape,
        answered as its chat answer."""
        result: Dict[str, Any] = await cls._call(
            model,
            CHAT,
            "chat",
            checked_messages(messages),
            None,
            max_tokens,
            checked_temperature(temperature),
            requester_id,
            requester_id=requester_id,
        )
        return result

    @classmethod
    @ability("generate_text")
    async def generate_text(
        cls,
        prompt: str,
        max_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
        model: Optional[str] = None,
        requester_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """A chat reply to one prompt: ``{text, model, usage}``."""
        answer = await cls.chat(
            [{"role": "user", "content": prompt}],
            max_tokens,
            temperature,
            model,
            requester_id,
        )
        return {
            "text": answer["message"]["content"] or "",
            "model": answer["model"],
            "usage": answer["usage"],
        }

    @classmethod
    @ability("complete_text")
    async def complete_text(
        cls,
        prompt: str,
        max_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
        model: Optional[str] = None,
        requester_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """``prompt`` continued as raw text, no chat template:
        ``{text, finish_reason, model, usage}``. A named ``model`` is one
        ``requester_id`` can see."""
        if not isinstance(prompt, str) or not prompt:
            raise InvalidInputExternalError("prompt is non-empty text")
        result: Dict[str, Any] = await cls._call(
            model,
            TEXT_COMPLETION,
            "continue_text",
            prompt,
            max_tokens,
            checked_temperature(temperature),
            requester_id=requester_id,
        )
        return result

    @classmethod
    @ability("embed")
    async def embed(
        cls,
        texts: List[str],
        model: Optional[str] = None,
        requester_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """An embedding vector per text: ``{embeddings, model, dimensions}``.
        A named ``model`` is one ``requester_id`` can see."""
        result: Dict[str, Any] = await cls._call(
            model,
            EMBEDDINGS,
            "embed",
            checked_texts(texts),
            requester_id=requester_id,
        )
        return result
