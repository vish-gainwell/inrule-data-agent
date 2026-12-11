"""
SQL Executor Module - Pluggable database execution with easy switching.

Usage:
    from inrules_data_agent.sql_executor import get_sql_executor

    executor = get_sql_executor()
    result = executor.execute("SELECT 1")

Configuration (via environment variables):
    SQL_EXECUTOR_MODE=direct   # Use direct pyodbc connection (default)
    SQL_EXECUTOR_MODE=mcp      # Route through MCP server

Direct mode env vars (existing):
    DB_HOSTNAME, DB_PORT, DB_USERNAME, DB_PASSWORD, DB_TRUST_SERVER_CERTIFICATE

MCP mode env vars (new):
    MCP_SERVER_URL, MCP_TENANT_ID, MCP_TIMEOUT_SECONDS, MCP_DATABASE
"""
from __future__ import annotations

import os
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any


@dataclass
class SQLResult:
    """Normalized result from SQL execution."""

    columns: list[str]
    rows: list[list[Any]]
    row_count: int
    execution_ms: int | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


class SQLExecutor(ABC):
    """Abstract interface for SQL execution."""

    @abstractmethod
    def execute(self, sql: str, max_rows: int = 500) -> SQLResult:
        """Execute SQL and return normalized result."""
        pass

    @abstractmethod
    def health_check(self) -> dict[str, Any]:
        """Return health/status info for this executor."""
        pass


class DirectSQLExecutor(SQLExecutor):
    """Direct pyodbc connection to SQL Server (existing behavior)."""

    def __init__(self) -> None:
        self._connection_string: str | None = None

    def _get_connection_string(self) -> str:
        if self._connection_string is None:
            hostname = os.environ.get("DB_HOSTNAME") or os.environ.get("hostname")
            port = os.environ.get("DB_PORT") or os.environ.get("port") or "1433"
            username = os.environ.get("DB_USERNAME") or os.environ.get("db_username")
            password = os.environ.get("DB_PASSWORD") or os.environ.get("db_password")
            trust = os.environ.get("DB_TRUST_SERVER_CERTIFICATE", "yes")

            missing = [
                k
                for k, v in {
                    "hostname": hostname,
                    "username": username,
                    "password": password,
                }.items()
                if not v
            ]
            if missing:
                raise RuntimeError(
                    f"Missing database environment variables: {', '.join(missing)}"
                )

            self._connection_string = (
                "DRIVER={ODBC Driver 18 for SQL Server};"
                f"SERVER={hostname},{port};"
                "DATABASE=master;"
                f"UID={username};"
                f"PWD={password};"
                f"TrustServerCertificate={trust};"
            )
        return self._connection_string

    def execute(self, sql: str, max_rows: int = 500) -> SQLResult:
        import time
        from datetime import date, datetime
        from decimal import Decimal

        import pyodbc

        def _json_safe(value: Any) -> Any:
            if isinstance(value, (datetime, date)):
                return value.isoformat()
            if isinstance(value, Decimal):
                return float(value)
            return value

        start = time.perf_counter()
        with pyodbc.connect(self._get_connection_string(), timeout=30) as conn:
            cursor = conn.cursor()
            cursor.execute(sql)
            columns = [col[0] for col in cursor.description or []]
            rows = [
                [_json_safe(v) for v in row] for row in cursor.fetchmany(max_rows)
            ]

        execution_ms = int((time.perf_counter() - start) * 1000)
        return SQLResult(
            columns=columns,
            rows=rows,
            row_count=len(rows),
            execution_ms=execution_ms,
        )

    def health_check(self) -> dict[str, Any]:
        return {
            "executor": "direct",
            "hostname": os.environ.get("DB_HOSTNAME"),
            "port": os.environ.get("DB_PORT", "1433"),
        }


class MCPSQLExecutor(SQLExecutor):
    """Route SQL through MCP server for multi-tenant support."""

    def __init__(self) -> None:
        self.mcp_url = os.environ.get("MCP_SERVER_URL", "http://localhost:5001")
        self.tenant_id = os.environ.get("MCP_TENANT_ID", "")
        self.timeout = float(os.environ.get("MCP_TIMEOUT_SECONDS", "60"))
        self.database = os.environ.get("MCP_DATABASE", "")

        if not self.tenant_id:
            raise RuntimeError(
                "MCP_TENANT_ID required when SQL_EXECUTOR_MODE=mcp"
            )

    def execute(self, sql: str, max_rows: int = 500) -> SQLResult:
        import time

        import httpx

        start = time.perf_counter()
        payload: dict[str, Any] = {"sql": sql, "max_rows": max_rows}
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

        execution_ms = int((time.perf_counter() - start) * 1000)
        return SQLResult(
            columns=data.get("columns", []),
            rows=data.get("rows", []),
            row_count=data.get("row_count", len(data.get("rows", []))),
            execution_ms=execution_ms,
            metadata={
                "tenant": self.tenant_id,
                "mcp_execution_ms": data.get("execution_ms"),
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
            "mcp_url": self.mcp_url,
            "tenant_id": self.tenant_id,
            "mcp_health": mcp_health,
        }


# Singleton executor instance
_executor: SQLExecutor | None = None


def get_executor_mode() -> str:
    """Get configured executor mode: 'direct' or 'mcp'."""
    return os.environ.get("SQL_EXECUTOR_MODE", "direct").strip().lower()


def get_sql_executor() -> SQLExecutor:
    """Get the configured SQL executor (singleton)."""
    global _executor
    if _executor is None:
        mode = get_executor_mode()
        if mode == "mcp":
            _executor = MCPSQLExecutor()
        else:
            _executor = DirectSQLExecutor()
    return _executor


def reset_executor() -> None:
    """Reset executor singleton (for testing or config changes)."""
    global _executor
    _executor = None
