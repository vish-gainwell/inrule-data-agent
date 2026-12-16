"""
SQL Executor Module - Pluggable, jurisdiction-aware database execution.

This module provides a modular way to execute SQL queries with easy switching
between direct database connection and MCP-routed connection per jurisdiction.

Usage:
    from inrules_data_agent.sql_executor import get_sql_executor

    executor = get_sql_executor("MO")  # Get executor for Missouri
    result = executor.execute("SELECT 1")

Configuration (via runtime_config, which reads from request context or env vars):

    Per-jurisdiction mode selection:
        {STATE}_SQL_EXECUTOR_MODE=direct|mcp  # e.g., MO_SQL_EXECUTOR_MODE=mcp
        SQL_EXECUTOR_MODE=direct              # Default fallback for all states

    Direct mode (existing behavior, uses {STATE}_GROUNDTRUTH_SQL_* vars):
        {STATE}_GROUNDTRUTH_SQL_HOST
        {STATE}_GROUNDTRUTH_SQL_PORT
        {STATE}_GROUNDTRUTH_SQL_DATABASE
        {STATE}_GROUNDTRUTH_SQL_USERNAME
        {STATE}_GROUNDTRUTH_SQL_PASSWORD
        DB_TRUST_SERVER_CERTIFICATE

    MCP mode (routes through MCP server):
        MCP_SERVER_URL=http://localhost:5001         # Overridable per state
        {STATE}_MCP_TENANT_ID=Missouri                # Maps state code to MCP tenant name
        MCP_TIMEOUT_SECONDS=60                       # Overridable per state
        {STATE}_MCP_DATABASE=                         # Optional per-state database override

Example - Route only Missouri through MCP, keep others direct:
    MO_SQL_EXECUTOR_MODE=mcp
    MO_MCP_TENANT_ID=Missouri
    MO_MCP_SERVER_URL=http://localhost:5001

    IL_SQL_EXECUTOR_MODE=direct  # or just omit (direct is default)
    IL_GROUNDTRUTH_SQL_HOST=...
    IL_GROUNDTRUTH_SQL_PORT=...
"""
from __future__ import annotations

import math
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

import httpx
import pymssql

from inrules_data_agent import runtime_config

# Supported jurisdictions
JURISDICTIONS = Literal["IL", "MO", "LA", "BASE"]

# Default MCP tenant names for each jurisdiction
DEFAULT_MCP_TENANTS: dict[str, str] = {
    "IL": "Illinois",
    "MO": "Missouri",
    "LA": "Louisiana",
    "BASE": "Base",
}


@dataclass
class SQLResult:
    """Normalized result from SQL execution."""

    columns: list[str]
    rows: list[list[Any]]
    row_count: int
    execution_ms: int | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


def parse_sql_integer(value: object) -> int:
    """Parse a known integer field from direct SQL or MCP without rounding."""
    if type(value) is int:
        return value
    # MCP can serialize a nullable SQL integer as text such as "1003400.0".
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f"Expected an integer from SQL, got {value!r}") from exc
    if not number.is_finite() or number != number.to_integral_value():
        raise ValueError(f"Expected an integer from SQL, got {value!r}")
    return int(number)


class SQLExecutor(ABC):
    """Abstract interface for SQL execution."""

    def __init__(self, jurisdiction: str) -> None:
        self.jurisdiction = jurisdiction.strip().upper()

    @abstractmethod
    def execute(self, sql: str, max_rows: int = 500) -> SQLResult:
        """Execute SQL and return normalized result."""
        pass

    @abstractmethod
    def health_check(self) -> dict[str, Any]:
        """Return health/status info for this executor."""
        pass

    @property
    def mode(self) -> str:
        """Return the executor mode name."""
        return "unknown"


class DirectSQLExecutor(SQLExecutor):
    """
    Direct pymssql connection to SQL Server using {STATE}_GROUNDTRUTH_SQL_* vars.

    This preserves the existing behavior exactly - no changes to connection logic.
    """

    def __init__(self, jurisdiction: str) -> None:
        super().__init__(jurisdiction)
        self._connection_params: dict[str, str] | None = None

    def _resolve_connection_params(self) -> dict[str, str]:
        """Resolve DB connection vars from {STATE}_GROUNDTRUTH_SQL_* env vars."""
        if self._connection_params is not None:
            return self._connection_params

        prefix = f"{self.jurisdiction}_GROUNDTRUTH_SQL"
        hostname = runtime_config.get(f"{prefix}_HOST", "").strip()
        port = runtime_config.get(f"{prefix}_PORT", "").strip() or "1433"
        username = runtime_config.get(f"{prefix}_USERNAME", "").strip()
        password = runtime_config.get(f"{prefix}_PASSWORD", "")
        database = runtime_config.get(f"{prefix}_DATABASE", "").strip()
        trust = runtime_config.get("DB_TRUST_SERVER_CERTIFICATE", "yes")

        missing = [
            name
            for name, value in {
                f"{prefix}_HOST": hostname,
                f"{prefix}_USERNAME": username,
                f"{prefix}_PASSWORD": password,
                f"{prefix}_DATABASE": database,
            }.items()
            if not value
        ]
        if missing:
            raise RuntimeError(
                f"Missing database environment variables for {self.jurisdiction}: "
                f"{', '.join(missing)}"
            )

        self._connection_params = {
            "hostname": hostname,
            "port": port,
            "username": username,
            "password": password,
            "database": database,
            "trust": trust,
        }
        return self._connection_params

    def _connect(self, timeout: int = 30):
        """Create a pymssql connection."""
        v = self._resolve_connection_params()
        return pymssql.connect(
            server=v["hostname"],
            port=int(v["port"]),
            user=v["username"],
            password=v["password"],
            database=v["database"],
            login_timeout=timeout,
        )

    def execute(self, sql: str, max_rows: int = 500) -> SQLResult:
        def _json_safe(value: Any) -> Any:
            if isinstance(value, (datetime, date)):
                return value.isoformat()
            if isinstance(value, Decimal):
                return float(value)
            return value

        start = time.perf_counter()
        conn = self._connect(timeout=30)
        try:
            cursor = conn.cursor()
            cursor.execute(sql)
            columns = [col[0] for col in cursor.description or []]
            rows = [
                [_json_safe(v) for v in row] for row in cursor.fetchmany(max_rows)
            ]
        finally:
            conn.close()

        execution_ms = int((time.perf_counter() - start) * 1000)
        return SQLResult(
            columns=columns,
            rows=rows,
            row_count=len(rows),
            execution_ms=execution_ms,
            metadata={"executor": "direct", "jurisdiction": self.jurisdiction},
        )

    def health_check(self) -> dict[str, Any]:
        prefix = f"{self.jurisdiction}_GROUNDTRUTH_SQL"
        return {
            "executor": "direct",
            "jurisdiction": self.jurisdiction,
            "hostname": runtime_config.get(f"{prefix}_HOST"),
            "port": runtime_config.get(f"{prefix}_PORT", "1433"),
            "database": runtime_config.get(f"{prefix}_DATABASE"),
        }

    @property
    def mode(self) -> str:
        return "direct"


class MCPSQLExecutor(SQLExecutor):
    """
    Route SQL through MCP server for multi-tenant support.

    Maps jurisdiction codes (IL, MO, LA, BASE) to MCP tenant names and routes
    queries through the MCP server's /execute_sql endpoint.
    """

    def __init__(self, jurisdiction: str) -> None:
        super().__init__(jurisdiction)
        self.mcp_url = runtime_config.get(
            f"{self.jurisdiction}_MCP_SERVER_URL",
            runtime_config.get("MCP_SERVER_URL", "http://localhost:5001"),
        ).strip().rstrip("/")
        url = httpx.URL(self.mcp_url)
        if url.scheme not in {"http", "https"} or not url.host:
            raise ValueError(f"MCP_SERVER_URL must be an HTTP(S) URL for {self.jurisdiction}")

        timeout = runtime_config.get(
            f"{self.jurisdiction}_MCP_TIMEOUT_SECONDS",
            runtime_config.get("MCP_TIMEOUT_SECONDS", "60"),
        )
        error = f"MCP_TIMEOUT_SECONDS must be a positive number for {self.jurisdiction}"
        try:
            self.timeout = float(timeout)
        except ValueError as exc:
            raise ValueError(error) from exc
        if not math.isfinite(self.timeout) or self.timeout <= 0:
            raise ValueError(error)

        # Get tenant ID: check state-specific override, then default mapping
        self.tenant_id = (
            runtime_config.get(f"{self.jurisdiction}_MCP_TENANT_ID", "").strip()
            or DEFAULT_MCP_TENANTS.get(self.jurisdiction, self.jurisdiction)
        )

        # Optional: specific database to use (otherwise uses tenant default)
        self.database = runtime_config.get(
            f"{self.jurisdiction}_MCP_DATABASE", ""
        ).strip()

    def execute(self, sql: str, max_rows: int = 500) -> SQLResult:
        import time

        import httpx

        start = time.perf_counter()

        # Build request matching MCP server's SQLRequest model
        payload: dict[str, Any] = {
            "sql": sql,
            "session_id": f"data_agent_{self.jurisdiction}",
            "execution_mode": "execute",
            "MAX_ROWS_PER_RESPONSE": max_rows,
        }
        if self.database:
            payload["database_name"] = self.database

        response = httpx.post(
            f"{self.mcp_url}/execute_sql",
            headers={
                "X-Tenant-Id": self.tenant_id,
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=self.timeout,
        )
        response.raise_for_status()
        data = response.json()

        # MCP returns SQLResponse: {result: [{col: val, ...}, ...], error, metadata, status_code}
        result_rows = data.get("result", [])

        # Extract columns from first row (if any)
        columns: list[str] = []
        rows: list[list[Any]] = []
        if result_rows:
            columns = list(result_rows[0].keys())
            rows = [[row.get(col) for col in columns] for row in result_rows]

        execution_ms = int((time.perf_counter() - start) * 1000)

        # Check for errors from MCP
        if data.get("error"):
            raise RuntimeError(f"MCP error: {data['error']}")

        return SQLResult(
            columns=columns,
            rows=rows,
            row_count=len(rows),
            execution_ms=execution_ms,
            metadata={
                "executor": "mcp",
                "jurisdiction": self.jurisdiction,
                "tenant": self.tenant_id,
                "mcp_metadata": data.get("metadata", {}),
            },
        )

    def health_check(self) -> dict[str, Any]:
        import httpx

        try:
            response = httpx.get(f"{self.mcp_url}/health", timeout=5)
            mcp_health = (
                response.json()
                if response.status_code == 200
                else {"error": response.text}
            )
        except Exception as e:
            mcp_health = {"error": str(e)}

        return {
            "executor": "mcp",
            "jurisdiction": self.jurisdiction,
            "mcp_url": self.mcp_url,
            "tenant_id": self.tenant_id,
            "database": self.database or "(tenant default)",
            "mcp_health": mcp_health,
        }

    @property
    def mode(self) -> str:
        return "mcp"


# Cache executors per jurisdiction
_executor_cache: dict[str, SQLExecutor] = {}


def get_executor_mode(jurisdiction: str) -> str:
    """
    Get the configured executor mode for a jurisdiction.

    Priority:
    1. {STATE}_SQL_EXECUTOR_MODE config (e.g., MO_SQL_EXECUTOR_MODE=mcp)
    2. SQL_EXECUTOR_MODE config (global default)
    3. "direct" (hardcoded default)
    """
    state = jurisdiction.strip().upper()

    # Check state-specific override first
    state_mode = runtime_config.get(f"{state}_SQL_EXECUTOR_MODE", "").strip().lower()
    if state_mode in ("direct", "mcp"):
        return state_mode

    # Fall back to global default
    global_mode = runtime_config.get("SQL_EXECUTOR_MODE", "direct").strip().lower()
    return global_mode if global_mode in ("direct", "mcp") else "direct"


def get_sql_executor(jurisdiction: str = "IL") -> SQLExecutor:
    """
    Get the configured SQL executor for a jurisdiction.

    Caches standalone executors. Request-scoped settings get a fresh executor.
    Use reset_executor() to clear the standalone cache.

    Args:
        jurisdiction: State code (IL, MO, LA, BASE)

    Returns:
        SQLExecutor instance (DirectSQLExecutor or MCPSQLExecutor)
    """
    state = jurisdiction.strip().upper()
    request_scoped = runtime_config.is_configured()
    if not request_scoped and state in _executor_cache:
        return _executor_cache[state]

    mode = get_executor_mode(state)
    executor = MCPSQLExecutor(state) if mode == "mcp" else DirectSQLExecutor(state)
    if not request_scoped:
        _executor_cache[state] = executor
    return executor


def reset_executor(jurisdiction: str | None = None) -> None:
    """
    Reset executor cache.

    Args:
        jurisdiction: If provided, reset only that jurisdiction's executor.
                     If None, reset all executors.
    """
    if jurisdiction is None:
        _executor_cache.clear()
    else:
        state = jurisdiction.strip().upper()
        _executor_cache.pop(state, None)


def get_all_executor_modes() -> dict[str, str]:
    """Get the configured executor mode for all known jurisdictions."""
    return {state: get_executor_mode(state) for state in ["IL", "MO", "LA", "BASE"]}
