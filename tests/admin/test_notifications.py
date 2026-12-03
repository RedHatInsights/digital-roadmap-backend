"""Tests for admin notification endpoints (lifecycle and roadmap)."""

from __future__ import annotations

from dataclasses import dataclass
from unittest.mock import AsyncMock

import pytest

from notificator.kafka import KafkaBrokersNotConfigured
from notificator.notificator_config import SubscriptionType
from roadmap.admin.notifications.lifecycle import kind as lifecycle_kind
from roadmap.admin.notifications.roadmap import kind as roadmap_kind
from roadmap.config import Settings


LIFECYCLE_CUSTOM_URL = "/api/roadmap/admin/notifications/lifecycle/custom"
LIFECYCLE_ALL_URL = "/api/roadmap/admin/notifications/lifecycle/all"
LIFECYCLE_SUBSCRIBED_URL = "/api/roadmap/admin/notifications/lifecycle/subscribed-orgs"

ROADMAP_CUSTOM_URL = "/api/roadmap/admin/notifications/roadmap/custom"
ROADMAP_ALL_URL = "/api/roadmap/admin/notifications/roadmap/all"
ROADMAP_SUBSCRIBED_URL = "/api/roadmap/admin/notifications/roadmap/subscribed-orgs"


@pytest.fixture(autouse=True)
def mock_lifecycle_send(mocker):
    """Prevent real lifecycle notification calls in all tests."""
    return mocker.patch.object(lifecycle_kind, "send", new_callable=AsyncMock)


@pytest.fixture(autouse=True)
def mock_roadmap_send(mocker):
    """Prevent real roadmap notification calls in all tests."""
    return mocker.patch.object(roadmap_kind, "send", new_callable=AsyncMock)


@pytest.fixture()
def mock_get_org_ids(mocker):
    """Mock the subscription lookup used by the subscribed-orgs endpoint."""
    return mocker.patch("roadmap.admin.notifications.get_org_ids", new_callable=AsyncMock)


@pytest.fixture(params=["stage", "perf"])
def _non_prod_env_name(request, monkeypatch):
    """Run the test under each non-production ENV_NAME app-interface sets.

    app-interface passes ENV_NAME per target: "stage" and "prod" in
    data/services/insights/roadmap/deploy.yml, "perf" in deploy-perf.yml.
    Ephemeral leaves it to bonfire. The guard must hold under every one of
    them, which is the point of not reading the value at all.
    """
    monkeypatch.setenv("ROADMAP_ENV_NAME", request.param)
    Settings.create.cache_clear()
    yield
    Settings.create.cache_clear()


@pytest.fixture()
def _auth_disabled(monkeypatch):
    """Explicitly turn the admin auth guard off."""
    monkeypatch.setenv("ROADMAP_ADMIN_AUTH_REQUIRED", "false")
    Settings.create.cache_clear()
    yield
    Settings.create.cache_clear()


@dataclass
class NotificationEndpoints:
    """Holds URLs, subscription, and mock for one notification type under test."""

    label: str
    custom_url: str
    all_url: str
    subscribed_url: str
    subscription: SubscriptionType
    mock_send: AsyncMock


@pytest.fixture(params=["lifecycle", "roadmap"])
def endpoints(request, mock_lifecycle_send, mock_roadmap_send):
    """Parametrized fixture providing URLs and mock for each notification type."""
    if request.param == "lifecycle":
        return NotificationEndpoints(
            label="lifecycle",
            custom_url=LIFECYCLE_CUSTOM_URL,
            all_url=LIFECYCLE_ALL_URL,
            subscribed_url=LIFECYCLE_SUBSCRIBED_URL,
            subscription=lifecycle_kind.subscription,
            mock_send=mock_lifecycle_send,
        )
    elif request.param == "roadmap":
        return NotificationEndpoints(
            label="roadmap",
            custom_url=ROADMAP_CUSTOM_URL,
            all_url=ROADMAP_ALL_URL,
            subscribed_url=ROADMAP_SUBSCRIBED_URL,
            subscription=roadmap_kind.subscription,
            mock_send=mock_roadmap_send,
        )
    else:
        raise ValueError(f"Invalid notification type: {request.param}")


# -- Auth guard (router-level, tested once with lifecycle endpoints) -----------


class TestAdminAuthGuard:
    """The is_internal check must block unauthenticated and external callers.

    No environment fixture here on purpose: the guard is on by default and
    must not depend on the value of env_name.
    """

    def test_no_identity_header_returns_401(self, anonymous_client):
        response = anonymous_client.post(LIFECYCLE_CUSTOM_URL, json={"org_ids": 1})

        assert response.status_code == 401
        assert "Missing x-rh-identity" in response.json()["detail"]

    def test_invalid_identity_header_returns_401(self, client):
        response = client.post(
            LIFECYCLE_CUSTOM_URL,
            json={"org_ids": 1},
            headers={"x-rh-identity": "not-valid-base64!!!"},
        )

        assert response.status_code == 401
        assert "Invalid x-rh-identity" in response.json()["detail"]

    def test_external_user_returns_403(self, client, external_headers):
        response = client.post(
            LIFECYCLE_CUSTOM_URL,
            json={"org_ids": 1},
            headers=external_headers,
        )

        assert response.status_code == 403
        assert "restricted to internal users" in response.json()["detail"]

    def test_external_user_blocked_on_get(self, client, external_headers):
        response = client.get(LIFECYCLE_SUBSCRIBED_URL, headers=external_headers)

        assert response.status_code == 403

    def test_internal_user_passes(self, admin_client):
        response = admin_client.post(LIFECYCLE_CUSTOM_URL, json={"org_ids": 1})

        assert response.status_code == 202

    @pytest.mark.parametrize("user", (["is_internal"], "is_internal", 1, True), ids=("list", "str", "int", "bool"))
    def test_non_object_user_returns_401(self, client, identity_header_for, user):
        """A truthy non-object identity.user is refused, not a 500.

        The header is caller-supplied, so identity.user need not be an object.
        A value like ["is_internal"] is truthy, so it used to reach .get() and
        raise AttributeError out of the dependency.
        """
        response = client.post(
            LIFECYCLE_CUSTOM_URL,
            json={"org_ids": 1},
            headers=identity_header_for({"org_id": "123", "type": "User", "user": user}),
        )

        assert response.status_code == 401
        assert "Invalid x-rh-identity" in response.json()["detail"]

    @pytest.mark.parametrize(
        "is_internal",
        ("False", "false", "no", 1, ["internal"], {"internal": True}),
        ids=("str-False", "str-false", "str-no", "int", "list", "dict"),
    )
    def test_truthy_non_boolean_is_internal_returns_403(self, client, identity_header_for, is_internal):
        """Only a real boolean True grants access.

        is_internal comes from the caller-supplied header, so it need not be a
        boolean. bool("False") is True, so a falsiness check on the raw value
        would let a string through.
        """
        response = client.post(
            LIFECYCLE_CUSTOM_URL,
            json={"org_ids": 1},
            headers=identity_header_for(
                {
                    "org_id": "123",
                    "type": "User",
                    "user": {"is_internal": is_internal, "username": "test@redhat.com"},
                }
            ),
        )

        assert response.status_code == 403
        assert "restricted to internal users" in response.json()["detail"]


class TestAdminAuthGuardOutsideProd:
    """Regression: the guard must hold in the environments that skipped it.

    The guard used to run only when env_name was exactly "prod". That matched
    in production, so production was protected, but app-interface sets
    ENV_NAME per target and stage, perf and ephemeral therefore skipped the
    check entirely: routes that dispatch real email to every subscribed org
    answered unauthenticated requests. The fix is not a better string to
    compare against. An authorization decision should not read env_name at
    all, where one app-interface edit can turn it off anywhere.
    """

    @pytest.fixture(autouse=True)
    def _env(self, _non_prod_env_name):
        pass

    def test_no_identity_header_still_returns_401(self, anonymous_client):
        response = anonymous_client.post(LIFECYCLE_CUSTOM_URL, json={"org_ids": 1})

        assert response.status_code == 401

    def test_external_user_still_returns_403(self, client, external_headers):
        response = client.post(
            LIFECYCLE_CUSTOM_URL,
            json={"org_ids": 1},
            headers=external_headers,
        )

        assert response.status_code == 403

    def test_broadcast_trigger_is_not_dispatched(self, anonymous_client, mock_lifecycle_send):
        """The unauthenticated mass-email path must never reach the sender."""
        response = anonymous_client.post(
            LIFECYCLE_ALL_URL,
            params={"dryrun": "false"},
            json={"confirm_all": True},
        )

        assert response.status_code == 401
        mock_lifecycle_send.assert_not_awaited()


class TestAdminAuthGuardExplicitlyDisabled:
    """Turning the guard off is possible, but only as a deliberate setting."""

    @pytest.fixture(autouse=True)
    def _disabled(self, _auth_disabled):
        pass

    def test_no_header_allowed_when_disabled(self, anonymous_client):
        response = anonymous_client.post(LIFECYCLE_CUSTOM_URL, json={"org_ids": 1})

        assert response.status_code == 202

    def test_external_user_allowed_when_disabled(self, client, external_headers):
        response = client.post(
            LIFECYCLE_CUSTOM_URL,
            json={"org_ids": 1},
            headers=external_headers,
        )

        assert response.status_code == 202


# -- Request validation (shared Pydantic models, tested once) ------------------


class TestCustomEndpointValidation:
    """Pydantic validation on the custom trigger request body."""

    def test_missing_body_returns_422(self, admin_client):
        response = admin_client.post(LIFECYCLE_CUSTOM_URL)

        assert response.status_code == 422

    def test_invalid_org_ids_type_returns_422(self, admin_client):
        response = admin_client.post(LIFECYCLE_CUSTOM_URL, json={"org_ids": "not-an-int"})

        assert response.status_code == 422

    def test_empty_org_ids_returns_422(self, admin_client):
        response = admin_client.post(LIFECYCLE_CUSTOM_URL, json={"org_ids": []})

        assert response.status_code == 422

    def test_negative_org_id_returns_422(self, admin_client):
        response = admin_client.post(LIFECYCLE_CUSTOM_URL, json={"org_ids": [-1]})

        assert response.status_code == 422


# -- Trigger endpoints (parametrized over both notification types) -------------


class TestTriggerNotification:
    """Custom and broadcast trigger endpoints, parametrized over lifecycle and roadmap."""

    def test_custom_success_single_org(self, admin_client, endpoints):
        response = admin_client.post(f"{endpoints.custom_url}?dryrun=false", json={"org_ids": 42})

        assert response.status_code == 202
        body = response.json()
        assert body == {
            "message": f"{endpoints.label.capitalize()} notification accepted",
            "requested_org_ids": [42],
            "dry_run": False,
            "force_email": False,
        }
        endpoints.mock_send.assert_awaited_once_with(override_org_ids=[42], dry_run=False, force_email=False)

    def test_custom_with_force_email(self, admin_client, endpoints):
        response = admin_client.post(f"{endpoints.custom_url}?dryrun=false", json={"org_ids": 42, "force_email": True})

        assert response.status_code == 202
        body = response.json()
        assert body["force_email"] is True
        endpoints.mock_send.assert_awaited_once_with(override_org_ids=[42], dry_run=False, force_email=True)

    def test_custom_deduplicates_and_sorts_org_ids(self, admin_client, endpoints):
        response = admin_client.post(f"{endpoints.custom_url}?dryrun=false", json={"org_ids": [3, 1, 3, 2]})

        assert response.status_code == 202
        assert response.json()["requested_org_ids"] == [1, 2, 3]
        endpoints.mock_send.assert_awaited_once_with(override_org_ids=[1, 2, 3], dry_run=False, force_email=False)

    def test_custom_background_failure_still_returns_202(self, admin_client, endpoints):
        endpoints.mock_send.side_effect = RuntimeError("failed for 1/1 orgs")

        response = admin_client.post(f"{endpoints.custom_url}?dryrun=false", json={"org_ids": 42})

        assert response.status_code == 202
        endpoints.mock_send.assert_awaited_once_with(override_org_ids=[42], dry_run=False, force_email=False)

    def test_custom_kafka_not_configured_still_returns_202(self, admin_client, endpoints):
        endpoints.mock_send.side_effect = KafkaBrokersNotConfigured("no brokers")

        response = admin_client.post(f"{endpoints.custom_url}?dryrun=false", json={"org_ids": 42})

        assert response.status_code == 202
        endpoints.mock_send.assert_awaited_once_with(override_org_ids=[42], dry_run=False, force_email=False)

    def test_all_requires_confirmation(self, admin_client, endpoints):
        response = admin_client.post(endpoints.all_url, json={"confirm_all": False})

        assert response.status_code == 400
        assert "confirm_all=true" in response.json()["detail"]

    def test_all_accepts_and_triggers_background(self, admin_client, endpoints):
        response = admin_client.post(f"{endpoints.all_url}?dryrun=false", json={"confirm_all": True})

        assert response.status_code == 202
        assert response.json() == {
            "message": f"{endpoints.label.capitalize()} notification accepted",
            "dry_run": False,
            "force_email": False,
        }
        endpoints.mock_send.assert_awaited_once_with(override_org_ids=None, dry_run=False, force_email=False)

    def test_all_with_force_email(self, admin_client, endpoints):
        response = admin_client.post(
            f"{endpoints.all_url}?dryrun=false", json={"confirm_all": True, "force_email": True}
        )

        assert response.status_code == 202
        body = response.json()
        assert body["force_email"] is True
        endpoints.mock_send.assert_awaited_once_with(override_org_ids=None, dry_run=False, force_email=True)

    def test_all_background_failure_still_returns_202(self, admin_client, endpoints):
        endpoints.mock_send.side_effect = RuntimeError("batch failed")

        response = admin_client.post(f"{endpoints.all_url}?dryrun=false", json={"confirm_all": True})

        assert response.status_code == 202
        endpoints.mock_send.assert_awaited_once_with(override_org_ids=None, dry_run=False, force_email=False)


# -- Subscribed orgs endpoint (parametrized) -----------------------------------


class TestSubscribedOrgs:
    """GET subscribed-orgs endpoint, parametrized over lifecycle and roadmap."""

    def test_returns_subscribed_org_ids(self, admin_client, endpoints, mock_get_org_ids):
        mock_get_org_ids.return_value = [1, 2, 3]

        response = admin_client.get(endpoints.subscribed_url)

        assert response.status_code == 200
        assert response.json() == {"org_ids": [1, 2, 3], "count": 3}
        mock_get_org_ids.assert_awaited_once_with(endpoints.subscription)

    def test_returns_empty_list_when_no_subscriptions(self, admin_client, endpoints, mock_get_org_ids):
        mock_get_org_ids.return_value = []

        response = admin_client.get(endpoints.subscribed_url)

        assert response.status_code == 200
        assert response.json() == {"org_ids": [], "count": 0}
        mock_get_org_ids.assert_awaited_once_with(endpoints.subscription)

    def test_returns_503_when_subscriptions_url_not_configured(self, admin_client, endpoints, mock_get_org_ids):
        mock_get_org_ids.side_effect = RuntimeError("ROADMAP_SUBSCRIPTIONS_URL is not configured")

        response = admin_client.get(endpoints.subscribed_url)

        assert response.status_code == 503
        assert "ROADMAP_SUBSCRIPTIONS_URL is not configured" in response.json()["detail"]
        mock_get_org_ids.assert_awaited_once_with(endpoints.subscription)

    def test_returns_500_on_unexpected_error(self, admin_client, endpoints, mock_get_org_ids):
        mock_get_org_ids.side_effect = Exception("connection timeout")

        response = admin_client.get(endpoints.subscribed_url)

        assert response.status_code == 500
        assert "Failed to fetch subscribed org IDs" in response.json()["detail"]
