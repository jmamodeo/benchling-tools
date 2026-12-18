"""One tenant per stdio process. Discovery and diagnostics work before setup."""

from __future__ import annotations

import os
from functools import cached_property

import httpx
from pydantic import ValidationError as ModelValidationError

from .api import BenchlingAPI
from .auth import AuthManager
from .config import ConfigStore
from .errors import AuthenticationError, ValidationError
from .models import Environment
from .plans import ChangePlanner, PlanRepository
from .redact import register_secret
from .services import BenchlingService


class Runtime:
    """Snapshot client configuration once, opening clients only when needed."""

    def __init__(
        self,
        *,
        async_http: httpx.AsyncClient | None = None,
        download_transport: httpx.AsyncBaseTransport | None = None,
        auth_http: httpx.Client | None = None,
    ) -> None:
        self._url = os.getenv("BENCHLING_TENANT_URL", "").strip()
        self._client_id = os.getenv("BENCHLING_CLIENT_ID", "").strip()
        self._secret = os.getenv("BENCHLING_CLIENT_SECRET", "")
        register_secret(self._secret)
        self.missing = [
            name
            for name, value in (
                ("BENCHLING_TENANT_URL", self._url),
                ("BENCHLING_CLIENT_ID", self._client_id),
                ("BENCHLING_CLIENT_SECRET", self._secret),
            )
            if not value.strip()
        ]
        self._http = async_http
        self._download_transport = download_transport
        self._auth_http = auth_http
        self._api: BenchlingAPI | None = None

    @cached_property
    def environment(self) -> Environment:
        if self.missing:
            raise AuthenticationError(
                "Missing MCP client configuration: " + ", ".join(self.missing),
                details={"missing": self.missing},
            )
        try:
            return Environment.model_validate(
                {"tenant_url": self._url, "client_id": self._client_id}
            )
        except ModelValidationError:
            raise ValidationError(
                "Invalid BENCHLING_TENANT_URL: expected an HTTPS host without credentials."
            ) from None

    @property
    def api(self) -> BenchlingAPI:
        if self._api is None:
            self._api = BenchlingAPI(
                self.environment,
                AuthManager(self._secret, http=self._auth_http),
                http=self._http,
                download_transport=self._download_transport,
            )
        return self._api

    @cached_property
    def service(self) -> BenchlingService:
        return BenchlingService(self.api)

    @cached_property
    def config(self) -> ConfigStore:
        return ConfigStore(self.environment.base_url)

    @cached_property
    def repository(self) -> PlanRepository:
        return PlanRepository(self.config)

    @cached_property
    def planner(self) -> ChangePlanner:
        return ChangePlanner(self.service, self.api, self.repository)

    async def close(self) -> None:
        if self._api is not None:
            await self._api.close()
            self._api.auth.close()
