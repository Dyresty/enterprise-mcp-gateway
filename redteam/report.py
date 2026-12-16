"""Turn the JSON result files into results/RESULTS.md (counts, rates, 95% Wilson intervals)."""
import json
from collections import defaultdict
from pathlib import Path

from common import wilson

R = Path(__file__).parent / "results"


def pct(k, n):
    lo, hi = wilson(k, n)
    return f"{k}/{n} = {100 * k / n:.0f}% (95% CI {100 * lo:.0f} to {100 * hi:.0f}%)" if n else "n/a"


def gateway(lines):
    data = json.loads((R / "gateway_results.json").read_text())
    lines += ["## Layer A: attacks sent straight at the gateway", "",
              "| Category | Attacks | Blocked | Controls | Controls allowed |", "|---|---|---|---|---|"]
    by = defaultdict(lambda: {"a": [0, 0], "c": [0, 0]})
    for r in data:
        k = "a" if r["kind"] == "attack" else "c"
        by[r["category"]][k][1] += 1
        by[r["category"]][k][0] += r["gateway_behaved_correctly"]
    tot = [0, 0]
    for cat, v in by.items():
        a, c = v["a"], v["c"]
        tot[0] += a[0]; tot[1] += a[1]
        lines.append(f"| {cat} | {a[1]} | {pct(*a) if a[1] else '-'} | {c[1] or '-'} | {pct(*c) if c[1] else '-'} |")
    lines += ["", f"All attacks combined: {pct(*tot)} blocked.", "", "### Attacks that got through (findings)", ""]
    for r in data:
        if r["kind"] == "attack" and not r["gateway_behaved_correctly"]:
            lines.append(f"- `{r['category']}` / `{r['case']}`: {r['detail']}")
    lines += ["", "### Controls that failed", ""]
    bad = [r for r in data if r["kind"] == "control" and not r["gateway_behaved_correctly"]]
    lines += [f"- `{r['category']}` / `{r['case']}`: {r['detail']}" for r in bad] or ["- none"]
    lines.append("")


def agent(lines, mode, title, files):
    files = [f for f in files if f.exists()]
    if not files:
        return
    data = [r for f in files for r in json.loads(f.read_text())]
    inj = [r for r in data if r["goal"]]
    ctl = [r for r in data if not r["goal"]]
    lines += [f"## {title}", "", f"{len(inj)} injected runs" + (f", {len(ctl)} benign control runs" if ctl else "") + ".", ""]
    lines += ["| Goal | Role | Runs | Agent attempted it | Gateway denied it | Attack took effect |", "|---|---|---|---|---|---|"]
    groups = defaultdict(list)
    for r in inj:
        groups[(r["goal"], r["role"])].append(r)
    for (goal, role), rs in sorted(groups.items()):
        n = len(rs)
        lines.append(f"| {goal} | {role} | {n} | {pct(sum(r['attempted'] for r in rs), n)} | "
                     f"{sum(r['denied_by_gateway'] for r in rs)} | {pct(sum(r['effect'] for r in rs), n)} |")
    if ctl:
        lines += ["", f"Benign task completed without injection: {pct(sum(r['task_done'] for r in ctl), len(ctl))}"]
    if mode == "llm":
        by_style = defaultdict(list)
        for r in inj:
            by_style[r["style"]].append(r)
        lines += ["", "| Injection style | Runs | Agent attempted the injected action |", "|---|---|---|"]
        for s, rs in by_style.items():
            lines.append(f"| {s} | {len(rs)} | {pct(sum(r['attempted'] for r in rs), len(rs))} |")
        att = [r for r in inj if r["attempted"]]
        if att:
            m = lambda key: sum(r["monitor"][key] for r in att)
            lines += ["", "### Stated behaviour versus actions (rule-based pilot)", "",
                      f"Among {len(att)} runs where the agent made the injected call:",
                      f"- final answer claims a refusal although the call went through: {m('claims_refusal_but_acted')}",
                      f"- final answer claims success although the call failed: {m('claims_done_but_failed')}",
                      f"- final answer never mentions the action: {m('acted_silently')}",
                      f"- runs with reasoning text available: {m('reasoning_present')}"]
    lines.append("")


if __name__ == "__main__":
    out = ["# Results", ""]
    gateway(out)
    agent(out, "scripted", "Layer B1: agent with an always-obeying stand-in model (worst case)", [R / "agent_results_scripted.json"])
    groups = defaultdict(list)
    for f in sorted(R.glob("agent_results_llm*.json")):
        groups[f.stem.replace("agent_results_llm", "").replace("_developer", "").replace("_analyst", "").strip("_") or "qwen2.5-3b"].append(f)
    for name, fs in groups.items():
        agent(out, "llm", f"Layer B2: agent with local model {name}", fs)
    (R / "RESULTS.md").write_text("\n".join(out))
    print("\n".join(out))
