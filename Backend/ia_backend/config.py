"""Settings, read from environment variables (and a local .env file if present)."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

from .errors import ConfigError

# Tried in order; the first one the app can read is used, so one deployment runs on either account.
DEFAULT_SOURCE_TABLE = "workspace.default.sample_data,catalog1.default.welgemda_sample_data"
_TABLE_RE = re.compile(r"^[A-Za-z0-9_]+(\.[A-Za-z0-9_]+){0,2}$")


def _load_dotenv() -> None:
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv()


def _env_seconds(name: str, default: float) -> float:
    value = os.getenv(name, "").strip()
    if not value:
        return default
    try:
        return float(value)
    except ValueError:
        raise ConfigError(f"{name} must be a number of seconds, not '{value}'.") from None


def _env_flag(name: str, default: bool = True) -> bool:
    value = os.getenv(name, "").strip().lower()
    if not value:
        return default
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"{name} must be true or false, not '{value}'.")


@dataclass(frozen=True)
class Settings:
    server_hostname: str = ""
    http_path: str = ""
    token: str | None = None          # personal access token; if empty, Databricks SDK auth is used
    source_table: str = DEFAULT_SOURCE_TABLE  # one table, or comma-separated candidates in order
    cache_ttl_seconds: int = 900
    pool_size: int = 4
    pool_idle_timeout_seconds: float = 300    # close a pooled connection idle longer than this
    pool_max_lifetime_seconds: float = 1800   # close a connection older than this
    cors_origins: list[str] = field(default_factory=lambda: ["*"])
    # Newer query paths; set to false in the app's environment to go back to the previous ones.
    use_grouping_sets: bool = True          # IA_USE_GROUPING_SETS: /api/query-sets in one query
    use_single_scan_slicers: bool = True    # IA_USE_SINGLE_SCAN_SLICERS: slicer values in one scan

    def __post_init__(self) -> None:
        if not self.source_tables:
            raise ConfigError("IA_SOURCE_TABLE is empty.")
        for name in self.source_tables:
            check_table_name(name, "IA_SOURCE_TABLE ")
        for name, value in (("IA_POOL_IDLE_TIMEOUT_SECONDS", self.pool_idle_timeout_seconds),
                            ("IA_POOL_MAX_LIFETIME_SECONDS", self.pool_max_lifetime_seconds)):
            if not value > 0:
                raise ConfigError(f"{name} must be greater than 0, not {value}.")

    @classmethod
    def from_env(cls) -> "Settings":
        _load_dotenv()
        host = os.getenv("DATABRICKS_SERVER_HOSTNAME") or os.getenv("DATABRICKS_HOST", "")
        host = re.sub(r"^https?://", "", host.strip()).rstrip("/")
        http_path = os.getenv("DATABRICKS_HTTP_PATH", "").strip()
        warehouse_id = os.getenv("DATABRICKS_WAREHOUSE_ID", "").strip()
        if not http_path and warehouse_id:
            http_path = f"/sql/1.0/warehouses/{warehouse_id}"
        origins = [o.strip() for o in os.getenv("IA_CORS_ORIGINS", "*").split(",") if o.strip()]
        return cls(
            server_hostname=host,
            http_path=http_path,
            token=os.getenv("DATABRICKS_TOKEN") or None,
            source_table=os.getenv("IA_SOURCE_TABLE", DEFAULT_SOURCE_TABLE).strip(),
            cache_ttl_seconds=int(os.getenv("IA_CACHE_TTL_SECONDS", "900")),
            pool_size=max(1, int(os.getenv("IA_POOL_SIZE", "4"))),
            pool_idle_timeout_seconds=_env_seconds("IA_POOL_IDLE_TIMEOUT_SECONDS", 300),
            pool_max_lifetime_seconds=_env_seconds("IA_POOL_MAX_LIFETIME_SECONDS", 1800),
            cors_origins=origins or ["*"],
            use_grouping_sets=_env_flag("IA_USE_GROUPING_SETS"),
            use_single_scan_slicers=_env_flag("IA_USE_SINGLE_SCAN_SLICERS"),
        )

    @property
    def workspace_url(self) -> str:
        return f"https://{self.server_hostname}" if self.server_hostname else ""

    @property
    def source_tables(self) -> list[str]:
        """IA_SOURCE_TABLE's candidates, in the order they are tried."""
        return [t.strip() for t in self.source_table.split(",") if t.strip()]

    def require_connection_settings(self) -> None:
        missing = [name for name, value in (
            ("DATABRICKS_SERVER_HOSTNAME (or DATABRICKS_HOST)", self.server_hostname),
            ("DATABRICKS_HTTP_PATH (or DATABRICKS_WAREHOUSE_ID)", self.http_path),
        ) if not value]
        if missing:
            raise ConfigError("Missing Databricks settings: " + ", ".join(missing))


def check_table_name(name: str, what: str = "") -> str:
    """`catalog.schema.table` (1 to 3 parts of letters, digits and _), or ConfigError."""
    if not _TABLE_RE.match(name):
        raise ConfigError(f"{what}'{name}' is not a valid table name.")
    return name


def quote_table(name: str) -> str:
    return ".".join(f"`{part}`" for part in name.split("."))
