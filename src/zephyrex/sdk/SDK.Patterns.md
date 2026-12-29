# SDK Patterns

This document outlines SDK-specific design patterns and conventions.

> **Common Patterns**: For CRUD model patterns, error handling, and configuration patterns shared across all layers, see [Framework.md](../Framework.md#common-patterns-across-layers).

## Architecture

The SDK follows a modular design pattern with these key components:

- **AbstractSDKHandler**: Base class for all SDK handlers providing HTTP functionality
- **SDK**: Central entry point that instantiates and provides access to all modules
- **Module handlers**: Specialized classes for different API domains (Auth, Providers, Extensions, etc.)

```
SDK (main entry point)
├── AbstractSDKHandler (base functionality)
│   ├── AuthSDK (authentication and user management)
│   ├── ProvidersSDK (provider management)
│   └── ExtensionsSDK (extension management)
└── ... (other modules)
```

## From a model

Everything about a resource is reachable from its model:

| | |
|---|---|
| `NoteModel.DB(base)` | Its table |
| `NoteModel.Manager` | Its manager |
| `NoteModel.Network` | Its request and response bodies |
| `NoteModel.EP(model_registry)` | Its REST routes (a FastAPI router) |
| `NoteModel.SDK()` | Its client class: `NoteModel.SDK()(base_url, token=...).list()` |

`EP` and `SDK` raise `LookupError` when the model's manager serves no routes. `SDK()` is what `SDKGenerator` writes, with a method for each operation the routes serve; custom routes aren't in it.

## Naming Conventions

- Main SDK class: `SDK`
- Module handlers: `<Module>SDK` (e.g., `AuthSDK`, `ProvidersSDK`)
- Test classes: `Test<Module>SDK` (e.g., `TestAuthSDK`)
- Exception classes: `<ExceptionType>Error` (e.g., `AuthenticationError`)

## Request Pattern

All API requests follow this common pattern:

```python
def some_action(self, param1, param2, **kwargs):
    """Docstring with clear description.
    
    Args:
        param1: Description
        param2: Description
        **kwargs: Additional parameters
        
    Returns:
        Description of return value
        
    Raises:
        ExceptionType: When this happens
    """
    endpoint = f"/v1/resource/{param1}"
    
    data = {
        "resource_name": {
            "field1": param1,
            "field2": param2,
            **kwargs
        }
    }
    
    return self.post(endpoint, data, resource_name="resource_name")
```

## Error Handling

The SDK uses specialized exception classes for different error types:

- `SDKException`: Base exception class for all SDK errors
- `AuthenticationError`: Authentication-related errors
- `ResourceNotFoundError`: When a requested resource doesn't exist
- `ValidationError`: For input validation errors
- `ResourceConflictError`: When creating a resource that already exists or other conflicts

Example error handling:

```python
try:
    result = sdk.auth.login(email="user@example.com", password="password")
except AuthenticationError as e:
    logger.debug(f"Authentication failed: {e.message}")
    logger.debug(f"Status code: {e.status_code}")
    logger.debug(f"Details: {e.details}")
except SDKException as e:
    logger.debug(f"General SDK error: {e.message}")
```

## Authentication

The SDK supports these authentication methods:

1. JWT token authentication:
   ```python
   sdk = SDK(base_url="https://api.example.com", token="your-jwt-token")
   ```

2. API key authentication:
   ```python
   sdk = SDK(base_url="https://api.example.com", api_key="your-api-key")
   ```

3. Login with credentials:
   ```python
   sdk = SDK(base_url="https://api.example.com")
   sdk.login(email="user@example.com", password="password")
   ```

## Response Format

All API responses follow a consistent format matching the backend API:

1. Single resource response:
   ```python
   {
       "resource_name": {
           "id": "...",
           "field1": "value1",
           "field2": "value2",
           ...
       }
   }
   ```

2. Multiple resources response:
   ```python
   {
       "resource_names": [
           {
               "id": "...",
               "field1": "value1",
               ...
           },
           ...
       ]
   }
   ```

## Resource Operations

For each resource type, the SDK typically provides these operations:

1. **Create**: `create_resource()`
2. **Get**: `get_resource()`
3. **List**: `list_resources()`
4. **Update**: `update_resource()`
5. **Delete**: `delete_resource()`
6. **Search**: `search_resources()`

Additionally, resources may have custom actions like:
- `install_extension()`
- `uninstall_extension()`
- `revoke_all_invitations()`

## Endpoint Path Conventions

SDK endpoint paths are derived from BLL manager `prefix` class variables. Common patterns:

- **Core resources**: `/v1/{resource}` (e.g., `/v1/user`, `/v1/provider`)
- **Resource instances**: `/v1/{resource}/instance` (e.g., `/v1/provider/instance`)
- **Extension abilities**: `/v1/extension/ability/{provider}` (extension-centric, not provider-centric)

**Note**: Provider ability endpoints follow an extension-centric naming convention where the path is `/v1/extension/ability/provider` rather than `/v1/provider/ability`. This reflects the architectural relationship where abilities are defined by extensions and implemented by providers.

## Pagination

List operations support pagination parameters:

```python
results = sdk.module.list_resources(
    offset=0,    # Starting position
    limit=100,   # Maximum number of items
    sort_by="name",  # Field to sort by
    sort_order="asc"  # Sort direction
)
```

## Including Related Entities

Some endpoints support including related entities:

```python
user = sdk.auth.get_user(user_id="123", include=["teams", "roles"])
```

## Generation from `RouterMixin`

SDK handlers are auto-generated from the registry of `RouterMixin`-tagged managers. A generator walks the registry and emits an `SDKHandler` per resource at build time (or at runtime, with cached output). Generated handlers are deterministic and overwrite-safe — regeneration produces the same file, byte for byte.

The generator uses the same source-of-truth as the OpenAPI generator and the REST router generator, so all three are derived from one introspection pass over the registry. Field selection and pagination support, search transformers, and authentication overrides flow into the generated handlers automatically. Custom routes declared via `@custom_route` produce a corresponding SDK method per route.

Hand-authored handlers remain for non-CRUD operations (login, logout, install_extension) and for resources that need behavior beyond the mechanical CRUD shape; these are clearly distinguished and live in separate files. Authors writing custom handlers extend or override the generated ones via subclassing.

Adding a new `RouterMixin`-decorated manager to an extension produces a corresponding SDK handler with full CRUD, search, and batch support, without any SDK code being written by the author.

## Downloading generated SDKs

Each `meta_sdk_<language>` extension registers its generator with `register_sdk_generator(extension, generator, language=..., output_dir_env=...)` and writes its SDK into the directory that variable names (`SDK_PY_OUTPUT_DIR`, `SDK_TS_OUTPUT_DIR`, `SDK_RS_OUTPUT_DIR`) when the registry commits; unset, it writes nothing.

`GET /v1/sdk` (any signed-in user) lists `{sdks: [{language, extension, version, filename, size, sha256}]}` for each loaded SDK extension whose directory holds generated files; `version` is the server's. `GET /v1/sdk/{language}/download` returns that directory as `zephyrex-sdk-<language>.zip` (`application/zip`, `Content-Disposition: attachment`), or 404 for a language that is unknown, not loaded, or not generated. The archive is deterministic (sorted entries, fixed timestamps), so `sha256` changes only when the SDK does; symbolic links are never followed into it. 