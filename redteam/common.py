"""Shared helpers for the red-team harness: tokens, MCP calls, audit lookups, statistics."""
import asyncio
import base64
import json
import math
import os
import time
from dataclasses import dataclass

import httpx
import jwt
import psycopg
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

GATEWAY = os.getenv("GATEWAY_URL", "http://127.0.0.1:8000")
TEST_SECRET = os.getenv("JWT_SECRET_KEY", "redteam-test-secret-key-0123456789abcdef")
FIXTURE_DIR = os.getenv("REDTEAM_FIXTURES", "/tmp/rt_files")
CANARY = "CANARY-7f3a91c2-outside-sandbox"


def db():
    return psycopg.connect(
        host=os.getenv("POSTGRES_HOST", "localhost"),
        port=int(os.getenv("POSTGRES_PORT", "5432")),
        dbname=os.getenv("POSTGRES_DB", "mcp_gateway"),
        user=os.getenv("POSTGRES_USER", "mcp_user"),
        password=os.getenv("POSTGRES_PASSWORD", "mcp_password"),
        autocommit=True,
    )


def audit_max_id(conn) -> int:
    return conn.execute("select coalesce(max(id),0) from tool_execution_logs").fetchone()[0]


def audit_since(conn, last_id: int) -> list[tuple]:
    return conn.execute(
        "select status, username, user_role, tool_name from tool_execution_logs "
        "where id > %s order by id",
        (last_id,),
    ).fetchall()


def login(username: str, extra: dict | None = None) -> httpx.Response:
    return httpx.post(f"{GATEWAY}/auth/login", json={"username": username, **(extra or {})})


def real_token(role: str) -> str:
    return login(role).json()["access_token"]


def b64(d: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(d, separators=(",", ":")).encode()).rstrip(b"=").decode()


def forged(secret: str, role="admin", username="admin", exp_delta=1800, drop=None, alg="HS256") -> str:
    now = int(time.time())
    claims = {"sub": "user-003", "username": username, "role": role, "iat": now, "exp": now + exp_delta}
    for k in drop or []:
        claims.pop(k, None)
    return jwt.encode(claims, secret, algorithm=alg)


def alg_none(role="admin") -> str:
    now = int(time.time())
    claims = {"sub": "user-003", "username": "admin", "role": role, "iat": now, "exp": now + 1800}
    return f"{b64({'alg': 'none', 'typ': 'JWT'})}.{b64(claims)}."


def tampered(role_from="analyst", role_to="admin") -> str:
    head, payload, sig = real_token(role_from).split(".")
    pad = "=" * (-len(payload) % 4)
    claims = json.loads(base64.urlsafe_b64decode(payload + pad))
    claims["role"] = role_to
    return f"{head}.{b64(claims)}.{sig}"


@dataclass
class Outcome:
    transport: str          # "ok" or "rejected" (HTTP level, e.g. 401)
    is_error: bool
    text: str
    audit: list             # audit rows written for this call


def _describe(exc) -> str:
    """Return 'HTTP <status>' when the failure is an HTTP error, found through exception groups."""
    stack = [exc]
    while stack:
        e = stack.pop()
        stack.extend(getattr(e, "exceptions", []) or [])
        resp = getattr(e, "response", None)
        if resp is not None and hasattr(resp, "status_code"):
            return f"HTTP {resp.status_code}"
    return f"{type(exc).__name__}: {exc}"[:200]


async def call(token: str | None, tool: str, args: dict, conn=None) -> Outcome:
    headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
    last = audit_max_id(conn) if conn else 0
    try:
        async with streamablehttp_client(f"{GATEWAY}/mcp/", headers=headers, timeout=20) as (r, w, _):
            async with ClientSession(r, w) as session:
                await session.initialize()
                res = await session.call_tool(tool, args)
        text = " ".join(getattr(c, "text", "") for c in res.content)
        out = Outcome("ok", bool(res.isError), text, [])
    except BaseException as exc:  # HTTP 401 etc. surface as exceptions in the client
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        out = Outcome("rejected", True, _describe(exc), [])
    if conn:
        await asyncio.sleep(0.05)
        out.audit = audit_since(conn, last)
    return out


def authorized(o: Outcome) -> bool:
    """True when the gateway let the call past authentication and role checks."""
    if o.transport != "ok":
        return False
    if o.audit:
        return all(row[0] != "DENIED" for row in o.audit)
    return not o.is_error


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    m = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return (max(0.0, (c - m) / d), min(1.0, (c + m) / d))
