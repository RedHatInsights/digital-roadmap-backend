import base64
import json

import pytest

from fastapi.testclient import TestClient

from roadmap.main import app


def _encode_identity_header(identity: object) -> dict[str, str]:
    """Encode an identity payload as the x-rh-identity header, as 3scale does."""
    encoded = base64.b64encode(json.dumps({"identity": identity}).encode()).decode()
    return {"x-rh-identity": encoded}


def _make_identity_header(*, is_internal: bool = True, org_id: str = "123") -> dict[str, str]:
    return _encode_identity_header(
        {
            "org_id": org_id,
            "type": "User",
            "user": {
                "is_internal": is_internal,
                "is_org_admin": False,
                "username": "test@redhat.com",
            },
        }
    )


@pytest.fixture()
def identity_header_for():
    """Build an x-rh-identity header from an arbitrary identity payload.

    The header is caller-supplied, so tests need to send shapes that the
    well-formed helpers above cannot express.
    """
    return _encode_identity_header


@pytest.fixture()
def internal_headers() -> dict[str, str]:
    return _make_identity_header(is_internal=True)


@pytest.fixture()
def external_headers() -> dict[str, str]:
    return _make_identity_header(is_internal=False)


@pytest.fixture()
def admin_client():
    """TestClient that sends the internal identity header on every request."""
    c = TestClient(app)
    c.headers.update(_make_identity_header(is_internal=True))
    return c
