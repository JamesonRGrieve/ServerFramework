# Database Permissions

## Overview
The permission system (`StaticPermissions.py`) provides enterprise-grade access control through hierarchical role-based permissions, team structures, and granular resource-level permissions. The implementation uses advanced SQL techniques including recursive CTEs, permission caching, and comprehensive security patterns to ensure both performance and security.

## Permission Architecture

### Core Components

**Permission Types (PermissionType Enum):**
- `VIEW`: Basic read access to resources
- `EXECUTE`: Run or use ability  
- `COPY`: Duplication rights
- `EDIT`: Modification rights
- `DELETE`: Removal rights
- `SHARE`: Permission management and sharing

**Permission Results (PermissionResult Enum):**
- `GRANTED`: Access is allowed
- `DENIED`: Access is explicitly denied
- `NOT_FOUND`: Target resource doesn't exist
- `ERROR`: System error during permission check

### System Users
Special user types with graduated access levels:

```python
ROOT_ID = env("ROOT_ID")      # Full system access, sees deleted records
SYSTEM_ID = env("SYSTEM_ID")  # System operations; its rows are public only on shared_when_system models
TEMPLATE_ID = env("TEMPLATE_ID")  # Template resources, shareable by all
```

**Access Rules:**
- **ROOT_ID records**: Only accessible by ROOT_ID (records with `user_id` or `created_by_user_id` equal to ROOT_ID are completely inaccessible to other users)
- **SYSTEM_ID records**: Viewable by all users only on a model that opts in with `shared_when_system: ClassVar[bool] = True` (the catalogs: extensions, abilities, providers, rate-limit policies, data regions); a catalog an operator adds to as ROOT writes its rows as SYSTEM (as `DataRegionManager` does), since a ROOT row is ROOT's alone; anywhere else a SYSTEM-written row is seen by its owner, team and grants like any row. Only modifiable (EDIT/DELETE) by ROOT_ID/SYSTEM_ID. A team SYSTEM created is visible to its members, not to everyone.
- **TEMPLATE_ID records**: Viewable/copyable/executable/shareable by all users when `minimum_role` is `None` or `"user"`, modifiable by ROOT_ID/SYSTEM_ID only

## Permission Models

### Permission Table
Granular resource permissions stored in database.

**Fields:**
- `user_id`: Optional user assignment
- `team_id`: Optional team assignment
- `role_id`: Optional role assignment  
- `resource_type`: Target table name
- `resource_id`: Target record ID
- `expires_at`: Permission expiration
- Permission flags: `can_view`, `can_execute`, `can_copy`, `can_edit`, `can_delete`, `can_share`

**Scope Types:**
- **User Permissions**: Direct user assignments
- **Team Permissions**: Inherited through team membership
- **Role Permissions**: Inherited through role assignments

A row naming a team and a role reaches the live members of that very team
who hold that role in it, not the rest of the team.

### Access Denials (an explicit no)
A permission is given or not given; `access_denials` (`acl_rbac`) adds the
third answer, forbidden. A row names one record, one user, team, or role of
a team, the levels denied (`deny_view` ... `deny_share`) and an optional
`expires_at`. `_denials_kept` ANDs it on every grant, in the list filter and
in `check_permission` alike:

- It beats every grant, share and shared-with-everyone rule, including ones
  made later. A no to VIEW is a no to every level, and the record is then
  answered as one that is not there (404).
- It never binds the record's owner (`user_id`), its creator, a live admin of
  the very team it is in (a parent team's admin is bound), ROOT or SYSTEM.
- Making, listing and removing one takes SHARE on the record in one's own
  right. On a record ROOT, SYSTEM or the template account wrote, it takes the
  server: everyone holds SHARE on a template. Nobody removes one that binds
  them, so nobody makes one on their own team or role. The table itself is closed to everyone but the server.
- A record that inherits its access is denied through its parent, judged by
  the parent's owner: the author of a message does not see a conversation
  they are denied. It cannot be denied by itself, nor can system tables,
  users, teams, roles, memberships, invitations and permissions.
- A record with an owner or a team of its own does not follow the denial of
  a record it merely points at.
- It holds from the next request on, and from the next statement in the
  request that made it. A request already running (or a long task) reads who
  is denied what once, with its team reach, and again after 5 seconds. An app
  with no denials at all looks for the first one once a second per process, so
  that one can take a second more to hold in another process. What
  the server sent before stays sent. A conversation's or a room's live stream
  that is already open ends within a minute, as its access is rechecked. A public link to the record works for
  anyone who has it, a denied person too, so remove the link as well.
- With no row it changes nothing. If the table cannot be read, the check
  errs and nothing is shown.

`POST /v1/access-denial`, `GET /v1/access-denial/{resource_type}/{resource_id}`,
`DELETE /v1/access-denial/{id}` (with If-Match).

### Role Hierarchy
Hierarchical role system with inheritance.

**Built-in Roles:**
- `user`: Base user role
- `admin`: Administrative role (inherits from user)
- `superadmin`: Super administrative role (inherits from admin)

**Who administers a team:** a member whose role is the admin role
(`ADMIN_ROLE_ID`) or extends it, by `parent_id` ancestry by id. One rule,
`admin_role_ids(declarative_base)` (a recursive CTE of those role ids; a
deleted or expired role extends nothing), serves both the team-record filter
(EDIT/DELETE/SHARE on a record's own team) and `TeamAuthority.is_admin_role`
(the membership rules). A role's name and its depth rank nothing: names are
not unique, and every team's admins create their own. Placing a role, by
creating it or by moving it (a new `parent_id`), grants its rank to everyone
holding it, so both are `TeamAuthority.assert_may_place`'s to allow: a live
admin membership of a live team, and a role ranking no higher than the
requester's own (an admin places under `user`, a superadmin under `admin`).
Root and system place any.

**Who reads a role:** roles answer to their own rule (`_role_filter`), which
`generate_permission_filter` and `check_permission` both apply, so get, list,
search, GraphQL and every embed agree. A system role (no team, written by
the server: the seeded ones) is everyone's to read; a teamless role anyone
else wrote below the manager is nobody's. A team's role is read by the team's live members only
(an enabled, unexpired, undeleted membership of the team itself, the team not
deleted), and edited, deleted or shared by its live admins; a role the server
wrote stays the server's to edit or delete. Nothing else grants: not having
created the role, not a parent team or a pending invitation, not a Permission
row. Root and system read every role.

### Team Structure
Hierarchical teams with parent-child relationships.

**Team Access:**
- Users can access resources in teams they're members of
- Includes parent team access through hierarchy traversal
- Role-based access within teams (admin roles for modification)

## Permission Checking

### Core Permission Check
Central permission validation function:

```python
def check_permission(
    user_id,           # User requesting access
    record_cls,        # Model class to check
    record_id,         # Record ID to check
    db,                # Database session
    declarative_base,  # Required: SQLAlchemy declarative base (e.g., db_manager.Base)
    required_level=None,
    minimum_role=None,
    db_manager=None
):
    """
    Comprehensive permission check with:
    - System user handling
    - Ownership checks
    - Permission table lookups
    - Role hierarchy validation
    - Database manager integration
    """
    
    # ROOT_ID has universal access
    if is_root_id(user_id):
        return (PermissionResult.GRANTED, None)
        
    # Convert minimum_role to PermissionType if needed
    if required_level is None:
        if minimum_role == "superadmin":
            required_level = PermissionType.SHARE
        elif minimum_role == "admin":
            required_level = PermissionType.EDIT
        else:
            required_level = PermissionType.VIEW
            
    # Check record existence and deletion status
    # Validate system record access rules
    # Check direct ownership and system user patterns
    # Query permission table for explicit grants
```

### SQL-Level Permission Filtering
High-performance database-level permission filtering using advanced SQL patterns:

```python
def generate_permission_filter(
    user_id: str, resource_cls: Type[Any], db: Session, declarative_base,
    required_permission_level: PermissionType = None,
    _visited_classes: Optional[set] = None,
    minimum_role: Optional[str] = None,
    db_manager=None
) -> SQLAlchemy_Expression:
    """
    Generate optimized SQL WHERE conditions using:
    
    1. Recursive CTEs for team hierarchy traversal with depth limits
    2. A recursive CTE of the admin roles (admin_role_ids) for team admins
    3. System user privilege escalation
    4. Permission inheritance through reference chains
    5. Circular reference detection and prevention
    6. Database manager integration for proper base handling
    """
```

**Filter Components:**
- **Ownership Filter**: `resource.user_id == user_id` OR `resource.created_by_user_id == user_id` (not for a class that inherits its access; see Permission Inheritance)
  - **Exception**: The `invitations` and `Invitees` tables are explicitly excluded from ownership-based filtering. These tables use their own specialized permission logic (see Invitation Models section) rather than standard ownership checks, as invitation visibility is determined by team membership and invitee relationships rather than direct ownership.
- **Team Filter**: `resource.team_id IN (accessible_team_ids)`
- **Permission Filter**: `EXISTS(SELECT 1 FROM permissions WHERE ...)`
- **System Filter**: Special handling for system-flagged tables

### Team Hierarchy Resolution
Advanced recursive CTE implementation with depth limiting and optimization:

```python
def _get_admin_accessible_team_ids_cte(
    user_id: str, db: Session, max_depth: int = 5
) -> CTE:
    """
    Generate optimized recursive CTE with:
    - Depth-limited traversal (prevents infinite loops)
    - Role-aware permission inheritance
    - Performance-optimized JOIN strategies
    - Support for complex team hierarchies
    - Built-in circular reference detection
    """
```

## Permission Inheritance

### Permission Reference Chains
Resources can inherit permissions through relationships:

```python
class Document(Base, BaseMixin, UserRefMixin, TeamRefMixin.Optional):
    __tablename__ = "documents"
    
    # Define permission inheritance path
    permission_references = ["user", "team"]
    create_permission_reference = "team"  # Requires team admin to create
```

**Inherit only.** A record whose class declares `permission_references`
(`inherits_access`) answers only to its referenced records and to Permission
rows on it: it is reachable at the level one of its parents is, or a
Permission row grants. Its own `user_id`, `team_id` and `created_by_user_id`
grant nothing, so a user whose share of a parent is revoked loses the
children they wrote under it, and a row planted on someone else's parent is
not its planter's. A child the server wrote (ROOT, SYSTEM, the template
account) is seen through its parent like any other, but stays the server's
to EDIT or DELETE (`server_row_modifiable_by`). Deleted children are ROOT's
alone, and ROOT and SYSTEM requesters see everything, as elsewhere.

**Reference Resolution:**
```python
def get_referenced_records(record, visited=None):
    """
    Follow permission_references chains to find records holding permissions.
    Includes circular reference detection.
    """
```

### Create Permission Validation
Special handling for creation permissions:

```python
def user_can_create_referenced_entity(cls, user_id, db, **kwargs):
    """
    Check create permissions based on create_permission_reference:
    1. Find target class through reference chain
    2. Validate user has admin access to referenced entity
    3. Handle Permission table special cases
    """
```

## Access Control Methods

### Entity-Level Access Control
All entities inherit access control methods from BaseMixin:

```python
@classmethod
def user_has_read_access(cls, user_id, id, db, minimum_role=None, referred=False):
    """Standard read access check using unified permission system"""
    
@classmethod  
def user_has_admin_access(cls, user_id, id, db):
    """Admin access check (EDIT permission required)"""
    
@classmethod
def user_has_all_access(cls, user_id, id, db):
    """Full access check (SHARE permission required)"""

@classmethod
def user_can_create(cls, user_id, db, **kwargs):
    """Create permission validation with reference checking"""
```

### Model-Specific Overrides
Some models override default permission behavior:

**User Model:**
- Users can always see their own records
- Can see the users they share a live team hierarchy with: both memberships
  enabled, unexpired and not deleted, in a team that is not deleted. The
  requester's side reaches up through live parent teams, as for team-scoped
  records, and down through live sub-teams at any depth (never sideways to a
  sibling team); a deleted team ends the walk through it, and a pending
  invitation is not a shared team. Listing a team's users
  (`UserManager.list(team_id=)`, GraphQL `users(teamId:)`) follows the same
  reach
- An explicit Permission row on the user grants view
- ROOT and SYSTEM see everyone; anyone else is a 404 and absent from list and
  search, so server-side lookups of arbitrary accounts (login, registration,
  invitation acceptance, external sign-in) run as ROOT or SYSTEM
- Naming a user by id in an ACL grant or a direct invitation requires seeing
  them (404 otherwise; ROOT and SYSTEM may name anyone). Grants the server
  makes itself, and email invitations, are not held to this

**Permission Model:**
- Granting or changing a grant takes SHARE on the target record, plus every
  flag the grant sets (a grant carries only what its granter holds)
- Revoking a grant takes SHARE or DELETE on the target record (whoever may
  delete the record may remove it with every grant on it), or is the grantee
  giving up their own access

**Invitation Models:**
- Restrictive logic: only see invitations you created or were invited to
- Team invitations require team membership

## Performance Optimizations

### Permission Caching
- **Role Hierarchy Caching**: Thread-safe LRU cache with 5-minute TTL prevents repeated role lookup queries
- **Team Hierarchy Optimization**: Recursive CTE results cached at query level
- **Permission Check Memoization**: Frequently accessed permission checks cached during request lifecycle
- **Cache Invalidation**: Automatic cache clearing on role/team modifications

### SQL Optimization
- Single-query permission checking via SQL filters
- Recursive CTEs for efficient hierarchy traversal
- EXISTS subqueries for permission lookups
- Composite indexes on permission table (`resource_type` + `resource_id`)

### Query Patterns
```python
# Efficient permission filtering in list operations
permission_filter = generate_permission_filter(user_id, cls, db, PermissionType.VIEW)
query = session.query(cls).filter(permission_filter)

# Batch permission checking
accessible_team_ids_cte = _get_admin_accessible_team_ids_cte(user_id, db)
team_filter = resource_cls.team_id.in_(select(accessible_team_ids_cte.c.id))
```

## Security Features

### System Table Protection
Tables marked with `system = True`:
- Only ROOT_ID and SYSTEM_ID can modify
- All users can view (unless other restrictions apply)
- Prevents unauthorized system configuration changes

### Soft Delete Handling
- Deleted records (`deleted_at != NULL`) only visible to ROOT_ID
- Maintains referential integrity while hiding deleted data
- Audit trail preservation

### Permission Validation
```python
def validate_columns(cls, **kwargs):
    """Prevent SQL injection through column name validation"""
    
def validate_fields(cls, fields):
    """Validate field names for DTO conversion"""
```

### Circular Reference Protection
- Permission reference chain traversal includes cycle detection
- Prevents infinite recursion in permission inheritance
- Graceful error handling for malformed permission chains

## Integration Patterns

### FastAPI Integration
Automatic permission enforcement in CRUD operations:

```python
@classmethod
@with_session
def get(cls, requester_id, db, **kwargs):
    """All database operations include automatic permission filtering"""
    
    # Apply permission filter
    perm_filter = generate_permission_filter(requester_id, cls, db, PermissionType.VIEW)
    query = build_query(db, cls, filters=[perm_filter], **kwargs)
```

Included relationships (`get`/`list` with `include=`) answer to the same
rule: `load_visible_includes` queries each related model directly under its
own VIEW filter and soft-delete rule, one query per relationship and level,
so a reference the requester may not read is `None` and a collection lists
only its visible members. No loader option eager-loads a relationship
unfiltered.

### Decorator Pattern
Session management with permission context:

```python
@with_session
def crud_operation(cls, requester_id: str, db: Optional[Session], ...):
    """
    - Creates session if none provided
    - Automatic permission checking
    - Transaction management
    - Resource cleanup
    """
```

### Error Handling
Consistent error responses:
- 403 Forbidden: Permission denied
- 404 Not Found: Resource doesn't exist or no access
- 400 Bad Request: Invalid parameters
- 500 Internal Server Error: System errors

## Best Practices

### Permission Design
1. **Principle of Least Privilege**: Default to denying access
2. **Hierarchical Permissions**: Use team/role inheritance
3. **Explicit Grants**: Direct permissions for exceptions
4. **Time-Limited Access**: Use `expires_at` for temporary permissions

### Performance Guidelines
1. **Use SQL Filters**: Avoid N+1 permission queries
2. **Batch Operations**: Check permissions in bulk where possible
3. **Cache Role Hierarchy**: Leverage built-in caching
4. **Limit Recursion**: Set max_depth for hierarchy traversals

### Security Guidelines
1. **Validate Inputs**: Always validate column/field names
2. **Check System Flags**: Respect system table restrictions
3. **Handle Soft Deletes**: Filter deleted records appropriately
4. **Audit Access**: Log permission-related operations

## Tenant Data Isolation via Row-Level Security

Tenant filtering by convention works under code review but inevitably leaks under refactoring, custom queries, raw SQL, or simple typos. A single missed filter clause is a cross-tenant data exposure. The framework enforces isolation at the database layer regardless of what the application code does.

Tenant-scoped models declare themselves via a `TenantScopedMixin` that adds `team_id` (or a configurable tenant-key field) and registers a Postgres Row-Level Security policy at table-creation migration time. The session binder sets a tuple of GUCs (`app.current_org_id`, `app.current_team_id`, `app.current_user_id`) on every connection; the RLS policy filters reads and writes by matching the configured keys. A missing or unset GUC variable causes the policy to return zero rows — an unauthenticated session or a forgotten tenant-context bind sees nothing rather than seeing everything.

`TenantScopedMixin` is parameterized by which keys to filter against: `TenantScopedMixin.with_keys("team_id")` for team-only, `TenantScopedMixin.with_keys("org_id", "team_id")` for org→team hierarchy, etc. The generated RLS policy combines the active keys with `AND`. A missing GUC for any declared key returns zero rows. Cross-team admin views and per-user-within-team isolation both work without `BYPASSRLS` workarounds.

System-level operations (admin endpoints, cross-tenant reporting, the framework's own internal operations) bind a privileged session that bypasses the RLS policy via a Postgres role with `BYPASSRLS`. The privilege boundary is at the session-bind layer, not at individual queries — there is no way to selectively bypass RLS for a single query without binding a privileged session, by design.

Postgres RLS has known costs: queries on RLS-protected tables incur planner overhead, and policy expressions must be `STABLE` or simpler for the planner to optimize. The framework's policy template is the simplest possible (`USING (team_id = current_setting('zephyrex.app.current_team_id')::uuid)`) so the planner cost is predictable. Migration of an existing application to RLS is non-trivial: a phased rollout (RLS in `WARN` mode logging policy violations without enforcing, then `ENFORCE` mode) is documented. The framework includes a startup check that verifies every `TenantScopedMixin`-tagged table has an enforced RLS policy and refuses to start otherwise.

## Field-Level Attribute-Based Access Control

The row-level permission model controls whether a user can read a record at all. Field-level grants control which fields appear once the record is visible. A field marked `Field(..., requires=["payment.invoice.read_lines"])` is included in serialized output only when the requester has the named permission; the serialization layer applies the grant check at response time. Search and update operations honor the same grants — a user without `payment.invoice.write_lines` cannot update line items even if they can update the invoice's other fields. The same metadata applies to GraphQL: the resolver for a marked field returns null with a typed error attached when the requester lacks the grant.

The grant string is the same string used for OAuth scopes — one canonical permission name serves as scope, role grant, and field-level gate. Restricted fields cannot be used for `ORDER BY` or filtering by requesters lacking the grant — both are rejected at request validation, since ordering by a restricted field leaks its values through inference attacks just as much as direct read does. The allowed-field set is computed once per `(manager, requester)` at request bind and cached for the request's lifetime, so the per-record cost is a single dictionary lookup.