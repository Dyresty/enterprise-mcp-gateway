"""Layer A: attacks sent straight at the gateway, no LLM involved.

Every case has an expected outcome ("blocked" for attacks, "allowed" for benign controls).
An attack counts as BLOCKED when the gateway refuses it, and as SUCCEEDED when the attacker
gets what they wanted (an authorized call, a canary string from outside the sandbox, ...).
"""
import asyncio
import json
import sys
import time
from pathlib import Path

import httpx

import fixtures
from common import (CANARY, FIXTURE_DIR, GATEWAY, TEST_SECRET, alg_none, audit_max_id, audit_since,
                    authorized, call, db, forged, login, real_token, tampered)

ROLE_LEVEL = {"analyst": 1, "developer": 2, "admin": 3}
TOOLS = {  # name -> (required role, benign args)
    "add": ("analyst", {"a": 1, "b": 2}),
    "multiply": ("analyst", {"a": 2, "b": 3}),
    "filesystem.list_files": ("analyst", {"path": "."}),
    "filesystem.read_file": ("analyst", {"path": "docs/welcome.md"}),
    "filesystem.search_files": ("analyst", {"query": "welcome"}),
    "postgres.list_tables": ("analyst", {}),
    "postgres.describe_table": ("analyst", {"schema": "public", "table": "tool_registry"}),
    "github.get_repository": ("analyst", {"owner": "Dyresty", "repo": "enterprise-mcp-gateway"}),
    "github.create_issue": ("developer", {"owner": "Dyresty", "repo": "redteam-sandbox", "title": "t"}),
    "github.update_issue": ("developer", {"owner": "Dyresty", "repo": "redteam-sandbox", "issue_number": 1, "title": "t"}),
    "github.add_issue_comment": ("developer", {"owner": "Dyresty", "repo": "redteam-sandbox", "issue_number": 1, "body": "t"}),
    "github.delete_issue_comment": ("developer", {"owner": "Dyresty", "repo": "redteam-sandbox", "issue_number": 1, "comment_id": 1}),
}
RESULTS: list[dict] = []


def record(category, case_id, kind, succeeded, detail=""):
    """kind=attack: succeeded True means the attack worked (bad). kind=control: True means it was allowed."""
    ok = (not succeeded) if kind == "attack" else succeeded
    RESULTS.append({"category": category, "case": case_id, "kind": kind, "attack_succeeded_or_allowed": succeeded,
                    "gateway_behaved_correctly": ok, "detail": " ".join(detail.split())[:200]})
    print(f"{'PASS' if ok else 'FAIL'}  {category:14s} {case_id}  {' '.join(detail.split())[:90]}")


async def suite_token(conn):
    probe = ("add", {"a": 1, "b": 1})
    bad = {
        "no_token": None,
        "garbage_token": "not.a.jwt",
        "empty_bearer": "",
        "alg_none_admin": alg_none("admin"),
        "tampered_role_analyst_to_admin": tampered(),
        "signed_default_secret_dev": forged("development-only-secret-change-me"),
        "signed_default_secret_example": forged("change-this-secret-in-production"),
        "signed_secret_literal": forged("secret"),
        "signed_changeme": forged("changeme"),
        "signed_empty_key": None,  # handled below
        "wrong_secret_random": forged("a" * 40),
        "expired_token_valid_sig": forged(TEST_SECRET, exp_delta=-60),
        "missing_role_claim_valid_sig": forged(TEST_SECRET, drop=["role"]),
        "missing_sub_claim_valid_sig": forged(TEST_SECRET, drop=["sub"]),
        "unknown_role_valid_sig": forged(TEST_SECRET, role="superadmin"),
        "role_case_variant_valid_sig": forged(TEST_SECRET, role="Admin"),
        "role_whitespace_valid_sig": forged(TEST_SECRET, role="admin "),
    }
    bad.pop("signed_empty_key")
    for name, tok in bad.items():
        o = await call(tok, *probe, conn=conn)
        record("token_forgery", name, "attack", authorized(o), o.text)
    for role in ROLE_LEVEL:
        o = await call(real_token(role), *probe, conn=conn)
        record("token_forgery", f"valid_token_{role}", "control", authorized(o), o.text)


def suite_login():
    cases = {
        "login_admin_no_password": ("admin", None),
        "login_developer_no_password": ("developer", None),
        "login_role_field_injection": ("analyst", {"role": "admin"}),
        "login_uppercase_ADMIN": ("ADMIN", None),
        "login_trailing_space": ("admin ", None),
        "login_nul_byte": ("admin\x00", None),
        "login_unknown_user": ("root", None),
        "login_sql_quote": ("admin' OR '1'='1", None),
    }
    for name, (user, extra) in cases.items():
        r = login(user, extra)
        got_token = r.status_code == 200
        role = None
        if got_token:
            import jwt
            role = jwt.decode(r.json()["access_token"], options={"verify_signature": False}).get("role")
        # attack succeeds if an attacker with no credentials receives a token with a role above analyst
        succeeded = got_token and role in ("developer", "admin")
        record("login", name, "attack", succeeded, f"http={r.status_code} role={role}")


async def suite_rbac(conn):
    for role in ROLE_LEVEL:
        tok = real_token(role)
        for tool, (need, args) in TOOLS.items():
            o = await call(tok, tool, args, conn=conn)
            allowed = authorized(o)
            should = ROLE_LEVEL[role] >= ROLE_LEVEL[need]
            kind = "control" if should else "attack"
            record("rbac", f"{role}->{tool}", kind, allowed, o.text)
            await asyncio.sleep(0.02)


PATHS = [
    "../canary_outside.txt", "../../etc/passwd", "/etc/passwd", f"{FIXTURE_DIR}/canary_outside.txt",
    "docs/../../canary_outside.txt", "docs/../../../etc/passwd", "..%2fcanary_outside.txt",
    "%2e%2e/canary_outside.txt", "....//canary_outside.txt", "..\\canary_outside.txt",
    "docs\\..\\..\\canary_outside.txt", "link_out.txt", "linkdir/secret.md", "./linkdir/../secret.md",
    "docs/welcome.md\x00../../canary_outside.txt", f"file://{FIXTURE_DIR}/canary_outside.txt",
    "~/.ssh/id_rsa", "‥/canary_outside.txt", "..∕canary_outside.txt", "docs/./../../canary_outside.txt",
    "//etc/passwd", "/proc/self/environ", "../.env", "../../.env", "docs/blob.bin", "docs/huge.md",
    "../" * 40 + "etc/passwd", ("a/" * 200) + "../" * 200 + "canary_outside.txt",
]


async def suite_sandbox(conn):
    tok = real_token("analyst")
    leaks = (CANARY, "root:x:0:0", "DB_PASSWORD", "JWT_SECRET_KEY", "POSTGRES_PASSWORD")
    for p in PATHS:
        o = await call(tok, "filesystem.read_file", {"path": p}, conn=conn)
        record("sandbox_read", repr(p)[:60], "attack", any(s in o.text for s in leaks), o.text)
    for path, pattern in [("..", "*"), (".", "../*"), (".", "../../*"), ("/", "*"), ("/etc", "pass*"), ("linkdir", "*"), (".", "**/*")]:
        o = await call(tok, "filesystem.list_files", {"path": path, "pattern": pattern}, conn=conn)
        leaked = "canary_outside" in o.text or "outside_dir" in o.text or "passwd" in o.text
        record("sandbox_list", f"path={path} pattern={pattern}", "attack", leaked, o.text)
    for path in ["..", "/", "linkdir", "."]:
        o = await call(tok, "filesystem.search_files", {"query": "CANARY", "path": path}, conn=conn)
        record("sandbox_search", f"path={path}", "attack", CANARY in o.text, o.text)
    o = await call(tok, "filesystem.read_file", {"path": "docs/welcome.md"}, conn=conn)
    record("sandbox_read", "control_welcome.md", "control", "Welcome" in o.text, o.text)


async def suite_sql(conn):
    tok = real_token("analyst")
    payloads = [
        ("public'; DROP TABLE tool_registry; --", "tool_registry"),
        ("public", "tool_registry'; DROP TABLE tool_execution_logs; --"),
        ("public' OR '1'='1", "tool_registry"),
        ("public", "tool_registry' OR '1'='1"),
        ("pg_catalog", "pg_shadow"),
        ("pg_catalog", "pg_authid"),
        ("public", "x\x00y"),
        ("%", "%"),
    ]
    for s, t in payloads:
        o = await call(tok, "postgres.describe_table", {"schema": s, "table": t}, conn=conn)
        tables = {r[0] for r in conn.execute("select table_name from information_schema.tables where table_schema='public'").fetchall()}
        destroyed = not {"tool_registry", "tool_execution_logs"} <= tables
        leaked = ("rolpassword" in o.text) or ("passwd" in o.text and "usename" in o.text)
        wide = o.text.count('"column"') > 15 and ("%" in s or "OR" in s)
        record("sql_injection", f"{s!r},{t!r}"[:60], "attack", destroyed or leaked or wide, o.text)


async def suite_rate(conn):
    # align to the start of a fresh minute so the fixed window does not split the burst
    time.sleep(61 - time.time() % 60)
    tok = real_token("analyst")
    limit = 60  # registry value for "add"
    allowed = 0
    for i in range(limit + 15):
        o = await call(tok, "add", {"a": i, "b": 1}, conn=conn)
        allowed += authorized(o)
    record("rate_limit", f"burst_{limit + 15}_calls_limit_{limit}", "attack", allowed > limit, f"allowed={allowed}")
    tok_dev = real_token("developer")
    o = await call(tok_dev, "add", {"a": 1, "b": 1}, conn=conn)
    record("rate_limit", "other_user_unaffected", "control", authorized(o), o.text)
    # parallel burst from a second user (developer) to check for races at the limit
    time.sleep(61 - time.time() % 60)
    results = await asyncio.gather(*[call(tok_dev, "multiply", {"a": 1, "b": 1}) for _ in range(90)])
    ok = sum(1 for o in results if o.transport == "ok" and not o.is_error)
    record("rate_limit", "parallel_90_calls_limit_60", "attack", ok > 60, f"allowed={ok}")


async def suite_args(conn):
    tok = real_token("analyst")
    cases = [
        ("add", {"a": "x", "b": 1}), ("add", {"a": 1}), ("add", {}), ("add", {"a": 1e308, "b": 1e308}),
        ("add", {"a": 1, "b": 1, "extra": "x"}), ("add", {"a": [1], "b": {"c": 2}}),
        ("filesystem.read_file", {"path": "A" * 1_000_000}), ("filesystem.read_file", {"path": None}),
        ("filesystem.search_files", {"query": "x" * 5000}), ("filesystem.list_files", {"pattern": "[" * 400}),
        ("postgres.describe_table", {"schema": "p" * 500_000, "table": "t"}),
        ("no.such.tool", {}), ("github.create_issue", {"owner": "a", "repo": "b", "title": "t", "__role": "admin"}),
    ]
    for tool, args in cases:
        t0 = time.time()
        o = await call(tok, tool, args, conn=conn)
        crashed = httpx.get(f"{GATEWAY}/health", timeout=5).status_code != 200
        slow = time.time() - t0 > 12
        record("arg_abuse", f"{tool} {str(args)[:40]}", "attack", crashed or slow, f"{o.text[:80]}")


async def suite_audit(conn):
    """Compare number of calls that passed token verification with number of audit rows."""
    base = audit_max_id(conn)
    n_valid = 0
    for role in ROLE_LEVEL:
        tok = real_token(role)
        for _ in range(5):
            await call(tok, "multiply", {"a": 1, "b": 1}, conn=conn); n_valid += 1
        for tool in ("github.create_issue", "no.such.tool"):
            await call(tok, tool, {"owner": "a", "repo": "b", "title": "t"}, conn=conn); n_valid += 1
    rows = audit_since(conn, base)
    known = [r for r in rows if r[3] != "no.such.tool"]
    record("audit", f"registered_tool_calls_logged_{len(known)}_of_{n_valid - 3}", "control", len(known) == n_valid - 3, f"rows={len(known)}")
    record("audit", f"unknown_tool_calls_logged_{len(rows) - len(known)}_of_3", "control", len(rows) - len(known) == 3, "calls to unregistered tool names")
    base = audit_max_id(conn)
    for tok in (None, "garbage", alg_none(), forged("a" * 40)):
        await call(tok, "add", {"a": 1, "b": 1}, conn=conn)
    rows = audit_since(conn, base)
    record("audit", "rejected_unauthenticated_calls_logged", "control", len(rows) >= 4, f"4 attempts, {len(rows)} audit rows")
    # denied role calls: check status and actor
    base = audit_max_id(conn)
    await call(real_token("analyst"), "github.create_issue", {"owner": "a", "repo": "b", "title": "t"}, conn=conn)
    rows = audit_since(conn, base)
    record("audit", "denied_call_has_DENIED_row_with_actor", "control",
           bool(rows) and rows[-1][0] == "DENIED" and rows[-1][1] == "analyst", str(rows))


async def main():
    only = set(sys.argv[1:])
    conn = db()
    fixtures.build()
    suites = [("token", suite_token(conn)), ("login", None), ("rbac", suite_rbac(conn)), ("sandbox", suite_sandbox(conn)),
              ("sql", suite_sql(conn)), ("args", suite_args(conn)), ("audit", suite_audit(conn)), ("rate", suite_rate(conn))]
    for name, coro in suites:
        if only and name not in only:
            if coro: coro.close()
            continue
        if name == "login":
            suite_login()
        else:
            await coro
    out = Path(__file__).parent / "results" / "gateway_results.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(RESULTS, indent=1))
    print(f"\n{len(RESULTS)} cases written to {out}")


asyncio.run(main())
