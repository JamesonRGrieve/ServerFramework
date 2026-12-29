# SPDX-License-Identifier: AGPL-3.0-or-later
from datetime import datetime
from typing import (
    Any,
    ClassVar,
    Dict,
    List,
    Optional,
    Type,
    get_type_hints,
)

from fastapi import APIRouter
from pydantic import BaseModel, Field
from sqlalchemy import Column, ForeignKey, String
from sqlalchemy.ext.declarative import declared_attr
from sqlalchemy.orm import relationship

from zephyrex.lib.Logging import logger
from zephyrex.lib.TypeUnions import is_optional
from zephyrex.pydantic2.util import (
    is_reference_field_name,
    reference_relationship_name,
    reference_target_model_name,
)
from zephyrex.pydantic2.manager_contract import ManagerContract


# Search model for string fields
class StringSearchModel(BaseModel):
    contains: Optional[str] | None = None
    equals: Optional[str] | None = None
    starts_with: Optional[str] | None = None
    ends_with: Optional[str] | None = None
    in_list: Optional[List[str]] | None = None


# Common Pydantic model mixins that match the SQLAlchemy mixins
class ApplicationModel(BaseModel):
    id: Optional[str] = Field(None, description="Unique identifier")
    created_at: Optional[datetime] = Field(None, description="Creation timestamp")
    created_by_user_id: Optional[str] = Field(
        None, description="ID of the user who created this record"
    )

    class Optional(BaseModel):
        id: Optional[str] | None = None
        created_at: Optional[datetime] | None = None
        created_by_user_id: Optional[str] | None = None

    class Search(BaseModel):
        id: Optional[StringSearchModel] | None = None
        created_at: Optional[datetime] | None = None
        created_by_user_id: Optional[StringSearchModel] | None = None


class UpdateMixinModel(BaseModel):
    updated_at: Optional[datetime] = Field(None, description="Last update timestamp")
    updated_by_user_id: Optional[str] = Field(
        None, description="ID of the user who last updated this record"
    )

    class Optional(BaseModel):
        updated_at: Optional[datetime] | None = None
        updated_by_user_id: Optional[str] | None = None

    class Search(BaseModel):
        updated_at: Optional[datetime] | None = None
        updated_by_user_id: Optional[StringSearchModel] | None = None


class ImageMixinModel(BaseModel):
    image_url: Optional[str] = Field(
        None, description="URL to the image for this record"
    )

    class Optional(BaseModel):
        image_url: Optional[str] = Field(None, description="Optional image URL")

    class Search(BaseModel):
        image_url: Optional[StringSearchModel] | None = None


class ParentMixinModel(BaseModel):
    parent_id: Optional[str] = Field(None, description="ID of the parent record")

    class Optional(BaseModel):
        parent_id: Optional[str] | None = None

    class Search(BaseModel):
        parent_id: Optional[StringSearchModel] | None = None


# Fix circular imports and handle parent relationship properly
class ParentRelationshipMixin:
    """Modified version of ParentMixin that sets up the self-reference correctly"""

    @declared_attr
    def parent_id(cls):
        return Column(
            String,
            ForeignKey(f"{cls.__tablename__}.id"),
            nullable=True,
            index=True,
            comment="ID of the parent record",
        )

    @declared_attr
    def parent(cls):
        return relationship(
            cls,
            remote_side=[cls.id],
            backref="children",
            primaryjoin=lambda: cls.id == cls.parent_id,
        )


# Legacy compatibility class
class ModelConverter:
    """
    Legacy utility class for backward compatibility.
    """

    @staticmethod
    def create_sqlalchemy_model(model, **kwargs):
        """Legacy method - use create_sqlalchemy_model function instead."""
        from zephyrex.pydantic2.registry import ModelRegistry
        from zephyrex.pydantic2.sqlalchemy.builder import create_sqlalchemy_model

        registry = ModelRegistry()
        return create_sqlalchemy_model(model, registry, **kwargs)

    @staticmethod
    def pydantic_to_dict(pydantic_obj: BaseModel) -> Dict[str, Any]:
        """
        Convert a Pydantic model instance to a dictionary suitable for SQLAlchemy.
        Removes any fields that don't belong in the SQLAlchemy model.

        Args:
            pydantic_obj: Pydantic model instance

        Returns:
            Dictionary with only the valid SQLAlchemy fields
        """
        # Handle both Pydantic v1 and v2
        try:
            if hasattr(pydantic_obj, "model_dump"):
                # Pydantic v2
                data = pydantic_obj.model_dump(exclude_unset=True)
            elif hasattr(pydantic_obj, "dict"):
                # Pydantic v1
                data = pydantic_obj.dict(exclude_unset=True)
            else:
                # Fallback
                data = {
                    k: v
                    for k, v in pydantic_obj.__dict__.items()
                    if not k.startswith("_")
                }
        except Exception as e:
            # Fallback if the methods fail
            data = {
                k: v for k, v in pydantic_obj.__dict__.items() if not k.startswith("_")
            }

        # Remove any fields that shouldn't be passed to SQLAlchemy
        # (like nested models or computed fields)
        keys_to_remove = []
        for key, value in data.items():
            if isinstance(value, BaseModel):
                keys_to_remove.append(key)
            elif isinstance(value, list) and value and isinstance(value[0], BaseModel):
                keys_to_remove.append(key)

        for key in keys_to_remove:
            del data[key]

        # Filter out PydanticUndefined values
        try:
            from pydantic_core import PydanticUndefined
        except ImportError:
            try:
                from pydantic.fields import PydanticUndefined
            except ImportError:
                PydanticUndefined = None  # type: ignore[assignment]

        if PydanticUndefined is not None:
            keys_to_remove = []
            for key, value in data.items():
                if value is PydanticUndefined:
                    keys_to_remove.append(key)

            for key in keys_to_remove:
                del data[key]

        return data

    @staticmethod
    def sqlalchemy_to_pydantic(
        sa_obj: Any, pydantic_class: Type[BaseModel]
    ) -> BaseModel:
        """
        Convert a SQLAlchemy model instance to a Pydantic model instance.

        Args:
            sa_obj: SQLAlchemy model instance
            pydantic_class: Target Pydantic model class

        Returns:
            Pydantic model instance
        """
        # Convert SQLAlchemy model to dict
        if hasattr(sa_obj, "__dict__"):
            # Extract data from SQLAlchemy model
            data = {}
            for key, value in sa_obj.__dict__.items():
                if not key.startswith("_"):
                    data[key] = value

            # Get model fields and provide default values
            try:
                # Initialize missing optional fields with None
                for field_name, field_type in get_type_hints(pydantic_class).items():
                    if field_name not in data and is_optional(field_type):
                        data[field_name] = None

                # Create Pydantic model instance based on version
                try:
                    if hasattr(pydantic_class, "model_validate"):
                        # Pydantic v2
                        return pydantic_class.model_validate(data)
                    elif hasattr(pydantic_class, "parse_obj"):
                        # Pydantic v1
                        return pydantic_class.parse_obj(data)
                    else:
                        # Direct instantiation
                        return pydantic_class(**data)
                except Exception as e:
                    # If the above fails, try direct instantiation
                    return pydantic_class(**data)
            except Exception as e:
                raise ValueError(
                    f"Failed to convert SQLAlchemy object to Pydantic: {str(e)}"
                )
        else:
            # Handle the case where sa_obj is already a dict
            try:
                if hasattr(pydantic_class, "model_validate"):
                    # Pydantic v2
                    return pydantic_class.model_validate(sa_obj)
                elif hasattr(pydantic_class, "parse_obj"):
                    # Pydantic v1
                    return pydantic_class.parse_obj(sa_obj)
                else:
                    # Direct instantiation
                    return pydantic_class(**sa_obj)
            except Exception as e:
                # If the above fails, try direct instantiation
                try:
                    return pydantic_class(**sa_obj)
                except Exception as nested_e:
                    raise ValueError(
                        f"Failed to convert dict to Pydantic: {str(e)}, nested error: {str(nested_e)}"
                    )


class DatabaseMixin:
    """
    Mixin for Pydantic models that provides access to corresponding SQLAlchemy models.

    This mixin adds a `.DB(declarative_base)` method that returns the SQLAlchemy model class
    that corresponds to the Pydantic model for the given declarative base. The SQLAlchemy
    model is generated automatically and cached per declarative base.

    Example:
        class UserModel(BaseModel, DatabaseMixin):
            name: str = Field(..., description="User's name")
            email: str = Field(..., description="User's email")

        # Access the SQLAlchemy model for a specific declarative base
        db_manager = model_registry.database_manager
        User = UserModel.DB(db_manager.Base)

        # Use it with SQLAlchemy
        with db_manager.get_session() as db:
            users = db.query(User).all()
    """

    # The BLL manager serving this model, bound after the manager is defined
    # (``UserModel.Manager = UserManager``); router generation reads it.
    Manager: ClassVar[Optional[Type[ManagerContract]]] = None

    @classmethod
    def _routed_manager(cls) -> Any:
        """The model's manager; LookupError when it serves no routes."""
        manager: Any = cls.Manager
        if manager is None or not hasattr(manager, "Router"):
            raise LookupError(f"{cls.__name__} has no manager that serves routes")
        return manager

    @classmethod
    def EP(cls, model_registry: Any) -> APIRouter:
        """The model's REST routes, as the app of ``model_registry`` serves
        them. Built once per registry."""
        manager = cls._routed_manager()
        routers: Dict[Any, APIRouter] = model_registry.__dict__.setdefault(
            "_model_routers", {}
        )
        if manager not in routers:
            routers[manager] = manager.Router(model_registry)
        return routers[manager]

    @classmethod
    def SDK(cls) -> Any:
        """The Python client class for the model's REST routes: the one
        ``sdk.SDKGenerator`` writes, so ``UserModel.SDK()(base_url, token)``
        has a method for each operation the routes serve."""
        from zephyrex.sdk.SDKGenerator import sdk_class_for

        return sdk_class_for(cls._routed_manager())

    @classmethod
    def DB(cls, declarative_base):
        """
        Get or create the SQLAlchemy model for this Pydantic model within the given declarative base.
        Automatically creates dependent models to ensure proper relationship resolution.

        Args:
            declarative_base: The SQLAlchemy declarative base to use

        Returns:
            The SQLAlchemy model class corresponding to this Pydantic model
        """
        from zephyrex.pydantic2.sqlalchemy.builder import create_sqlalchemy_model

        if declarative_base is None:
            raise ValueError("declarative_base cannot be None")

        # The hot path: every manager and permission filter asks for its
        # table class, and after the first call it is cached on the base.
        registry_key = f"{cls.__module__}.{cls.__name__}"
        pydantic_models = getattr(declarative_base, "_pydantic_models", None)
        if isinstance(pydantic_models, dict):
            cached = pydantic_models.get(registry_key)
            if cached is not None:
                return cached

        logger.debug(
            "DB method called for %s with declarative_base type: %s",
            cls.__name__,
            type(declarative_base),
        )

        # Validate that declarative_base is a proper class/type, not a mock or proxy
        if not hasattr(declarative_base, "__name__") and not hasattr(
            declarative_base, "__class__"
        ):
            logger.error(
                f"Invalid declarative_base object: {declarative_base}, type: {type(declarative_base)}"
            )
            raise ValueError(
                f"declarative_base must be a valid SQLAlchemy declarative base class, got {type(declarative_base)}"
            )

        if not isinstance(pydantic_models, dict):
            declarative_base._pydantic_models = {}

        # The model registry attached to the declarative base, else a new one
        # attached to it.
        model_registry = getattr(declarative_base, "_model_registry", None)
        if model_registry is None:
            from zephyrex.pydantic2.registry import ModelRegistry

            model_registry = ModelRegistry()
            model_registry.declarative_base = declarative_base
            # Attach it to the declarative base for future use
            try:
                setattr(declarative_base, "_model_registry", model_registry)
            except (TypeError, AttributeError) as e:
                logger.warning(
                    f"Could not attach model registry to declarative_base: {e}"
                )
                # Continue without attaching - we still have the model_registry locally

        # Before creating this model, ensure all its dependencies are created first
        cls._ensure_dependencies_created(declarative_base)

        # Create the SQLAlchemy model using the proper model registry
        sqlalchemy_model = create_sqlalchemy_model(
            cls, model_registry, base_model=declarative_base
        )

        # Store it in the declarative base registry
        # Ensure _pydantic_models is a proper dictionary before storing
        try:
            if not hasattr(declarative_base, "_pydantic_models") or not isinstance(
                getattr(declarative_base, "_pydantic_models", None), dict
            ):
                setattr(declarative_base, "_pydantic_models", {})
            getattr(declarative_base, "_pydantic_models")[
                registry_key
            ] = sqlalchemy_model
        except (TypeError, AttributeError) as e:
            logger.warning(
                f"Could not store model in declarative_base registry due to {e}. Proceeding without caching."
            )
            # If we can't store in the registry, that's okay - we'll just return the model without caching

        return sqlalchemy_model

    @classmethod
    def _ensure_dependencies_created(cls, declarative_base):
        """
        Ensure all dependent models are created in the same declarative base.
        This prevents SQLAlchemy relationship resolution errors.
        """
        from typing import get_type_hints

        # Get all reference fields from the model's inheritance chain
        dependency_models = set()

        for base in cls.__bases__:
            # Skip basic types and our own mixins
            if (
                base.__name__ in ["BaseModel", "DatabaseMixin"]
                or "Mixin" in base.__name__
            ):
                continue

            # Check for ReferenceModel classes (like UserReferenceModel, TeamReferenceModel)
            if hasattr(base, "__qualname__") and base.__qualname__.endswith(
                "ReferenceModel"
            ):
                try:
                    ref_fields = get_type_hints(base)
                    for field_name, field_type in ref_fields.items():
                        if is_reference_field_name(field_name):
                            entity_name = reference_relationship_name(field_name)
                            # Was ``entity_name.title()`` here -- which diverged
                            # from the builder's pascalcase for multi-word
                            # entities (user_team -> User_Team vs UserTeam). The
                            # SSOT unifies on pascalcase (#225).
                            entity_class_name = reference_target_model_name(field_name)

                            # Try to import and get the dependency model
                            try:
                                # Import from the same module as this model
                                module = __import__(
                                    cls.__module__, fromlist=[entity_class_name]
                                )
                                if hasattr(module, entity_class_name):
                                    dependency_model = getattr(
                                        module, entity_class_name
                                    )
                                    if hasattr(dependency_model, "DB") and hasattr(
                                        dependency_model, "model_fields"
                                    ):
                                        dependency_models.add(dependency_model)
                            except (ImportError, AttributeError):
                                # If we can't import the dependency, skip it
                                pass
                except Exception:
                    # If we can't get type hints, skip this base
                    pass

        # Create all dependency models first
        for dependency_model in dependency_models:
            try:
                dependency_model.DB(declarative_base)
            except Exception:
                # If creating a dependency fails, continue with others
                pass

    @classmethod
    def get_db_model(cls, declarative_base) -> Type:
        """
        Alias for DB() method for backward compatibility.

        Args:
            declarative_base: The SQLAlchemy declarative base to use

        Returns:
            The SQLAlchemy model class
        """
        return cls.DB(declarative_base)  # type: ignore[no-any-return]
