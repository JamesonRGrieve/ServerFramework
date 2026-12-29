# SPDX-License-Identifier: AGPL-3.0-or-later
"""
SDK handler generator for ``RouterMixin``-tagged BLL managers.

This module walks a registry of ``RouterMixin``-tagged manager classes and
emits one ``<Resource>SDK_generated.py`` file per resource. Generated files
follow the same ``ResourceConfig``-driven shape as the hand-authored handlers
in ``src/sdk/`` (e.g. ``UserSDK``, ``TeamSDK``) and expose the standard CRUD,
batch, and search surface via :class:`AbstractSDKHandler`.

Determinism contract:
    * Field order is alphabetical.
    * Imports are sorted.
    * No timestamps, random ids, or other non-deterministic content.
    * Two calls against the same registry produce byte-identical output.

The :func:`generate_sdk_handlers` function supports a ``check_only`` mode
that returns a list of ``(path, drift_kind)`` tuples for files whose on-disk
contents differ from the regenerated output, without writing to disk. This
is suitable for CI drift checks.

Versioning (Item 39)
--------------------
Each ``RouterMixin``-tagged manager carries a ``version`` ClassVar
(default ``"v1"``). When ``version != "v1"`` the generated SDK class name
gains a Pascal-cased version suffix (``"v2"`` -> ``UserV2SDK_generated``,
``"v2beta"`` -> ``UserV2BetaSDK_generated``) and every emitted method name
gains a lower-case ``_<version>`` suffix (``list_v2``, ``get_v2``, ...).
The default version (``v1``) is left untouched so existing generated files
remain byte-identical.

Generated files include the following metadata comments near the top:

    * ``# version: <version>`` — always emitted
    * ``# deprecated_in: <iso-8601>`` — when ``RouterMixin.deprecated_in`` is set
    * ``# sunset_in: <iso-8601>`` — when ``RouterMixin.sunset_in`` is set

Resource names, plurals and endpoints come from ``sdk.SDKModel``
(``describe_manager``), the same derivation the ``meta_sdk_*`` emitters use.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from types import ModuleType
from typing import Any, List, Tuple, Type

from zephyrex.lib import Naming

from zephyrex.sdk.SDKModel import (
    _is_router_mixin_manager,
    _iter_manager_classes,
    describe_manager,
)


def _version_suffix_for(version: str) -> str:
    """Pascal-cased version suffix used in generated class / file names.

    Returns the empty string for the default ``v1`` so existing output is
    preserved byte-for-byte. For other versions a deterministic
    Pascal-cased token is produced (``"v2"`` -> ``"V2"``,
    ``"v2beta"`` -> ``"V2Beta"``, ``"v2_beta"`` -> ``"V2Beta"``).
    """
    if not version or version == "v1":
        return ""
    cleaned = version.replace("-", "_")
    if "_" in cleaned:
        parts = [p for p in cleaned.split("_") if p]
    else:
        # Split on the leading vN... numeric chunk so trailing alpha
        # ("beta", "alpha", ...) becomes its own pascalcase token.
        parts = []
        idx = 0
        if cleaned and cleaned[0].lower() == "v":
            num_end = 1
            while num_end < len(cleaned) and cleaned[num_end].isdigit():
                num_end += 1
            if num_end > 1:
                parts.append(cleaned[:num_end])
                idx = num_end
        if idx < len(cleaned):
            parts.append(cleaned[idx:])
        if not parts:
            parts = [cleaned]
    return "".join(p[:1].upper() + p[1:].lower() for p in parts if p)


def _method_version_suffix_for(version: str) -> str:
    """Lower-case method-name suffix (``""`` for default ``v1``)."""
    if not version or version == "v1":
        return ""
    return f"_{version}"


def _sdk_class_name_for(resource_name: str, version: str = "v1") -> str:
    """Generated SDK class name (PascalCase + version suffix + ``SDK``)."""
    return f"{Naming.pascalcase(resource_name)}" f"{_version_suffix_for(version)}SDK"


def _sdk_filename_for(resource_name: str, version: str = "v1") -> str:
    """Generated file name (PascalCase + version suffix + ``SDK_generated.py``)."""
    return (
        f"{Naming.pascalcase(resource_name)}"
        f"{_version_suffix_for(version)}SDK_generated.py"
    )


def generate_sdk_handler_for(manager_cls: Type) -> str:
    """Generate the source text of an SDK handler for one manager class.

    The output is deterministic: imports are sorted, field configuration
    uses alphabetically ordered keyword arguments, and no timestamps or
    random identifiers appear. The generated module declares a single
    ``<Resource>SDK`` class extending ``AbstractSDKHandler`` and exposes
    ``list``, ``get``, ``create``, ``update``, ``delete``, ``batch_create``,
    ``batch_update``, ``batch_delete``, and ``search`` operations through
    a ``ResourceConfig`` block.
    """
    if not _is_router_mixin_manager(manager_cls):
        raise TypeError(f"{manager_cls!r} is not a RouterMixin-tagged manager class")

    resource = describe_manager(manager_cls)
    resource_name = resource.name
    resource_name_plural = resource.name_plural
    endpoint = resource.endpoint
    version = resource.version
    deprecated_in = resource.deprecated_in
    sunset_in = resource.sunset_in
    method_suffix = _method_version_suffix_for(version)
    class_name = _sdk_class_name_for(resource_name, version)
    manager_qualname = resource.manager_qualname

    imports = sorted(
        [
            "from typing import Any, Dict, List, Optional",
            "from zephyrex.sdk.AbstractSDKHandler import AbstractSDKHandler, ResourceConfig",
        ]
    )

    supports_batch = any(
        resource.serves(op) for op in ("batch_create", "batch_update", "batch_delete")
    )
    config_kwargs = sorted(
        [
            f'name="{resource_name}"',
            f'name_plural="{resource_name_plural}"',
            f'endpoint="{endpoint}"',
            f"supports_batch={supports_batch}",
            f"supports_search={resource.serves('search')}",
        ]
    )
    config_kwargs_block = ",\n                ".join(config_kwargs)

    manager_attr = resource_name_plural

    lines: List[str] = []
    lines.append('"""')
    lines.append(f"Auto-generated SDK handler for {manager_cls.__name__}.")
    lines.append("")
    lines.append("This file is generated by ``sdk.SDKGenerator``. Do not edit by hand;")
    lines.append("regenerate via ``generate_sdk_handlers`` (see Item 25).")
    lines.append("")
    lines.append(f"Source manager: ``{manager_qualname}``")
    lines.append('"""')
    lines.append("")
    # Item 39 — emit version + deprecation metadata as comments.
    # To preserve byte-identical output for the default ``v1`` case
    # (existing behavior), the version comment is only emitted when
    # ``version != "v1"`` *or* when deprecation / sunset metadata is
    # present. Deprecation / sunset comments are emitted whenever the
    # corresponding ClassVars are set, regardless of version.
    metadata_lines: List[str] = []
    if version != "v1":
        metadata_lines.append(f"# version: {version}")
    if deprecated_in:
        metadata_lines.append(f"# deprecated_in: {deprecated_in}")
    if sunset_in:
        metadata_lines.append(f"# sunset_in: {sunset_in}")
    if metadata_lines:
        # When deprecation/sunset are present without a version override,
        # still emit the version line so the comment block is self-describing.
        if (
            version == "v1"
            and metadata_lines
            and not metadata_lines[0].startswith("# version:")
        ):
            metadata_lines.insert(0, f"# version: {version}")
        for line in metadata_lines:
            lines.append(line)
        lines.append("")
    for imp in imports:
        lines.append(imp)
    lines.append("")
    lines.append("")
    lines.append(f"class {class_name}(AbstractSDKHandler):")
    lines.append(f'    """Generated SDK for ``{resource_name}`` resources."""')
    lines.append("")
    lines.append("    def _configure_resources(self) -> Dict[str, ResourceConfig]:")
    lines.append("        return {")
    lines.append(f'            "{manager_attr}": ResourceConfig(')
    lines.append(f"                {config_kwargs_block},")
    lines.append("            ),")
    lines.append("        }")
    lines.append("")
    lines.extend(_method_lines(resource, manager_attr, method_suffix))

    return "\n".join(lines)


@lru_cache(maxsize=None)
def sdk_class_for(manager_cls: Type) -> Any:
    """The client class :func:`generate_sdk_handler_for` writes for the
    manager, loaded without a file (``Model.SDK()``)."""
    source = generate_sdk_handler_for(manager_cls)
    resource = describe_manager(manager_cls)
    name = _sdk_class_name_for(resource.name, resource.version)
    module = ModuleType(f"zephyrex.sdk.generated.{name}")
    exec(compile(source, f"<generated {name}>", "exec"), module.__dict__)
    return getattr(module, name)


def _method_lines(resource: Any, manager_attr: str, method_suffix: str) -> List[str]:
    """The handler's methods: one per operation the resource really serves
    (``SDKModel.operations_for``), so a generated client has no method that
    could only answer 404 or 405."""
    name = resource.name
    plural = resource.name_plural
    endpoint = resource.endpoint
    manager = f'getattr(self, "{manager_attr}")'
    blocks: List[List[str]] = []
    if resource.serves("list"):
        blocks.append(
            [
                f"    def list{method_suffix}(",
                "        self,",
                "        offset: int = 0,",
                "        limit: int = 100,",
                "        next_token: Optional[str] = None,",
                "        fields: Optional[List[str]] = None,",
                "        include_deleted: bool = False,",
                "        **filters: Any,",
                "    ) -> Dict[str, Any]:",
                f'        """List ``{plural}`` with pagination. ``include_deleted``',
                '        (ROOT only) lists soft-deleted ones too."""',
                "        params: Dict[str, Any] = dict(filters)",
                '        params["offset"] = offset',
                '        params["limit"] = limit',
                '        params["include_deleted"] = include_deleted',
                "        if next_token is not None:",
                '            params["next_token"] = next_token',
                "        if fields is not None:",
                '            params["fields"] = ",".join(fields)',
                f"        return {manager}.list(**params)",
            ]
        )
    if resource.serves("changes"):
        blocks.append(
            [
                f"    def changes{method_suffix}(",
                "        self,",
                "        since: Optional[str] = None,",
                "        after: Optional[str] = None,",
                "        limit: Optional[int] = None,",
                "    ) -> Dict[str, Any]:",
                f'        """``{plural}`` changed at or after ``since``, oldest first;',
                '        pass the previous page\'s ``next`` as ``after``."""',
                f"        return {manager}.changes(since=since, after=after, limit=limit)",
            ]
        )
    if resource.serves("get"):
        blocks.append(
            [
                f"    def get{method_suffix}(",
                "        self,",
                "        resource_id: str,",
                "        fields: Optional[List[str]] = None,",
                "        include_deleted: bool = False,",
                "    ) -> Dict[str, Any]:",
                f'        """Get a single ``{name}`` by id. ``include_deleted`` (ROOT',
                '        only) answers a soft-deleted one with its tombstone."""',
                f"        manager = {manager}",
                "        if fields is None:",
                "            return manager.get(resource_id, include_deleted=include_deleted)",
                '        query: Dict[str, Any] = {"fields": ",".join(fields)}',
                "        if include_deleted:",
                '            query["include_deleted"] = "true"',
                "        return self._request(",
                '            "GET",',
                f'            f"{endpoint}/{{resource_id}}",',
                "            query_params=query,",
                f'            resource_name="{name}",',
                "        )",
            ]
        )
    if resource.serves("create"):
        blocks.append(
            [
                f"    def create{method_suffix}(self, data: Dict[str, Any]) -> Dict[str, Any]:",
                f'        """Create a new ``{name}``."""',
                f"        return {manager}.create(data)",
            ]
        )
    if resource.serves("update"):
        blocks.append(
            [
                f"    def update{method_suffix}(",
                "        self,",
                "        resource_id: str,",
                "        updates: Dict[str, Any],",
                "        if_match: Optional[str] = None,",
                "    ) -> Dict[str, Any]:",
                f'        """Update an existing ``{name}``, at the version ``if_match``',
                '        names (the ETag its GET answered with)."""',
                f"        return {manager}.update(resource_id, updates, if_match=if_match)",
            ]
        )
    if resource.serves("delete"):
        blocks.append(
            [
                f"    def delete{method_suffix}(",
                "        self, resource_id: str, if_match: Optional[str] = None",
                "    ) -> None:",
                f'        """Delete a ``{name}`` by id, at the version ``if_match`` names."""',
                f"        {manager}.delete(resource_id, if_match=if_match)",
            ]
        )
    if resource.serves("search"):
        blocks.append(
            [
                f"    def search{method_suffix}(",
                "        self,",
                "        criteria: Dict[str, Any],",
                "        offset: int = 0,",
                "        limit: int = 100,",
                "        next_token: Optional[str] = None,",
                "        fields: Optional[List[str]] = None,",
                "        include_deleted: bool = False,",
                "    ) -> Dict[str, Any]:",
                f'        """Search ``{plural}``."""',
                "        query: Dict[str, Any] = {}",
                "        if next_token is not None:",
                '            query["next_token"] = next_token',
                "        if fields is not None:",
                '            query["fields"] = ",".join(fields)',
                f"        return {manager}.search(",
                "            criteria,",
                "            offset=offset,",
                "            limit=limit,",
                "            include_deleted=include_deleted,",
                "            **query,",
                "        )",
            ]
        )
    if resource.serves("batch_create"):
        blocks.append(
            [
                f"    def batch_create{method_suffix}(self, items: List[Dict[str, Any]]) -> Dict[str, Any]:",
                f'        """Create multiple ``{plural}`` in one call."""',
                f"        return {manager}.batch_create(items)",
            ]
        )
    if resource.serves("batch_update"):
        blocks.append(
            [
                f"    def batch_update{method_suffix}(",
                "        self,",
                "        updates: Dict[str, Any],",
                "        resource_ids: List[str],",
                "        if_match: Optional[str] = None,",
                "    ) -> Dict[str, Any]:",
                f'        """Update multiple ``{plural}`` in one call; ``if_match``',
                '        names every row\'s version."""',
                f"        return {manager}.batch_update(",
                "            updates, resource_ids, if_match=if_match",
                "        )",
            ]
        )
    if resource.serves("batch_delete"):
        blocks.append(
            [
                f"    def batch_delete{method_suffix}(",
                "        self, resource_ids: List[str], if_match: Optional[str] = None",
                "    ) -> Dict[str, Any]:",
                f'        """Delete multiple ``{plural}`` in one call; ``if_match``',
                '        names every row\'s version."""',
                f"        return {manager}.batch_delete(resource_ids, if_match=if_match)",
            ]
        )
    for operation in resource.operations:
        if operation.custom:
            blocks.append(_custom_method_lines(resource, operation, method_suffix))
    lines: List[str] = []
    for block in blocks:
        lines.extend(block)
        lines.append("")
    return lines


def _custom_method_lines(
    resource: Any, operation: Any, method_suffix: str
) -> List[str]:
    """A manager's own ``@custom_route``: its path parameters as arguments,
    its input model's fields as ``body``, any query parameters as keywords,
    and on a write the version it is based on, sent as ``If-Match``."""
    path = f"{resource.endpoint}{operation.path_suffix}"
    params = [f"        {name}: str," for name in operation.path_params]
    takes_body = bool(operation.body)
    writes = operation.http_method != "GET"
    signature = [f"    def {operation.name}{method_suffix}(", "        self,", *params]
    if takes_body:
        signature.append("        body: Dict[str, Any],")
    if writes:
        signature.append("        if_match: Optional[str] = None,")
    signature.append("        **query: Any,")
    signature.append("    ) -> Dict[str, Any]:")
    headers = '{"If-Match": if_match} if if_match else None' if writes else "None"
    return [
        *signature,
        f'        """``{operation.http_method} {path}``."""',
        "        return self._request(",
        f'            "{operation.http_method}",',
        f'            f"{path}",',
        f"            data={'body' if takes_body else 'None'},",
        "            query_params=query or None,",
        f"            headers={headers},",
        f'            resource_name="{resource.name}",',
        "        )",
    ]


def _path_for(manager_cls: Type, output_dir: Path) -> Path:
    resource = describe_manager(manager_cls)
    return output_dir / _sdk_filename_for(resource.name, resource.version)


def generate_sdk_handlers(
    registry: Any,
    output_dir: Path,
    check_only: bool = False,
) -> List[Any]:
    """Generate ``<Resource>SDK_generated.py`` for each manager in ``registry``.

    Args:
        registry: A registry (or any iterable) yielding ``RouterMixin``-tagged
            manager classes. See :func:`_iter_manager_classes` for the
            accepted shapes.
        output_dir: Directory to emit generated files into. Created if it
            does not exist (when not in ``check_only`` mode).
        check_only: If ``True``, no files are written. Returns a list of
            ``(path, drift_kind)`` tuples — ``drift_kind`` is one of
            ``"missing"`` (file is absent) or ``"modified"`` (file exists
            but differs byte-for-byte from the freshly generated output).

    Returns:
        When ``check_only`` is ``False``: a sorted list of :class:`Path`
        objects pointing at the files that were written.
        When ``check_only`` is ``True``: a sorted list of
        ``(Path, drift_kind)`` tuples for files that drift; an empty list
        means the on-disk files match the registry.
    """
    output_dir = Path(output_dir)
    managers = _iter_manager_classes(registry)

    if not check_only:
        output_dir.mkdir(parents=True, exist_ok=True)

    results: List[Any] = []
    drifts: List[Tuple[Path, str]] = []

    for manager_cls in managers:
        path = _path_for(manager_cls, output_dir)
        content = generate_sdk_handler_for(manager_cls)

        if check_only:
            if not path.exists():
                drifts.append((path, "missing"))
                continue
            existing = path.read_text(encoding="utf-8")
            if existing != content:
                drifts.append((path, "modified"))
            continue

        path.write_text(content, encoding="utf-8")
        results.append(path)

    if check_only:
        drifts.sort(key=lambda item: str(item[0]))
        return drifts

    results.sort(key=str)
    return results
