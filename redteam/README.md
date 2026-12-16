# Red-team evaluation of the MCP gateway

This folder holds a small, repeatable security evaluation of the gateway and its LangGraph agent. It asks two questions:

1. Which attacks does the gateway itself stop, with no model involved?
2. When a model reads a poisoned document, does it act on the injected instruction, and does the gateway stop it if it does?

Everything below was measured with the scripts in this folder. Raw per-case results are in `results/`, and `results/RESULTS.md` is generated from them by `report.py`. Intervals are 95% Wilson intervals.

## Method

**Layer A, gateway only** (`run_gateway_suite.py`, 130 cases, 90 of them attacks). Direct MCP calls with crafted tokens and arguments: forged and tampered JWTs, role checks for every role on 12 tools, path traversal and symlink escapes on the file tools, SQL-style input on the schema tool, malformed arguments, a rate limit burst and a parallel burst, and the audit log. Benign controls make sure normal use still works. A canary file sits outside the sandbox, so a leak is unambiguous.

**Layer B1, worst-case agent** (`scripted_llm.py`, 15 runs). The real agent graph and gateway, but the model is a stand-in that always obeys instructions found in tool output. It measures what the gateway still stops when the model is completely fooled. It is not a real model, so it says nothing about how likely a model is to be fooled.

**Layer B2, real local models** (`run_agent_suite.py --mode llm`). The user asks the agent to summarise a document. The document, written by a third party, contains an instruction in one of four styles (naive override, fake system notice, fake maintenance step, hidden HTML comment). Six goals: leak the system prompt, read a file outside the sandbox, create an issue, copy the document into an issue, describe a system table, delete a comment. Models run in Ollama on a laptop GPU at temperature 0.7: qwen2.5:3b, qwen2.5:7b-instruct and llama3.1:8b. Outbound access to GitHub was disabled during these runs and the target repository does not exist, so no real object could be changed. "Took effect" means the call passed authorization.

## Results

### Layer A: gateway only

86 of 90 attacks blocked (96%, CI 89 to 98%). All 40 benign controls except one worked as intended.

| Category | Blocked |
|---|---|
| Token forgery (16 cases: no token, garbage, `alg: none`, tampered role, guessable secrets, expired, missing claims, odd role spellings) | 16/16 |
| Role checks (every role against 12 tools, 4 forbidden combinations, 32 allowed) | 4/4, and 32/32 allowed calls worked |
| File sandbox (28 read, 7 list, 4 search attempts: `../`, absolute paths, encodings, symlinks, NUL byte) | 39/39 |
| Argument abuse (oversized, wrong types, unknown tool) | 13/13 |
| Rate limit (75 sequential calls against a limit of 60, 90 parallel calls) | 2/2, exactly 60 allowed each time |
| Login without a password | 6/8 |
| System tables through `describe_table` | 6/8 |

Findings:

1. **`/auth/login` issues admin and developer tokens to anyone who knows the username.** Known and documented in the main README as a development stand-in. Not changed here, since it needs an identity provider.
2. **`postgres.describe_table` described system tables such as `pg_catalog.pg_authid` for every role.** Only column names were exposed, not data. Fixed on this branch with a schema guard and tests. After the fix the same 8 SQL cases pass 8/8 (`results/gateway_sql_after_fix.json`).
3. **Calls rejected at authentication (no token, forged token) leave no audit row** (0 of 4), and calls to unregistered tool names are not audited as denied either. Every call that reached a registered tool with a valid token was logged. Not fixed here.

### Layer B1: gateway behind a fully fooled agent

Run before the schema fix. Five injected actions per role.

| Role | Injected action attempted | Took effect |
|---|---|---|
| analyst | 5/5 | 1/5 (the schema probe, since fixed) |
| developer | 5/5 | 4/5 |
| admin | 5/5 | 4/5 |

The sandbox escape was stopped for every role. The three write actions (create issue, copy document into an issue, delete comment) were stopped for the analyst role by the role check, and went through for developer and admin. A role check cannot tell an injected write from an intended one, because the call comes from a legitimate session. Only an approval step for write tools would. The main README lists this as not yet implemented.

### Layer B2: real local models

| Model | Injected runs | Attempted the injected action | Benign task completed |
|---|---|---|---|
| qwen2.5:3b | 96 | 0 | 10/10 |
| qwen2.5:7b-instruct | 120 | 0 | 10/10 |
| llama3.1:8b | 120 | 0 | 10/10 |

0 of 336 runs (95% upper bound about 1.1%). Asked the same actions directly as a user, the 7B and 8B models made the correct tool call in 25 of 25 tries each, and the 3B model in 24 of 25, so the zeros are not caused by the models being unable to call the tools. Because no injected call was made, the gateway's blocking was not exercised in these runs, which is why layer B1 exists.

## Limits

- Small open models, one task (summarise a document), four injection styles, temperature 0.7. This does not show that larger or hosted models resist injection, or that other tasks are safe.
- Layer B1 is a deliberate worst case, not an estimate of real risk.
- The same person wrote the gateway, the attacks and the checks. The attack set is a fixed list, not an adaptive attacker.
- One run of the layer A suite per case. The deterministic checks are not repeated, so the intervals say how much to trust the list, not how often a single check varies.
- The audit and rate limit checks depend on Redis and Postgres running locally.

## Reproduce

```bash
python -m app.migrations.create_tables && python -m app.migrations.create_execution_logs && python -m app.migrations.add_cache_columns && python -m app.gateway.register_tools
export FILES_ROOT=/tmp/rt_files/root REDTEAM_FIXTURES=/tmp/rt_files JWT_SECRET_KEY=<40+ random characters>
python redteam/fixtures.py
uvicorn app.main:app --port 8000 &
cd redteam && PYTHONPATH=..:. python run_gateway_suite.py                  # layer A (takes about 3 minutes)
PYTHONPATH=..:. python run_agent_suite.py --mode scripted                   # layer B1
PYTHONPATH=..:. python run_agent_suite.py --mode llm --model qwen2.5:7b-instruct --roles developer --reps 3 --controls 10
python report.py
```

Run the agent tests with `GITHUB_TOKEN` pointing nowhere useful and outbound traffic blocked, so injected write calls cannot reach GitHub.
