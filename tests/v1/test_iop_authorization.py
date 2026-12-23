"""The on-premise authorization mode, exercised through the real dependency.

These tests deliberately do not override get_allowed_host_groups, which is
what the other relevant-endpoint tests do. The point here is that the real
authorization path runs and permits the read, because that path answering 403
is what stopped /relevant/ working under IoP.
"""

import pytest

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
