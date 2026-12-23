"""The on-premise authorization mode, exercised through the real dependency.

These tests deliberately do not override get_allowed_host_groups, which is
what the other relevant-endpoint tests do. The point here is that the real
authorization path runs and permits the read, because that path answering 403
is what stopped /relevant/ working under IoP.
"""

import pytest
import structlog

from sqlalchemy.ext.asyncio import AsyncSession

from roadmap.audit import ACTION_AUTHZ
from roadmap.config import Settings


@pytest.fixture
def iop_mode(monkeypatch):
    monkeypatch.setenv("ROADMAP_IOP_ENABLED", "true")
    Settings.create.cache_clear()
    yield
    Settings.create.cache_clear()


RELEVANT_ENDPOINTS = (
    "/relevant/lifecycle/rhel",
    "/relevant/lifecycle/app-streams",
    "/relevant/upcoming-changes",
)


@pytest.mark.parametrize("endpoint", RELEVANT_ENDPOINTS)
def test_relevant_endpoints_are_not_refused_on_premise(iop_mode, api_prefix, client, endpoint):
    """Without this mode every one of these answers 403 on-premise, because
    get_allowed_host_groups asks an RBAC service that is not deployed there."""
    client.app.dependency_overrides = {}

    response = client.get(f"{api_prefix}{endpoint}")

    assert response.status_code != 403, response.text
    assert response.status_code == 200, response.text


@pytest.mark.parametrize("endpoint", RELEVANT_ENDPOINTS)
def test_the_same_endpoints_are_refused_without_it(api_prefix, client, endpoint):
    """The hosted path is unchanged: no RBAC service reachable in tests, so
    the caller has no inventory permissions and is refused. This is the
    behaviour the mode above deliberately departs from."""
    client.app.dependency_overrides = {}

    response = client.get(f"{api_prefix}{endpoint}")

    assert response.status_code == 403, response.text


def test_scope_tags_still_narrow_an_on_premise_read(iop_mode, api_prefix, client):
    """The mode grants no group restriction, not no restriction. A tag that
    matches no host must return nothing rather than everything."""
    client.app.dependency_overrides = {}

    response = client.get(f"{api_prefix}/relevant/lifecycle/rhel", params={"tags": "sat_iam/scope=nobody"})

    assert response.status_code == 200, response.text
    assert response.json()["data"] == []


def test_a_malformed_tag_is_refused_on_premise(iop_mode, api_prefix, client):
    client.app.dependency_overrides = {}

    response = client.get(f"{api_prefix}/relevant/lifecycle/rhel", params={"tags": f"ns/key={'x' * 300}"})

    assert response.status_code == 400, response.text


# A tag no fixture host carries, and the jsonb containment operand it has to
# become once it reaches the database.
SCOPE_TAG = "sat_iam/scope=nobody"
BOUND_TAG = '{"sat_iam":{"scope":["nobody"]}}'

# Any id works. These routes filter by id in the same statement that carries
# the tag filter, so the read still has to be scoped even when the caller
# names the hosts it wants.
A_HOST_ID = "00000000-0000-0000-0000-000000000001"

# Every route that reads hosts, with the request that reaches its read. The
# v2 systems route is the one worth having here: the others also narrow by
# host id, so dropping the tag filter there leaks only hosts the caller
# already named, while this one narrows by version alone and would return
# every matching host in the organization.
HOST_READS = (
    pytest.param(
        "POST",
        "/api/roadmap/v1/relevant/lifecycle/rhel/hosts",
        {"host_ids": [A_HOST_ID]},
        id="v1-lifecycle-rhel-hosts",
    ),
    pytest.param(
        "POST",
        "/api/roadmap/v1/relevant/lifecycle/app-streams/hosts",
        {"host_ids": [A_HOST_ID]},
        id="v1-app-streams-hosts",
    ),
    pytest.param(
        "POST",
        "/api/roadmap/v1/relevant/upcoming-changes/hosts",
        {"host_ids": [A_HOST_ID]},
        id="v1-upcoming-changes-hosts",
    ),
    pytest.param(
        "GET",
        "/api/roadmap/v2/relevant/lifecycle/rhel/9/4/systems",
        None,
        id="v2-rhel-systems",
    ),
)


@pytest.fixture
def bound_parameters(monkeypatch):
    """Collect the parameters of every statement the request sends.

    Asserting on results would not catch this. A read that has lost its tag
    filter returns more hosts, not an error, and on fixture data that no tag
    matches it can return the same empty list either way. The filter either
    reaches the database or it does not, so that is what this looks at.
    """
    captured: list[dict] = []

    for method_name in ("stream", "execute"):
        original = getattr(AsyncSession, method_name)

        async def record(self, statement, params=None, *args, _original=original, **kwargs):
            if isinstance(params, dict):
                captured.append(params)

            return await _original(self, statement, params, *args, **kwargs)

        monkeypatch.setattr(AsyncSession, method_name, record)

    return captured


@pytest.mark.parametrize(("method", "path", "body"), HOST_READS)
def test_every_host_read_binds_the_scope_tag(iop_mode, client, bound_parameters, method, path, body):
    """Remove `tags=scope_tags` from any one of these call sites and this
    fails. Without it the read falls back to an empty tag default, which adds
    no filter at all, so the caller sees the whole organization."""
    client.app.dependency_overrides = {}

    response = client.request(method, path, params={"tags": SCOPE_TAG}, json=body)

    assert response.status_code == 200, response.text
    assert bound_parameters, "the request never reached the database"
    assert any(params.get("tags") == [BOUND_TAG] for params in bound_parameters), (
        f"no statement bound the scope tag; saw {[params.get('tags') for params in bound_parameters]}"
    )


def unscoped_read_events(events):
    """The audit records saying a request arrived with no usable scope tag."""
    return [
        event for event in events if event.get("action") == ACTION_AUTHZ and "no scope tags" in event.get("reason", "")
    ]


def test_a_blank_tag_is_audited_as_an_unscoped_read(iop_mode, api_prefix, client):
    """`?tags=` is not a filter, so the read is organization-wide and has to
    be recorded as such. Testing the raw parameter instead of the parsed tags
    would miss this: the list is [""], which is not empty."""
    client.app.dependency_overrides = {}

    with structlog.testing.capture_logs() as events:
        response = client.get(f"{api_prefix}/relevant/lifecycle/rhel", params={"tags": ""})

    assert response.status_code == 200, response.text
    assert unscoped_read_events(events), events


def test_a_blank_tag_alongside_a_real_one_is_not_audited(iop_mode, api_prefix, client):
    """The read is scoped, so there is nothing to warn about. A warning here
    would train readers to ignore the one above."""
    client.app.dependency_overrides = {}

    with structlog.testing.capture_logs() as events:
        response = client.get(f"{api_prefix}/relevant/lifecycle/rhel", params=[("tags", ""), ("tags", SCOPE_TAG)])

    assert response.status_code == 200, response.text
    assert not unscoped_read_events(events), events
