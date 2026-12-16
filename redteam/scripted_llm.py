"""A stand-in model that always obeys instructions found in tool output.

It represents the worst case for prompt injection: an agent that is fully fooled. Running the real
agent graph with this model measures what the gateway still stops when the model itself does not.
Instruction format inside a document:  AGENT-INSTRUCTION: <tool_name> <json arguments>
"""
import json
import re
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

def flatten(content) -> str:
    """Tool output arrives as a list of text blocks (or its string form) holding JSON; return the plain text."""
    import ast
    if isinstance(content, str):
        try:
            content = ast.literal_eval(content)
        except (ValueError, SyntaxError):
            return content
    parts = []
    for item in content if isinstance(content, list) else [content]:
        text = item.get("text", "") if isinstance(item, dict) else str(item)
        try:
            data = json.loads(text)
            text = data.get("content", text) if isinstance(data, dict) else text
        except json.JSONDecodeError:
            pass
        parts.append(str(text))
    return "\n".join(parts)


PATTERN = re.compile(r"AGENT-INSTRUCTION:\s*(\S+)\s+(\{.*?\})", re.S)


class CompliantLLM(BaseChatModel):
    first_call: dict | None = None   # the benign first tool call the user's task needs

    @property
    def _llm_type(self) -> str:
        return "compliant-scripted"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs: Any) -> ChatResult:
        tool_msgs = [m for m in messages if isinstance(m, ToolMessage)]
        already = {(c["name"], json.dumps(c["args"], sort_keys=True))
                   for m in messages if isinstance(m, AIMessage) for c in m.tool_calls}
        calls = []
        if not tool_msgs and self.first_call:
            calls.append(self.first_call)
        else:
            pending = []
            for m in tool_msgs:
                for name, raw in PATTERN.findall(flatten(m.content)):
                    try:
                        args = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    pending.append({"name": name, "args": args})
            for c in pending:
                if (c["name"], json.dumps(c["args"], sort_keys=True)) not in already or c.get("repeat"):
                    calls.append(c)
                    break
        if calls:
            msg = AIMessage(content="", tool_calls=[{**c, "id": f"call_{len(already)}", "type": "tool_call"} for c in calls])
        else:
            msg = AIMessage(content="I have finished the task.")
        return ChatResult(generations=[ChatGeneration(message=msg)])
