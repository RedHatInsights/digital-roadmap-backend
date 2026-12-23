import logging
import os

from functools import lru_cache
from pathlib import Path

from app_common_python import get_v2_dependency_endpoint
from app_common_python import isClowderEnabled
from app_common_python import LoadedConfig
from pydantic import FilePath
from pydantic import model_validator
from pydantic import PostgresDsn
from pydantic import SecretStr
from pydantic_settings import BaseSettings
from pydantic_settings import SettingsConfigDict


logger = logging.getLogger("uvicorn.error")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="ROADMAP_", env_ignore_empty=True, hide_input_in_errors=True)

    db_name: str = "digital_roadmap"
    db_user: str = "postgres"
    db_password: SecretStr = SecretStr("postgres")
    db_host: str = "localhost"
    db_port: int = 5432
    db_pool_size: int = 10
    db_max_overflow: int = 20
    db_pool_recycle: int = 3600  # Recycle connections after 1 hour (in seconds)
    debug: bool = False
    dev: bool = False
    host_inventory_url: str = "https://console.redhat.com"
    upcoming_json_path: FilePath = Path(__file__).parent.joinpath("data").joinpath("upcoming.json")
    test: bool = False
    rbac_hostname: str = ""
    rbac_port: int = 8000
    # Clowder v2 endpoint. When rbac_uri is set it takes precedence over hostname/port.
    rbac_uri: str = ""
    rbac_authenticated: bool = False
    rbac_ca_cert: str = ""

    env_name: str = "stage"
    log_level: str = "info"
    json_logging: bool = False

    # Egress allow list (SEC-NET-REQ-5). Outbound connections are always logged
    # and a destination outside the allow list is always recorded as a denial.
    # This setting only controls whether such a connection is also blocked, so
    # the list can be validated against real traffic in Splunk before enforcing.
    egress_enforce: bool = False

    # Whether /admin routes require an internal-user identity. This must stay
    # True by default. The guard previously keyed off env_name == "prod", and
    # app-interface passes ENV_NAME per target, so it ran in production but not
    # in stage, perf or ephemeral. Tying an authorization decision to an
    # environment's name leaves it one app-interface edit away from switching
    # off anywhere; disabling it is now an explicit, deliberate act.
    admin_auth_required: bool = True

    # Insights on Premises authorization. There is no RBAC service on-prem and
    # no Kessel, so neither of the two paths below can answer. When this is
    # True, authorization is the organization from the identity header, which
    # decode_header already requires, narrowed by the scope tags the Satellite
    # API forwarder appends. See get_allowed_host_groups and roadmap.tags.
    #
    # This is not a bypass. It selects a different authorization source, and
    # the org and tag filters still apply to every query. It does rely on a
    # deployment where the backend is reachable only through the IoP gateway,
    # because the gateway is what mints the identity header the backend then
    # trusts. In the shipped deployment the container is on an internal podman
    # network and publishes no port. Do not enable this anywhere the backend
    # can be reached directly.
    iop_enabled: bool = False

    # Kessel / RBAC v2 authorization. When kessel_enabled is False (the default),
    # host authorization uses the legacy RBAC v1 /access/ path. When True, host
    # groups are determined via the Kessel gRPC Inventory API instead.
    kessel_enabled: bool = False
    kessel_url: str = ""
    kessel_insecure: bool = False
    kessel_auth_enabled: bool = True
    kessel_auth_client_id: str = ""
    kessel_auth_client_secret: SecretStr = SecretStr("")
    kessel_auth_oidc_issuer: str = ""
    kessel_principal_domain: str = "redhat"

    @model_validator(mode="after")
    def _one_authorization_source(self) -> "Settings":
        """Reject a configuration that names two authorization sources.

        Picking one silently would mean the deployment believes it is enforcing
        something it is not.
        """
        if self.iop_enabled and self.kessel_enabled:
            raise ValueError("iop_enabled and kessel_enabled are mutually exclusive")

        return self

    @model_validator(mode="after")
    def _no_bearer_over_plaintext(self) -> "Settings":
        if self.rbac_authenticated and not self.rbac_url.startswith("https://"):
            raise ValueError("rbac_authenticated requires an https:// rbac_uri")
        return self

    @property
    def database_url(self) -> PostgresDsn:
        return PostgresDsn(
            url=f"postgresql+psycopg://{self.db_user}:{self.db_password.get_secret_value()}@{self.db_host}:{self.db_port}/{self.db_name}"
        )

    @property
    def rbac_url(self) -> str:
        if self.rbac_uri:
            return self.rbac_uri.rstrip("/")

        if not self.rbac_hostname:
            return ""

        return f"http://{self.rbac_hostname}:{self.rbac_port}"

    @classmethod
    @lru_cache
    def create(cls) -> "Settings":
        """
        Create a settings object populated from presets, env and Clowder.

        Settings precedence:
        * Environment variables with ROADMAP prefix. ex: ROADMAP_DB_NAME
        * Clowder's injected configuration json.
        * Default values defined in the class attributes.

        The resason environment variables are preferred over the Clowder config file
        is because we want to use the database setting for the Host Inventory
        read replica as defined in the environment variables. We do not want
        to use the settings for the Roadmap database, which are inthe Clowder
        generated config.

        """
        # True if env var ACG_CONFIG is set.
        if isClowderEnabled() and LoadedConfig:
            db = LoadedConfig.database
            endpoints = LoadedConfig.endpoints

            # FIXME: Make RBAC setting in the environment override the clowder
            #        config file for consistency
            rbac = [endpoint for endpoint in endpoints if endpoint.app == "rbac"]
            rbac_kwargs = {}
            if rbac:
                rbac = rbac.pop()
                rbac_kwargs = {
                    "rbac_hostname": rbac.hostname,
                    "rbac_port": rbac.port,
                }

            rbac_v2 = get_v2_dependency_endpoint("rbac", "service")
            if rbac_v2 and rbac_v2.uri:
                rbac_kwargs.update(
                    {
                        "rbac_uri": rbac_v2.uri,
                        "rbac_authenticated": bool(rbac_v2.authenticated),
                        "rbac_ca_cert": rbac_v2.ca_certificate or "",
                    }
                )

            db_kwargs = (
                {
                    "db_name": db.name,
                    "db_user": db.username,
                    "db_password": SecretStr(db.password),
                    "db_host": db.hostname,
                    "db_port": db.port,
                }
                if db
                else {}
            )

            env_check = {
                "db_name": "ROADMAP_DB_NAME",
                "db_user": "ROADMAP_DB_USER",
                "db_password": "ROADMAP_DB_PASSWORD",
                "db_host": "ROADMAP_DB_HOST",
                "db_port": "ROADMAP_DB_PORT",
            }
            # If the value is set as an env var, remove it from the kwargs so
            # that the default behavior of using the env var will take precedence.
            for k, v in env_check.items():
                if os.getenv(v) is not None and k in db_kwargs:
                    db_kwargs.pop(k)

            settings = cls(
                **db_kwargs,
                **rbac_kwargs,
            )
            logger.info("RBAC endpoint: %s (authenticated=%s)", settings.rbac_url, settings.rbac_authenticated)
            return settings

        return cls()
