# SPDX-License-Identifier: AGPL-3.0-or-later
"""Filesystem model discovery and import for ModelRegistry.

Extracted from ModelRegistry (#226): this collaborator owns the "discover &
import modules" concern -- scanning scopes for ``<file_type>_*`` modules and
importing them in discovery order -- separate from the registry's "register &
bind models" concern. Each module's own imports load what it depends on.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from zephyrex.lib.Logging import logger
from zephyrex.lib.Paths import (
    extension_roots as _extension_roots,
    find_extension_dir as _find_extension_dir,
    src_dir as _resolve_src_dir,
)


def _missing_extension(name: str) -> Exception:
    """A boot that enables an extension no root holds stops here, naming it
    and every directory searched (the consumer's roots, then the bundled
    one), rather than starting without it."""
    from zephyrex import StartupError

    searched = [str(root) for root in _extension_roots()]
    searched.append(str(Path(_resolve_src_dir()) / "extensions"))
    return StartupError(
        f"Enabled extension {name!r} was not found in any extensions root: "
        + ", ".join(searched)
        + " (check APP_EXTENSIONS and EXTENSIONS_PATH)"
    )


class ScopedModuleImporter:
    """Discovers and imports ``<file_type>_*`` modules in discovery order.

    Holds the per-registry ``imports`` cache so repeated scoped imports with the
    same (file_type, scopes) are served from cache, exactly as before.
    """

    def __init__(self, cache: Any) -> None:
        self._cache = cache

    def _scoped_import(
        self, file_type="DB", scopes=["database", "extensions"], clean=False
    ):
        """
        Private method to import every ``<file_type>_*`` module of the scopes.
        This functionality was moved from lib.Import to be contained within ModelRegistry.

        Args:
            file_type: Prefix of the file name (e.g., "DB" for files starting with "DB_")
            scopes: List of relative module paths to search for files
            clean: If True, bypass cache and force fresh import

        Returns:
            tuple: (imported_modules, import_errors)
        """
        import glob
        import importlib
        import os
        import sys

        from sqlalchemy.orm import configure_mappers

        from zephyrex.lib.Environment import env

        # The "extensions" scope expands to the enabled extensions, looked up
        # under the active extensions root, so both belong in the cache key:
        # otherwise a change to either would be answered with a stale list.
        enabled_extensions = [
            ext.strip() for ext in env("APP_EXTENSIONS").split(",") if ext.strip()
        ]
        scoped_import_cache_key = (
            file_type,
            tuple(sorted(scopes)),
            tuple(sorted(enabled_extensions)),
            tuple(str(root) for root in _extension_roots()),
        )

        # Return cached result if available and not forcing clean
        if not clean and scoped_import_cache_key in self._cache:
            logger.debug(
                "Using cached scoped_import result for %s", scoped_import_cache_key
            )
            return self._cache[scoped_import_cache_key]

        # Get the source directory
        src_dir = _resolve_src_dir()

        # Dictionary to store files by scope
        files_by_scope = {}

        # Track already imported modules to prevent duplicates
        already_imported_modules = set()
        for module_name in sys.modules:
            if (
                module_name.startswith("zephyrex.database.DB_")
                or module_name.startswith("zephyrex.extensions.")
                or module_name.startswith("extensions.")
            ):
                already_imported_modules.add(module_name)
                logger.debug(f"Module already imported: {module_name}")

        # Expand "extensions" scope to include only enabled extension subdirectories
        expanded_scopes = []
        for scope in scopes:
            if scope == "extensions":
                if enabled_extensions:
                    logger.debug(
                        f"Only importing from enabled extensions: {enabled_extensions}"
                    )

                    # Include enabled extension directories: the consumer's
                    # extensions roots in order, then the bundled extensions
                    # inside the framework package.
                    for ext_name in enabled_extensions:
                        if not _find_extension_dir(ext_name).is_dir():
                            raise _missing_extension(ext_name)
                        expanded_scopes.append(f"extensions.{ext_name}")
                else:
                    logger.debug(
                        "No APP_EXTENSIONS configured, skipping extension imports"
                    )
            else:
                expanded_scopes.append(scope)

        # Always ensure core database models are imported first when dealing with extensions
        contains_extensions = any(
            scope.startswith("extensions") for scope in expanded_scopes
        )
        if contains_extensions and "database" not in expanded_scopes:
            logger.debug(
                "Adding database scope to ensure core models are imported for extensions"
            )
            expanded_scopes.insert(0, "database")

        # Find all Python files with the specified prefix in all scopes
        for scope in expanded_scopes:
            # Convert module path to directory path. For extension scopes,
            # check the consumer's extensions_path first, then fall back
            # to the bundled extensions inside the framework package.
            scope_parts = scope.split(".")
            scope_dir = os.path.join(src_dir, *scope_parts)
            if scope.startswith("extensions.") and not os.path.isdir(scope_dir):
                ext_name = scope_parts[1] if len(scope_parts) > 1 else ""
                consumer_dir = str(_find_extension_dir(ext_name))
                if os.path.isdir(consumer_dir):
                    scope_dir = consumer_dir

            # Create the pattern for files with the specified prefix
            files_pattern = os.path.join(scope_dir, f"{file_type}_*.py")

            # Get all matching files
            all_files = glob.glob(files_pattern)

            # Also discover package-form modules: a ``{file_type}_*`` directory
            # that is a Python package (has an ``__init__.py``). A decomposed
            # module (e.g. ``logic/BLL_Auth/``) is a directory, so the flat file
            # glob above no longer sees it; importing its ``__init__`` — which
            # re-exports the package's models/managers — makes discovery bind
            # them exactly as it did for the single-file form.
            all_files += [
                os.path.join(entry, "__init__.py")
                for entry in glob.glob(os.path.join(scope_dir, f"{file_type}_*"))
                if os.path.isdir(entry)
                and os.path.isfile(os.path.join(entry, "__init__.py"))
            ]

            # Filter out test files
            matching_files = [
                f for f in all_files if not os.path.basename(f).endswith("_test.py")
            ]

            if matching_files:
                files_by_scope[scope] = matching_files
                logger.debug(
                    f"Found {len(matching_files)} {file_type} files in {scope}"
                )

        if not files_by_scope:
            logger.debug(
                f"No {file_type} files found in any of the specified scopes: {scopes}"
            )
            return [], []

        # Track imported modules and errors
        imported_modules = []
        import_errors = []

        # Import in discovery order: each scope in turn, its files in glob
        # order. A model file's own imports pull in whatever it depends on,
        # so no ordering beyond that is needed.
        for scope, file_path in (
            (scope, file_path)
            for scope, files in files_by_scope.items()
            for file_path in files
        ):
            # Module names are made canonical (rooted at ``zephyrex.``)
            # so they collide-merge with Python's normal package machinery
            # rather than registering a parallel duplicate that re-defines
            # SQLAlchemy tables on the shared ``Base.metadata``. A
            # package-form module is matched via its ``__init__.py``; its
            # module name is the package directory, not "__init__".
            if os.path.basename(file_path) == "__init__.py":
                stem = os.path.basename(os.path.dirname(file_path))
            else:
                stem = os.path.basename(file_path)[:-3]
            module_name = (
                f"zephyrex.{scope}.{stem}"
                if not scope.startswith("zephyrex.")
                else f"{scope}.{stem}"
            )

            # Skip this module if it's already imported
            if module_name in already_imported_modules:
                logger.debug(f"Skipping already imported module: {module_name}")
                imported_modules.append(module_name)
                continue

            try:
                logger.debug(f"Importing {module_name}")

                # Check if core module is attempting to be re-imported
                if (
                    "zephyrex.database.DB_" in module_name
                    and module_name in sys.modules
                ):
                    logger.debug(f"Reusing already imported core module: {module_name}")
                    module = sys.modules[module_name]
                elif module_name.startswith(
                    "zephyrex.extensions."
                ) or module_name.startswith("extensions."):
                    # Item 61: route extension imports through the
                    # canonical loader so they work for out-of-tree
                    # extension trees and register under both legacy
                    # and synthesized names.
                    from zephyrex.extensions.ExtensionLoader import (
                        load_extension_module,
                    )

                    parts = module_name.split(".")
                    # Canonical form is ``zephyrex.extensions.<ext_name>.<file_stem>``;
                    # the legacy alias is ``extensions.<ext_name>.<file_stem>``.
                    # Pick the index of "extensions" so the same code path
                    # handles either prefix.
                    if "extensions" in parts:
                        ext_idx = parts.index("extensions")
                    else:
                        ext_idx = 0
                    if len(parts) >= ext_idx + 3:
                        ext_name = parts[ext_idx + 1]
                        file_stem = parts[-1]
                        extensions_root = str(_find_extension_dir(ext_name).parent)
                        module = load_extension_module(
                            extensions_root, ext_name, file_stem
                        )
                    else:
                        spec = importlib.util.spec_from_file_location(
                            module_name, file_path
                        )
                        module = importlib.util.module_from_spec(spec)
                        sys.modules[module_name] = module
                        spec.loader.exec_module(module)
                else:
                    # If Python's normal package machinery already loaded
                    # this module (e.g. an earlier module body did
                    # ``from zephyrex.logic.BLL_X import Y``),
                    # reuse that instance rather than re-loading via
                    # spec_from_file_location — re-loading would re-execute
                    # the module body and double-register SQLAlchemy
                    # tables on the shared ``Base.metadata``.
                    if module_name in sys.modules:
                        logger.debug(f"Reusing already imported module: {module_name}")
                        module = sys.modules[module_name]
                    elif os.path.basename(file_path) == "__init__.py":
                        # Package-form BLL module (e.g. ``logic/BLL_Auth/``):
                        # import through normal package machinery so the
                        # package ``__path__`` and its submodule imports resolve
                        # — ``spec_from_file_location`` on an ``__init__`` would
                        # not set up the package search path.
                        module = importlib.import_module(module_name)
                    else:
                        spec = importlib.util.spec_from_file_location(
                            module_name, file_path
                        )
                        module = importlib.util.module_from_spec(spec)
                        sys.modules[module_name] = module
                        spec.loader.exec_module(module)

                # Register this module as imported
                already_imported_modules.add(module_name)

                # Tag tables with their module path for filtering in migrations
                for attr_name in dir(module):
                    attr = getattr(module, attr_name)
                    # Look for SQLAlchemy Table or declarative model classes
                    if hasattr(attr, "__tablename__") and hasattr(attr, "__table__"):
                        # Add module_path to table.info
                        table = getattr(attr, "__table__")
                        if "info" not in table.__dict__:
                            table.info = {}
                        table.info["module_path"] = module_name

                        # Ensure bidirectional relationship between table and class
                        if not hasattr(table, "class_") or table.class_ is None:
                            table.class_ = attr
                            logger.debug(
                                f"Set class_ attribute for table {attr.__tablename__} to {attr}"
                            )

                imported_modules.append(module_name)
                logger.debug(f"Successfully imported {module_name}")

            except Exception as e:
                import_errors.append((file_path, str(e)))
                logger.error(f"Error importing {file_path}: {e}")

        # Log summary
        if import_errors:
            error_details = []
            for file_path, error in import_errors:
                error_details.append(f"  {file_path}: {error}")

            error_message = (
                f"Failed to import {len(import_errors)} model files:\n"
                + "\n".join(error_details)
            )
            logger.error(error_message)
            raise ImportError(error_message)

        # Configure mappers to resolve any remaining issues
        try:
            configure_mappers()
        except Exception as e:
            logger.error(f"Error configuring mappers: {e}")

        # Cache the result for future use
        result = (imported_modules, import_errors)
        self._cache[scoped_import_cache_key] = result
        logger.debug("Cached scoped_import result for %s", scoped_import_cache_key)

        return result
