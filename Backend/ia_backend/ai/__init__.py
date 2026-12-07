"""Ask Genie / Ask Claude: AI assistants that stay inside the Databricks workspace.

Both use the app's existing Databricks credentials (DATABRICKS_TOKEN locally, the Databricks App's
service principal when deployed): Genie through the Genie Conversation API, Claude through a
Databricks Model Serving endpoint hosting Claude. No data or credential goes to any other service.
"""
from __future__ import annotations

import threading

from ..config import Settings
from ..errors import AIError, ConfigError

__all__ = ["AIError", "WorkspaceClients"]

_HTTP_TIMEOUT_SECONDS = 300  # one model or Genie call; the browser polls, so this is not a page wait


class WorkspaceClients:
    """One Databricks SDK WorkspaceClient, created on first use with the same credentials as the
    SQL connection: the host and token from settings when set, otherwise the SDK's default chain
    (a Databricks App's service principal)."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self._client = None
        self._lock = threading.Lock()

    def get(self):
        if self._client is None:
            with self._lock:
                if self._client is None:
                    from databricks.sdk import WorkspaceClient
                    from databricks.sdk.core import Config

                    kwargs: dict = {"http_timeout_seconds": _HTTP_TIMEOUT_SECONDS}
                    if self.settings.workspace_url:
                        kwargs["host"] = self.settings.workspace_url
                    if self.settings.token:
                        kwargs["token"] = self.settings.token
                    try:
                        self._client = WorkspaceClient(config=Config(**kwargs))
                    except Exception as exc:  # noqa: BLE001 - e.g. no credentials found
                        raise ConfigError(f"Databricks credentials are not available: {exc}") from exc
        return self._client
