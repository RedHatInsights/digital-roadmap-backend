import asyncio
import base64
import json
import logging
import ssl
import sys
import textwrap
import typing as t
import urllib.parse

from collections.abc import AsyncGenerator
from datetime import date
from uuid import UUID

import httpx

from fastapi import Depends
from fastapi import FastAPI
from fastapi import Header
from fastapi import HTTPException
from fastapi import Query
from fastapi.openapi.utils import get_openapi
from sqlalchemy import bindparam
from sqlalchemy import RowMapping
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import text

from roadmap import kessel
from roadmap.audit import ACTION_AUTHZ
from roadmap.audit import ACTION_DATA_ACCESS
from roadmap.audit import log_audit_event
from roadmap.audit import RESULT_FAILURE
from roadmap.audit import RESULT_SUCCESS
from roadmap.config import Settings
from roadmap.database import get_db
from roadmap.egress import egress_client
from roadmap.egress import PURPOSE_RBAC
from roadmap.models import LifecycleType
from roadmap.models import Meta
from roadmap.models import PaginatedSystemsResponse
from roadmap.models import SystemInfo
from roadmap.tags import InvalidTagError
from roadmap.tags import nested_tags
from roadmap.tags import parse_tags


logger = logging.getLogger("uvicorn.error")

MajorVersion = t.Annotated[int, Query(description="Major version number", ge=8, le=10)]
MinorVersion = t.Annotated[int, Query(description="Minor version number", ge=0, le=10)]


def _decode_identity(x_rh_identity: str | None) -> dict[str, t.Any]:
    # https://github.com/RedHatInsights/identity-schemas/blob/main/3scale/identities/basic.json
    if x_rh_identity is None:
        return {}

    # A header the client controls must not be able to raise out of a
    # dependency. Undecodable base64, non-JSON content, or JSON that is not an
    # object all used to surface as HTTP 500 (and one Sentry event each).
    try:
        decoded_id_header = base64.b64decode(x_rh_identity).decode("utf-8")
        id_header = json.loads(decoded_id_header)
        identity = id_header.get("identity", {})
    except Exception as exc:
        raise HTTPException(status_code=401, detail="Invalid x-rh-identity header") from exc

    if not isinstance(identity, dict):
        raise HTTPException(status_code=401, detail="Invalid x-rh-identity header")

    return identity


async def decode_header(
    settings: t.Annotated[Settings, Depends(Settings.create)],
    x_rh_identity: t.Annotated[str | None, Header(include_in_schema=False)] = None,
) -> str:
    """Return the caller's org_id, rejecting requests that do not carry one.

    Every tenant-scoped query binds this value as :org_id, so an absent or
    unusable identity must fail closed. Returning "" instead, as this did
    before, ran the query against an org that matches no rows and answered
    HTTP 200 with an empty result -- indistinguishable from "you have no
    systems", and silent if the edge that injects the header is misconfigured.

    Dev mode keeps the permissive behaviour: the inventory dependencies
    substitute the local fixture org, so a request without a header still
    works against local data.
    """
    org_id = _decode_identity(x_rh_identity).get("org_id", "")

    if not isinstance(org_id, str):
        raise HTTPException(status_code=401, detail="Invalid x-rh-identity header")

    if not org_id and not settings.dev:
        raise HTTPException(status_code=401, detail="Missing or invalid x-rh-identity header")

    return org_id


async def query_rbac(
    settings: t.Annotated[Settings, Depends(Settings.create)],
    x_rh_identity: t.Annotated[str | None, Header(include_in_schema=False)] = None,
) -> list[dict[t.Any, t.Any]]:
    if settings.dev:
        return [
            {
                "permission": "inventory:*:*",
                "resourceDefinitions": [],
            }
        ]

    params = {
        "application": "inventory",
        "limit": 1000,
    }

    headers = {"X-RH-Identity": x_rh_identity} if x_rh_identity else {}
    if not settings.rbac_url:
        return [{}]

    url = f"{settings.rbac_url}/api/rbac/v1/access/?{urllib.parse.urlencode(params, doseq=True)}"

    if settings.rbac_authenticated:
        # The token only gets us through the gateway; RBAC itself still uses X-RH-Identity.
        try:
            token = await asyncio.to_thread(kessel.get_bearer_token, settings)
        except Exception as err:
            logger.error(f"Unable to get bearer token for RBAC: {type(err).__name__}")
            raise HTTPException(status_code=502, detail="Unable to authenticate to RBAC service")
        headers["Authorization"] = f"Bearer {token}"

    try:
        verify: ssl.SSLContext | bool = (
            ssl.create_default_context(cafile=settings.rbac_ca_cert) if settings.rbac_ca_cert else True
        )
        async with egress_client(PURPOSE_RBAC, settings, timeout=30, verify=verify) as client:
            response = await client.get(url, headers=headers)
            response.raise_for_status()
            data = response.json()
    except httpx.HTTPStatusError as err:
        logger.error(f"Problem querying RBAC: {err}")
        raise HTTPException(status_code=err.response.status_code, detail=str(err))
    except (json.JSONDecodeError, ValueError) as err:
        logger.error(f"Invalid JSON response from RBAC: {err}")
        raise HTTPException(status_code=502, detail="Invalid JSON response from RBAC service")
    except httpx.TimeoutException as err:
        logger.error(f"Timeout querying RBAC: {err}")
        raise HTTPException(status_code=504, detail="RBAC service timed out")
    except Exception as err:
        logger.error(f"Unexpected error querying RBAC: {err}", exc_info=True)
        raise HTTPException(status_code=502, detail="Error communicating with RBAC service")

    return data.get("data", [{}])


def _get_group_list_from_resource_definition(resource_definition: dict) -> list[str]:
    if attributeFilter := resource_definition.get("attributeFilter"):
        if attributeFilter.get("key") != "group.id":
            raise HTTPException(501, detail="Invalid value for attributeFilter.key in RBAC response.")
        op = attributeFilter.get("operation")
        if op not in ("in", "equal"):
            raise HTTPException(501, detail="Invalid value for attributeFilter.operation in RBAC response.")
        val = attributeFilter.get("value")
        if op == "in":
            if not isinstance(val, list):
                raise HTTPException(501, detail="Did not receive a list for attributeFilter.value in RBAC response.")
        else:
            if not isinstance(val, str):
                raise HTTPException(501, detail="Did not receive a str for attributeFilter.value in RBAC response.")
            val = [val]

        group_list = val
        # Validate that all values in the filter are UUIDs.
        for gid in group_list:
            # It is possible that the group id is None, which means
            # permission to access a host who belongs to a group which
            # has its "ungrouped" attribute set to True.
            # TODO: Check if this None check can be removed once the Kessel Phase 0 migration is complete.
            # https://issues.redhat.com/browse/RHINENG-16842
            if gid is not None:
                try:
                    UUID(gid)
                except (ValueError, TypeError):
                    logger.warning(f"RBAC attributeFilter contained erroneous UUID: '{gid}'")
                    raise HTTPException(
                        501, detail="Received invalid UUIDs for attributeFilter.value in RBAC response."
                    )
        return group_list
    raise HTTPException(501, detail="RBAC resourceDefinition had no attributeFilter.")


def _allowed_host_groups_v1(permissions: list[dict[t.Any, t.Any]]) -> set[str | None]:
    """Interpret RBAC v1 inventory permissions into allowed host groups.

    Raise HTTPException if no permissions allow access.

    Return set of groups hosts may belong to, if restricted, otherwise returns
    an empty set, meaning unrestricted access to the org's hosts.

    It is possible the set of groups may contain a None. This refers to a group
    whose 'ungrouped' attribute is True.

    """
    allowed_group_ids = set()  # If populated, limits the allowed resources to specific group IDs

    inventory_access_perms = {"inventory:*:*", "inventory:*:read", "inventory:hosts:read", "inventory:hosts:*"}
    host_permissions = [p for p in permissions if p.get("permission") in inventory_access_perms]

    if not host_permissions:
        raise HTTPException(status_code=403, detail="Not authorized to access host inventory")

    for perm in host_permissions:
        if not (resourceDefinition := perm["resourceDefinitions"]):
            # Any record with an empty resourceDefinition means
            # unrestricted access.
            # https://insights-rbac.readthedocs.io/en/latest/management.html#resource-definitions
            return set()

        # Get the list of allowed Group IDs from the attribute filter.
        for resourceDefinition in perm["resourceDefinitions"]:
            group_list = _get_group_list_from_resource_definition(resourceDefinition)
            allowed_group_ids.update(group_list)

    return allowed_group_ids


async def _allowed_host_groups_kessel(
    settings: Settings,
    x_rh_identity: str | None,
) -> set[str | None]:
    """Determine allowed host groups via the Kessel gRPC Inventory API.

    ``kessel.host_groups_for`` returns the ids of the workspaces the caller may
    view hosts in. Those ids are used directly as the host-group filter consumed
    by query_host_inventory (each equals a host's groups[].id):

    * No viewable workspaces -> deny (403).
    * Otherwise -> restrict to exactly the listed workspace ids.

    Unlike the RBAC v1 path, this never returns None (the ungrouped group) nor an
    empty "unrestricted" set. Ungrouped hosts are matched via their own
    ungrouped-hosts workspace id, if the caller can view it. Root/default
    workspace ids, if present in the list, are harmless extras: hosts are not
    stored on those workspace types, so groups[].id never matches them.

    This mirrors host-based inventory (HBI): the list_workspaces path is not used
    to grant unfiltered org-level access, so callers are always filtered by the
    listed ids rather than expanded to all hosts.
    """
    if settings.dev:
        return set()

    identity = _decode_identity(x_rh_identity)
    subject = kessel.subject_from_identity(identity, settings.kessel_principal_domain)

    try:
        client = kessel.get_client(settings)
        workspace_ids = set(await kessel.host_groups_for(client, subject))
    except HTTPException:
        raise
    except Exception as err:
        logger.error(f"Error querying Kessel for host groups: {err}", exc_info=True)
        raise HTTPException(status_code=502, detail="Error communicating with authorization service")

    if not workspace_ids:
        # Kessel returned no viewable workspaces, so the caller may see nothing.
        raise HTTPException(status_code=403, detail="Not authorized to access host inventory")

    return {t.cast(str | None, ws_id) for ws_id in workspace_ids}


def _allowed_host_groups_iop() -> set[str | None]:
    """Host groups for an on-premise deployment: none, because it has none.

    Host groups are a hosted-inventory concept that RBAC and Kessel hand out.
    Insights on Premises has neither service, and Satellite expresses the same
    idea with host tags instead. So this returns the empty set, meaning "no
    group restriction", and the read is scoped by two other things that are
    already in force:

    * the organization, which decode_header requires and every query binds as
      :org_id, and
    * the caller's scope tags, which the Satellite API forwarder appends and
      get_scope_tags turns into a filter.

    Returning the empty set here is therefore not the same as granting
    unrestricted access, except in one case: an on-premise request that
    carries no scope tags is scoped to its organization and nothing finer.
    That is the model foreman_rh_cloud documents in its forwarder route table,
    and get_scope_tags records when it happens.
    """
    return set()


async def get_allowed_host_groups(
    settings: t.Annotated[Settings, Depends(Settings.create)],
    x_rh_identity: t.Annotated[str | None, Header(include_in_schema=False)] = None,
) -> set[str | None]:
    """Return the set of host groups the caller is permitted to read.

    Three authorization sources, chosen by configuration. On-premise when
    settings.iop_enabled is True, Kessel / RBAC v2 when
    settings.kessel_enabled is True, and otherwise the legacy RBAC v1 path.
    Settings rejects enabling both of the first two.

    See _allowed_host_groups_v1 for the returned set's semantics (empty =
    unrestricted; ids = restricted; None = ungrouped group). Note the Kessel
    path never returns an empty (unrestricted) set or None, and the
    on-premise path always does. See _allowed_host_groups_iop for why that is
    not the hole it looks like.
    """
    if settings.iop_enabled:
        backend = "iop"
    elif settings.kessel_enabled:
        backend = "kessel"
    else:
        backend = "rbac_v1"

    # Authorization failures are an event of interest, so every denial is
    # recorded here rather than at the several places that raise one. Errors
    # reaching the authorization service are recorded too: the guidelines ask
    # for the warnings and errors generated by an event of interest, and a
    # failing RBAC/Kessel call is how a denial would be missed.
    try:
        if settings.iop_enabled:
            return _allowed_host_groups_iop()

        if settings.kessel_enabled:
            return await _allowed_host_groups_kessel(settings, x_rh_identity)

        permissions = await query_rbac(settings, x_rh_identity)
        return _allowed_host_groups_v1(permissions)
    except HTTPException as err:
        log_audit_event(
            ACTION_AUTHZ,
            RESULT_FAILURE,
            level="warning" if err.status_code == 403 else "error",
            resource="host_inventory",
            authz_backend=backend,
            error_code=err.status_code,
            reason=err.detail,
        )
        raise


# Every statement below is a literal. No value is ever formatted into the SQL:
# org_id, major, minor and host_groups are passed to the driver as bound
# parameters (":org_id" and friends). The query for a given request is chosen
# from these constants, never built from request data.

# The two forms of the host query. The slim one leaves out the installed
# packages and dnf modules columns for consumers that only need the operating
# system version and the subscription products (the RHEL lifecycle path), so
# those large JSON columns are not read for every host.
_HOSTS_QUERY = """
    SELECT
        h.id,
        h.display_name,
        sps.operating_system ->> 'name' AS os_name,
        (sps.operating_system -> 'major')::int AS os_major,
        (sps.operating_system -> 'minor')::int AS os_minor,
        sps.os_release as os_release,
        sps.dnf_modules as dnf_modules,
        spd.installed_packages AS packages,
        spd.installed_products AS products
    FROM hbi.hosts h
        INNER JOIN hbi.system_profiles_static sps
            ON h.id = sps.host_id
            AND h.org_id = sps.org_id
        LEFT JOIN hbi.system_profiles_dynamic spd
            ON h.id = spd.host_id
            AND h.org_id = spd.org_id
    WHERE h.org_id = :org_id
"""

_HOSTS_QUERY_WITHOUT_PACKAGES = """
    SELECT
        h.id,
        h.display_name,
        sps.operating_system ->> 'name' AS os_name,
        (sps.operating_system -> 'major')::int AS os_major,
        (sps.operating_system -> 'minor')::int AS os_minor,
        sps.os_release as os_release,
        spd.installed_products AS products
    FROM hbi.hosts h
        INNER JOIN hbi.system_profiles_static sps
            ON h.id = sps.host_id
            AND h.org_id = sps.org_id
        LEFT JOIN hbi.system_profiles_dynamic spd
            ON h.id = spd.host_id
            AND h.org_id = spd.org_id
    WHERE h.org_id = :org_id
"""

# ->> fetches the attribute from the "operating_system" subobject in the host's
# record. This subobject is kept as JSON, and the operator decodes and accesses
# into it.
_MAJOR_FILTER = " AND sps.operating_system ->> 'major' = :major"
_MINOR_FILTER = " AND sps.operating_system ->> 'minor' = :minor"

# Filters that keep out hosts this user is not permitted to see.
#
# The hosts database keeps groups data in a JSONB field, with contents like
# this:
# [
#    {
#     "account": "123456",
#     "created": "2025-01-07T12:58:59.569065+00:00",
#     "host_count": 1,
#     "id": "f770fbf4-359d-11f0-b21b-5e43c8b8aa2f",
#     "name": "GroupTwo",
#     "org_id": "1234",
#     "ungrouped": false,
#     "updated": "2025-01-07T12:59:52.471612+00:00"
#    }
# ]
#
# The following subqueries efficiently search for a match on criteria, and
# return TRUE if a match is found, FALSE otherwise. Here is how they work:
#
# * "jsonb_array_elements" queries into the denormalized JSON present in the
#   "groups" field. Each subquery tests a condition on a certain field of that
#   json data. The first is searching for an "ungrouped" field to have a value
#   of "true", and the second is searching for the value held in the "id" field
#   to be present in a given set of ids.
# * "SELECT 1" causes the query to stop at the first match it finds.
# * "EXISTS" returns a BOOLEAN instead of the result of the query.
#
# There is a special case. If None is in host_groups, we must query for a group
# that has ungrouped == True. When both a None and a string based group id are
# permitted, the two clauses are combined with an OR.
_UNGROUPED_FILTER = """
     AND EXISTS (
        SELECT 1 FROM jsonb_array_elements(h.groups::jsonb) AS group_obj
            WHERE (group_obj->>'ungrouped')::boolean = true)
"""

_GROUPED_FILTER = """
     AND EXISTS (
        SELECT 1 FROM jsonb_array_elements(h.groups::jsonb) AS group_obj
            WHERE group_obj->>'id' = ANY(:host_groups))
"""

_UNGROUPED_OR_GROUPED_FILTER = """
     AND (
        EXISTS (
            SELECT 1 FROM jsonb_array_elements(h.groups::jsonb) AS group_obj
                WHERE (group_obj->>'ungrouped')::boolean = true)
        OR EXISTS (
            SELECT 1 FROM jsonb_array_elements(h.groups::jsonb) AS group_obj
                WHERE group_obj->>'id' = ANY(:host_groups)))
"""

# Limits the read to hosts carrying one of the caller's scope tags. On-premise
# deployments have no RBAC service; foreman_rh_cloud tags the hosts a user may
# see and forwards the same tag as a query parameter, so honouring this is what
# scopes an on-premise caller to their own hosts. See roadmap.tags.
#
# Containment matches the nested shape stored in hbi.hosts.tags, and a host
# matching any one of the tags passes. Host-based inventory is not quite that:
# its _tags_filter groups by (namespace, key), ORs within a group and ANDs
# across groups. The two agree for the one scope tag the forwarder sends, and
# they agree for several values of that one key, which is the case that would
# arise if it ever sent more than one. They differ only for tags with distinct
# keys, which this parameter does not carry. OR is also the safer of the two
# to be wrong in: AND would silently return nothing rather than too much.
#
# The tags stay a single bound text[] (:tags); they are never written into
# the SQL.
#
# hbi.hosts has no index on tags, unlike groups which has idx_hosts_groups_gin.
# That costs less than it sounds like. Measured on a 6.21 box, the plan is a
# nested loop semi join whose outer side is an index scan on org_id, so
# containment is only evaluated against one org's hosts, not the whole table.
# A GIN index on tags is the fix if a single org ever gets large enough for
# that to matter.
_TAGS_FILTER = """
     AND EXISTS (
        SELECT 1 FROM unnest(CAST(:tags AS text[])) AS scope_tag(tag)
            WHERE h.tags @> scope_tag.tag::jsonb)
"""

# Restricts the inventory read to an explicit set of host ids. The ids stay a
# single bound uuid array (:host_ids); they are never written into the SQL.
# An empty array matches no rows. This narrows the group filter. It does not
# replace it.
_HOST_IDS_FILTER = """
     AND h.id = ANY(:host_ids)
"""

# Ids only. Callers that need the operating system, packages, or products use
# the host queries above. This statement does not join the system profile
# tables, so those large JSON columns are never read.
_HOST_UUIDS_QUERY = """
    SELECT h.id
    FROM hbi.hosts h
    WHERE h.org_id = :org_id
"""

_HOST_UUIDS_ORDER = " ORDER BY h.id"


def _host_groups_filter(host_groups: t.Collection[str | None]) -> str:
    """Return the SQL fragment that limits hosts to the groups the caller may read.

    An empty collection means unrestricted access, so no filter is added.

    A None in the collection is the special case described in
    get_allowed_host_groups: the caller may see the "ungrouped" group. That
    group is not identified by an id. It is identified by its "ungrouped"
    field being true, so it needs its own filter. When both None and at least
    one group id are present, a host matches if either condition is true.
    """
    if not host_groups:
        return ""

    if None not in host_groups:
        # Group ids only.
        return _GROUPED_FILTER

    if len(host_groups) > 1:
        # The ungrouped group plus at least one group id.
        return _UNGROUPED_OR_GROUPED_FILTER

    # The ungrouped group is the only thing the caller may see.
    return _UNGROUPED_FILTER


def _tags_filter(tags: t.Collection[str]) -> str:
    """Return the SQL fragment that limits hosts to the caller's scope tags.

    An empty collection adds no filter. That is not a decision this function
    makes: on a hosted deployment there are no scope tags and RBAC has already
    restricted the read, and on-premise an absent tag means the forwarder did
    not send one. See get_scope_tags.
    """
    if not tags:
        return ""

    return _TAGS_FILTER


def _build_host_inventory_query(
    major: int | None = None,
    minor: int | None = None,
    host_groups: t.Collection[str | None] = (),
    include_packages: bool = True,
    host_ids: t.Collection[UUID] | None = None,
    tags: t.Collection[str] = (),
) -> str:
    """Select the SQL used to read this org's hosts from the Hosts database.

    The statement is assembled by choosing among the literal fragments above
    based on which filters apply. No caller supplied value is interpolated into
    the SQL; they are all bound parameters.

    host_ids None leaves the id filter off, which is the unscoped inventory
    read. Any collection, including an empty one, adds the id filter. An empty
    array matches no hosts.

    """
    if include_packages:
        statements = [_HOSTS_QUERY]
    else:
        statements = [_HOSTS_QUERY_WITHOUT_PACKAGES]

    if major is not None:
        statements.append(_MAJOR_FILTER)

    if minor is not None:
        statements.append(_MINOR_FILTER)

    # Same group rules as the id-only query. See _host_groups_filter.
    statements.append(_host_groups_filter(host_groups))

    # Narrows further; never widens. A caller restricted by both groups and
    # tags has to satisfy both.
    statements.append(_tags_filter(tags))

    if host_ids is not None:
        statements.append(_HOST_IDS_FILTER)

    return "".join(statements)


def _build_host_uuids_query(host_groups: t.Collection[str | None] = (), tags: t.Collection[str] = ()) -> str:
    """Select the SQL used to list host ids the caller may read.

    Uses the same group filter as the full host inventory query, without the
    profile joins or the version filters. No caller supplied value is
    interpolated into the SQL; org_id and host_groups are bound parameters.
    """
    return _HOST_UUIDS_QUERY + _host_groups_filter(host_groups) + _tags_filter(tags) + _HOST_UUIDS_ORDER


class _DatabaseErrorTrace(Exception):
    """Stand-in recorded when a database query fails.

    The message is the original exception class name, and the traceback is the
    original stack. SQLAlchemy's own text is omitted because it includes the
    SQL statement and bound parameter values.
    """


def log_database_error(message: str) -> None:
    """Log a database failure and its stack, without SQL or parameter values."""
    exc = sys.exception()
    if exc is None:
        logger.error(message, extra={"error_type": "db_query_failure"})
        return

    # logger.exception would format the SQLAlchemy error, which embeds the
    # statement and parameters. Keep the stack frames and the exception class.
    redacted = _DatabaseErrorTrace(type(exc).__name__)
    redacted.__traceback__ = exc.__traceback__
    redacted.__suppress_context__ = True
    logger.error(
        message,
        exc_info=(type(redacted), redacted, redacted.__traceback__),
        extra={"error_type": "db_query_failure"},
    )


async def get_scope_tags(
    settings: t.Annotated[Settings, Depends(Settings.create)],
    tags: t.Annotated[
        list[str] | None,
        Query(
            description=(
                "Limit results to hosts carrying one of these tags, as "
                "namespace/key=value. A host matching any one of them is "
                "included. Set by the Satellite API forwarder on-premise to "
                "scope a caller to the hosts they may see; not used on a "
                "hosted deployment, where RBAC does that."
            ),
        ),
    ] = None,
) -> list[str]:
    """Parse the caller's scope tags into bound jsonb containment operands.

    A malformed tag is a 400 rather than a silently ignored parameter. This is
    an authorization filter: dropping one it could not parse would widen the
    result set to the whole organization, which is the failure this exists to
    prevent.

    No tags is not an error. The parameter is absent on hosted deployments,
    where RBAC and host groups already restrict the read. On-premise it means
    the read is scoped to the organization and nothing finer, which is worth
    recording: it is the difference between the model working and the
    forwarder not sending what it should.

    The tags are parsed before that is decided. A caller sending `?tags=` is
    not filtering, but the parameter is present, so testing the raw list would
    report a scope the read does not actually have and skip the record above.
    What matters is whether any tag survives parsing, not whether the
    parameter was sent.
    """
    try:
        parsed = parse_tags(tags or ())
    except InvalidTagError as err:
        raise HTTPException(status_code=400, detail=str(err)) from None

    if not parsed:
        if settings.iop_enabled:
            log_audit_event(
                ACTION_AUTHZ,
                RESULT_SUCCESS,
                level="warning",
                resource="host_inventory",
                authz_backend="iop",
                reason="no scope tags on an on-premise request; scoped to the organization only",
            )

        return []

    return nested_tags(parsed)


def host_inventory_query(include_packages: bool = True) -> t.Callable[..., AsyncGenerator[AsyncResult[t.Any]]]:
    """Build a FastAPI dependency that reads this org's hosts.

    This returns a function. It does not run a query; nothing touches the
    database until FastAPI resolves the returned dependency while handling a
    request.

    Pass include_packages=False for callers that do not read installed packages
    or dnf modules, so those columns are not read from the database.

    The flag is an argument here rather than a parameter of the dependency
    itself so that FastAPI does not expose it as a query parameter on every
    endpoint that uses it.

    """

    async def query_host_inventory(
        org_id: t.Annotated[str, Depends(decode_header)],
        session: t.Annotated[AsyncSession, Depends(get_db)],
        settings: t.Annotated[Settings, Depends(Settings.create)],
        host_groups: t.Annotated[set[str | None], Depends(get_allowed_host_groups)],
        scope_tags: t.Annotated[list[str], Depends(get_scope_tags)],
        major: MajorVersion | None = None,
        minor: MinorVersion | None = None,
    ) -> AsyncGenerator[AsyncResult[t.Any]]:
        """
        Query the Hosts database for system information on this org's hosts.

        Only return data the authenticated user is permitted to read. Specifically,
        if "host_groups" is not empty (which implies unrestricted access), only
        return hosts that belong to a group present in "host_groups"

        Note there is a special case in the result "get_allowed_host_groups"
        returns, in that the return value may contain (with or without other group
        ids) a None value. If None is present in "host_groups", one of the
        permitted  groups is the "ungrouped" group. While other groups are
        identified by the value of their "id" field, the "ungrouped" group is
        identified by the fact that the value of its "ungrouped" field is `true`.

        """
        if settings.dev:
            org_id = "1234"

        query = _build_host_inventory_query(
            major=major,
            minor=minor,
            host_groups=host_groups,
            include_packages=include_packages,
            tags=scope_tags,
        )

        # Reading this org's hosts is access to Red Hat Restricted (+PII) data,
        # so it is recorded as an event of interest. The record names the data
        # reached and the scope it was reached under; it does not include the
        # host data itself.
        access_fields = {
            "resource": "host_inventory",
            "data_classification": "red-hat-restricted",
            "os_major": major,
            "os_minor": minor,
            "scope": "unrestricted" if not host_groups else "host_groups",
            "host_group_count": len(host_groups),
            "scope_tag_count": len(scope_tags),
            "includes_packages": include_packages,
        }

        # The yield stays inside the try: this is a dependency with yield, so an
        # error raised while the endpoint consumes the stream is thrown back in
        # here and has to keep being turned into a 500.
        #
        # That makes the except block serve two different failures, which is
        # why it has to know which one it is handling. The rows are streamed,
        # so opening the stream and reading it are separate events: a query
        # that fails outright never reached any data, while one that fails
        # part-way did. Recording both as the same phase would say an access
        # began when it never did.
        opened = False
        try:
            result = await session.stream(
                text(textwrap.dedent(query)),
                params={
                    "org_id": org_id,
                    "major": str(major),
                    "minor": str(minor),
                    "host_groups": list(host_groups),
                    "tags": list(scope_tags),
                },
            )
            opened = True
            log_audit_event(ACTION_DATA_ACCESS, RESULT_SUCCESS, phase="stream-created", **access_fields)
            yield result
        except (DBAPIError, SQLAlchemyError):
            log_database_error("Database error querying host inventory")
            log_audit_event(
                ACTION_DATA_ACCESS,
                RESULT_FAILURE,
                level="error",
                error_code=500,
                phase="stream-consumed" if opened else "stream-open-failed",
                **access_fields,
            )
            raise HTTPException(status_code=500, detail="Error querying host inventory") from None

    return query_host_inventory


# The two dependencies endpoints can depend on. Building them at import time
# only creates the two functions; neither runs a query until a request is
# handled. Which one an endpoint depends on decides whether that endpoint's
# query reads the package columns.
#
# Default: includes installed packages and dnf modules.
query_host_inventory = host_inventory_query()

# Slim: for callers that only need the OS version and the installed products.
query_host_inventory_without_packages = host_inventory_query(include_packages=False)


async def query_host_inventory_by_ids(
    org_id: str,
    session: AsyncSession,
    settings: Settings,
    host_groups: t.Collection[str | None],
    host_ids: t.Collection[UUID],
    include_packages: bool = True,
    tags: t.Collection[str] = (),
) -> AsyncResult[t.Any]:
    """Read inventory rows for these host ids, still limited to permitted groups.

    host_groups comes from get_allowed_host_groups (RBAC v1 or Kessel). An empty
    set means the caller may read every host in the org. The id list narrows
    that set further. A requested id in another org, or outside the permitted
    groups, is not returned. Duplicate ids are ignored.

    The id list is one bound uuid array, including when it contains thousands
    of values. In dev mode the query reads the local fixture org.

    Pass include_packages=False for callers that only need the OS version and
    the installed products. The default keeps packages and dnf modules.
    """
    if settings.dev:
        org_id = "1234"

    unique_host_ids = list(dict.fromkeys(host_ids))
    query = _build_host_inventory_query(
        host_groups=host_groups,
        host_ids=unique_host_ids,
        include_packages=include_packages,
        tags=tags,
    )
    statement = text(textwrap.dedent(query)).bindparams(bindparam("host_ids", type_=ARRAY(PG_UUID(as_uuid=True))))

    try:
        return await session.stream(
            statement,
            params={
                "org_id": org_id,
                "major": None,
                "minor": None,
                "host_groups": list(host_groups),
                "host_ids": unique_host_ids,
                "tags": list(tags),
            },
        )
    except (DBAPIError, SQLAlchemyError):
        log_database_error("Database error querying host inventory")
        raise HTTPException(status_code=500, detail="Error querying host inventory") from None


async def query_accessible_host_uuids(
    org_id: t.Annotated[str, Depends(decode_header)],
    session: t.Annotated[AsyncSession, Depends(get_db)],
    settings: t.Annotated[Settings, Depends(Settings.create)],
    host_groups: t.Annotated[set[str | None], Depends(get_allowed_host_groups)],
    scope_tags: t.Annotated[list[str], Depends(get_scope_tags)],
) -> AsyncGenerator[AsyncResult[t.Any]]:
    """List host ids from the Hosts database that this caller may read.

    get_allowed_host_groups runs first. It raises 403 when the caller has no
    inventory access, and otherwise returns the groups to filter on. An empty
    set means unrestricted access to the org's hosts. In dev mode that check
    skips the RBAC and Kessel calls (see query_rbac and
    _allowed_host_groups_kessel) and this query reads the local fixture org.

    Only h.id is selected. System profile columns are not read.
    """
    if settings.dev:
        # Local fixture data is loaded under this org. Ignore the identity
        # header so a request without one still returns hosts.
        org_id = "1234"

    query = _build_host_uuids_query(host_groups, scope_tags)

    try:
        result = await session.stream(
            text(textwrap.dedent(query)),
            params={
                "org_id": org_id,
                "host_groups": list(host_groups),
                "tags": list(scope_tags),
            },
        )
        yield result
    except (DBAPIError, SQLAlchemyError):
        log_database_error("Database error listing host UUIDs")
        raise HTTPException(status_code=500, detail="Error querying host inventory") from None


# Product IDs for lifecycle type classification.
# Must match the priority chain in get_lifecycle_type(): mainline < EUS < ELS < E4S
# Sources:
#   https://downloads.corp.redhat.com/internal/products
#   https://github.com/RedHatInsights/rhsm-subscriptions/tree/main/swatch-product-configuration/src/main/resources/subscription_configs/RHEL
_EUS_PRODUCT_IDS = ("70", "73", "75")
_ELS_PRODUCT_IDS = ("204",)
_E4S_PRODUCT_IDS = ("146", "241", "323", "388", "389")
_ALL_EXTENDED_PRODUCT_IDS = (*_EUS_PRODUCT_IDS, *_ELS_PRODUCT_IDS, *_E4S_PRODUCT_IDS)


def get_lifecycle_type(products: list[dict[str, str]]) -> LifecycleType:
    """Calculate lifecycle type based on the product ID.

    Mainline < EUS < ELS < E4S < AUS

    See _EUS_PRODUCT_IDS, _ELS_PRODUCT_IDS, _E4S_PRODUCT_IDS for the
    product ID mappings and their sources.
    """
    ids = {item.get("id") for item in products}
    type = LifecycleType.mainline

    if any(id in ids for id in _EUS_PRODUCT_IDS):
        type = LifecycleType.eus

    if any(id in ids for id in _ELS_PRODUCT_IDS):
        type = LifecycleType.els

    if any(id in ids for id in _E4S_PRODUCT_IDS):
        type = LifecycleType.e4s

    return type


def sort_attrs(attr, /, *attrs) -> t.Callable:
    """Return a callable that gets the specific attributes and returns them
    as a tuple for the purpose of sorting.

    Values of None and "" are sorted lower than other integers
    """

    def _getter(item):
        sort_order = []
        for a in (attr, *attrs):
            current_attr = getattr(item, a)
            if current_attr is None:
                sort_order.append(-2)
            elif current_attr == "":
                sort_order.append(-1)
            else:
                sort_order.append(current_attr)

        return tuple(sort_order)

    return _getter


def ensure_date(value: str | date):
    """Ensure the date value is a date object."""
    if isinstance(value, date):
        return value

    try:
        return date.fromisoformat(value)
    except (ValueError, TypeError):
        raise ValueError("Date must be in ISO 8601 format")


def _normalize_version(stream: str) -> t.Tuple[int, int, int]:
    """Returns a tuple of major, minor and micro for a given stream."""
    if stream.casefold() == "rhel8":
        return (8, 0, 0)

    versions = stream.split(".")
    versions.reverse()
    major = int(versions.pop())
    minor = int(versions.pop()) if versions else 0
    micro = int(versions.pop()) if versions else 0

    return (major, minor, micro)


def streams_lt(a: str, b: str):
    """Return True if stream a is less than stream b."""
    try:
        return _normalize_version(a) < _normalize_version(b)
    except ValueError:
        return a < b


def rhel_major_minor(system: RowMapping) -> tuple[int, int | None]:
    # First, try operating_system
    if system.get("os_major") is not None:
        return (system["os_major"], system["os_minor"])

    # If we don't have the data in operating_system, fall back to os_release
    if (os_release := system.get("os_release")) is not None:
        major, minor = tuple(int(n) for n in os_release.split("."))[:2]
        return (major, minor)

    raise ValueError


def extend_openapi(app: FastAPI, path_prefix: str | None = None):
    """Build an OpenAPI schema, optionally scoped to one API version prefix.

    When ``path_prefix`` is None, returns the unfiltered schema with absolute
    path keys (used by root ``/openapi.json`` / local ``/docs``).

    When ``path_prefix`` is set (e.g. ``/api/roadmap/v1``), keeps only paths
    under that prefix and rewrites keys to be relative to it so Console API
    Docs does not double-prepend the server base.
    """

    def _extend_openapi() -> dict[str, t.Any]:
        if path_prefix is None:
            if app.openapi_schema:
                return app.openapi_schema
        else:
            cache: dict[str, dict[str, t.Any]] | None = getattr(app.state, "openapi_schema_by_prefix", None)
            if cache is not None and path_prefix in cache:
                return cache[path_prefix]

        schema = get_openapi(
            title=app.title,
            version=app.version,
            openapi_version=app.openapi_version,
            summary=app.summary,
            description=app.description,
            terms_of_service=app.terms_of_service,
            contact=app.contact,
            license_info=app.license_info,
            routes=app.routes,
            webhooks=app.webhooks.routes,
            tags=app.openapi_tags,
            servers=app.servers,
            separate_input_output_schemas=app.separate_input_output_schemas,
        )

        if path_prefix is not None:
            filtered_paths: dict[str, t.Any] = {}
            for path, item in schema.get("paths", {}).items():
                if path.startswith(path_prefix):
                    relative = path.removeprefix(path_prefix) or "/"
                    filtered_paths[relative] = item
            schema["paths"] = filtered_paths
            schema["servers"] = [{"url": path_prefix}]

        schema["components"]["securitySchemes"] = {
            "Authorization": {
                "in": "header",
                "name": "Authorization",
                "type": "apiKey",
            }
        }
        # Set the default API security scheme
        schema["security"] = [{"Authorization": []}]

        if path_prefix is None:
            app.openapi_schema = schema
            return app.openapi_schema

        cache = getattr(app.state, "openapi_schema_by_prefix", None)
        if cache is None:
            cache = {}
            app.state.openapi_schema_by_prefix = cache
        cache[path_prefix] = schema
        return schema

    return _extend_openapi


def _lifecycle_type_sql_filter(
    lifecycle_type: LifecycleType,
) -> tuple[str, dict[str, list[str]]]:
    """Build a SQL WHERE clause fragment that filters hosts by lifecycle type.

    Returns a tuple of (sql_fragment, params_dict). The SQL fragment uses named
    bind parameters (via ``= ANY(:name)``) rather than interpolated values.

    Replicates the priority chain in get_lifecycle_type():
    mainline < EUS < ELS < E4S. A host is classified at the highest matching
    level, so lower-level filters must exclude hosts that match higher levels.
    """
    products_col = "COALESCE(spd.installed_products, '[]'::jsonb)"

    counter: dict[str, int] = {"n": 0}

    def _next_param(ids: tuple[str, ...]) -> tuple[str, str, list[str]]:
        """Return (param_name, :param_name, list_of_ids) for a unique bind parameter."""
        counter["n"] += 1
        name = f"lc_pids_{counter['n']}"
        return name, f":{name}", list(ids)

    def _exists(ids: tuple[str, ...]) -> tuple[str, dict[str, list[str]]]:
        name, placeholder, values = _next_param(ids)
        sql = f"EXISTS (SELECT 1 FROM jsonb_array_elements({products_col}) AS p WHERE p->>'id' = ANY({placeholder}))"
        return sql, {name: values}

    def _not_exists(ids: tuple[str, ...]) -> tuple[str, dict[str, list[str]]]:
        name, placeholder, values = _next_param(ids)
        sql = (
            f"NOT EXISTS (SELECT 1 FROM jsonb_array_elements({products_col}) AS p WHERE p->>'id' = ANY({placeholder}))"
        )
        return sql, {name: values}

    if lifecycle_type == LifecycleType.e4s:
        return _exists(_E4S_PRODUCT_IDS)
    elif lifecycle_type == LifecycleType.els:
        ex_sql, ex_p = _exists(_ELS_PRODUCT_IDS)
        nex_sql, nex_p = _not_exists(_E4S_PRODUCT_IDS)
        return f"{ex_sql} AND {nex_sql}", {**ex_p, **nex_p}
    elif lifecycle_type == LifecycleType.eus:
        higher = (*_ELS_PRODUCT_IDS, *_E4S_PRODUCT_IDS)
        ex_sql, ex_p = _exists(_EUS_PRODUCT_IDS)
        nex_sql, nex_p = _not_exists(higher)
        return f"{ex_sql} AND {nex_sql}", {**ex_p, **nex_p}
    else:
        return _not_exists(_ALL_EXTENDED_PRODUCT_IDS)


async def query_rhel_systems(
    org_id: str,
    session: AsyncSession,
    settings: Settings,
    host_groups: set[str | None],
    major: int,
    minor: int,
    tags: t.Collection[str] = (),
    lifecycle_type: LifecycleType = LifecycleType.mainline,
    offset: int = 0,
    limit: int = 10,
    search: str | None = None,
) -> PaginatedSystemsResponse:
    """Query paginated host details for a specific RHEL version and lifecycle type."""
    if settings.dev:
        org_id = "1234"

    lifecycle_filter, lifecycle_params = _lifecycle_type_sql_filter(lifecycle_type)

    # Build host groups filter (reuses the pattern from query_host_inventory)
    host_groups_filter = ""
    if host_groups:
        ungrouped_query = (
            "EXISTS (SELECT 1 FROM jsonb_array_elements(h.groups::jsonb) AS group_obj "
            "WHERE (group_obj->>'ungrouped')::boolean = true)"
        )
        grouped_query = (
            "EXISTS (SELECT 1 FROM jsonb_array_elements(h.groups::jsonb) AS group_obj "
            "WHERE group_obj->>'id' = ANY(:host_groups))"
        )
        if None in host_groups:
            if len(host_groups) > 1:
                host_groups_filter = f"AND ({ungrouped_query} OR {grouped_query})"
            else:
                host_groups_filter = f"AND {ungrouped_query}"
        else:
            host_groups_filter = f"AND {grouped_query}"

    # Same scope tag filter as the other host reads. _tags_filter already
    # carries its own leading AND. See _TAGS_FILTER.
    tags_filter = _tags_filter(tags)

    search_filter = ""
    if search:
        search_filter = "AND h.display_name ILIKE :search_pattern"

    # Match v1's host classification logic: v1 skips hosts where os_name IS NULL
    # but does NOT filter by os_name='RHEL' — any non-null os_name passes.
    # Then rhel_major_minor() extracts (major, minor) from operating_system JSONB
    # or falls back to parsing os_release. We replicate both behaviors here.
    version_match = """(
            (
                (sps.operating_system ->> 'name') IS NOT NULL
                AND (sps.operating_system ->> 'major') = :major
                AND (sps.operating_system ->> 'minor') = :minor
            )
            OR (
                (sps.operating_system ->> 'name') IS NOT NULL
                AND sps.operating_system ->> 'major' IS NULL
                AND sps.os_release IS NOT NULL
                AND split_part(sps.os_release, '.', 1) = :major
                AND split_part(sps.os_release, '.', 2) = :minor
            )
        )"""

    base_where = f"""
        WHERE h.org_id = :org_id
          AND {version_match}
          AND {lifecycle_filter}
          {host_groups_filter}
          {tags_filter}
          {search_filter}
    """

    base_from = """
        FROM hbi.hosts h
          INNER JOIN hbi.system_profiles_static sps
            ON h.id = sps.host_id AND h.org_id = sps.org_id
          LEFT JOIN hbi.system_profiles_dynamic spd
            ON h.id = spd.host_id AND h.org_id = spd.org_id
    """

    count_query = f"SELECT COUNT(*) {base_from} {base_where}"
    data_query = f"""
        SELECT h.id, h.display_name,
               COALESCE(
                   (sps.operating_system -> 'major')::int,
                   split_part(sps.os_release, '.', 1)::int
               ) AS os_major,
               COALESCE(
                   (sps.operating_system -> 'minor')::int,
                   split_part(sps.os_release, '.', 2)::int
               ) AS os_minor
        {base_from}
        {base_where}
        ORDER BY h.display_name ASC, h.id ASC
        LIMIT :limit OFFSET :offset
    """

    params: dict[str, t.Any] = {
        "org_id": org_id,
        "major": str(major),
        "minor": str(minor),
        "host_groups": list(host_groups),
        "tags": list(tags),
        "limit": limit,
        "offset": offset,
        **lifecycle_params,
    }
    if search:
        escaped = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        params["search_pattern"] = f"%{escaped}%"

    # As in query_host_inventory, reading this org's hosts is access to Red Hat
    # Restricted (+PII) data and is recorded as an event of interest. The
    # caller's search term is not logged; it is user supplied and may name a
    # customer's systems.
    access_fields = {
        "resource": "host_inventory",
        "data_classification": "red-hat-restricted",
        "os_major": major,
        "os_minor": minor,
        "lifecycle_type": lifecycle_type.value,
        "scope": "unrestricted" if not host_groups else "host_groups",
        "host_group_count": len(host_groups),
        "scope_tag_count": len(tags),
        "searched": search is not None,
    }

    try:
        count_result = await session.execute(text(count_query), params)
        total = count_result.scalar() or 0

        data_result = await session.execute(text(data_query), params)
        rows = data_result.mappings().all()
    except (DBAPIError, SQLAlchemyError):
        log_database_error("Database error querying RHEL systems")
        log_audit_event(ACTION_DATA_ACCESS, RESULT_FAILURE, level="error", error_code=500, **access_fields)
        raise HTTPException(status_code=500, detail="Error querying host inventory") from None

    log_audit_event(ACTION_DATA_ACCESS, RESULT_SUCCESS, record_count=len(rows), **access_fields)

    systems = [
        SystemInfo(
            id=row["id"],
            display_name=row["display_name"],
            os_major=row["os_major"],
            os_minor=row["os_minor"],
        )
        for row in rows
    ]

    return PaginatedSystemsResponse(
        meta=Meta(count=len(systems), total=total),
        data=systems,
    )
