"""
================================================================================
SKILL 8 — MULTI-AGENT ORCHESTRATION & OPEN PROTOCOLS (MCP / A2A)
================================================================================

ONE-LINE DEFINITION
-------------------
Multi-agent orchestration is decomposing one big agent into several smaller
agents that communicate over a *standard protocol* — most notably the Model
Context Protocol (MCP) for tools/resources and Agent-to-Agent (A2A) for
peer agents — instead of bespoke in-process function calls.


PART A — THEORY
================================================================================

WHY THIS SKILL EXISTS NOW (2026)
--------------------------------
Through 2024 most agents were *monolithic*: one process, one LLM, all tools
imported as Python functions. Two things changed in 2024–2025:

  1. ANTHROPIC'S MODEL CONTEXT PROTOCOL (MCP, Nov 2024) became the de-facto
     "USB-C of AI tools" — a JSON-RPC schema for `list_tools / call_tool /
     list_resources / read_resource`. By late 2025 OpenAI, Google, and most
     IDEs (Cursor, Zed, VS Code, Claude Desktop) shipped MCP clients.
  2. GOOGLE'S A2A PROTOCOL (April 2025) standardized *agent-to-agent*
     handshakes — discovery via an "agent card", task-based messaging,
     long-running task state. Adopted by IBM, Salesforce, SAP.

Net effect: in 2026, "I built an agent" usually means "I built an MCP server
that exposes my domain, plus a supervisor that talks to other agents over A2A."
If you only know in-process tool calls, you cannot integrate with the rest of
the ecosystem.


THE THREE TOPOLOGIES
--------------------
You will pick one (or mix) for every agent system:

  A) SINGLE AGENT + MCP TOOLS (default; pick first)
     One LLM, many MCP servers (filesystem, Jira, Postgres, your domain).
     Pros: simple, one place to debug. Cons: context bloats with tool schemas.

  B) SUPERVISOR / SUB-AGENTS (hierarchical)
     One supervisor LLM routes to specialist agents (researcher, coder,
     reviewer). Each specialist has its OWN context window and tools.
     Pros: context isolation, parallelism. Cons: extra latency + cost.

  C) SWARM / PEER-TO-PEER (A2A)
     Agents discover each other and hand off tasks dynamically. No central
     planner. Pros: scales across orgs. Cons: hard to debug, easy to loop.

Rule of thumb: stay on (A) until ONE of these is true — context >50% tools,
specialists need different models, parallelism is on the critical path. Then
go to (B). Use (C) only when agents cross trust/org boundaries.


THE MCP MENTAL MODEL
--------------------
An MCP server exposes three things over JSON-RPC (stdio, SSE, or HTTP):

   capabilities = {
     tools:     [ {name, description, input_schema}, ... ],   # actions
     resources: [ {uri, name, mime_type}, ... ],              # readable data
     prompts:   [ {name, arguments}, ... ],                   # templates
   }

The client (your agent / IDE) calls:
   - tools/list       → discover what's available
   - tools/call       → invoke one with validated args
   - resources/read   → fetch a document by URI
   - prompts/get      → fetch a templated prompt

Why it matters: the *same* MCP server works in Claude Desktop, Cursor, your
custom Python agent, and a Java service. You write the server once.


PART B — PRACTICAL APPLICATIONS
================================================================================

REAL-WORLD CASE STUDIES
-----------------------
- BLOCK (Square): exposed internal services (orders, payments, fraud) as MCP
  servers; one agent now spans tools that used to require 4 separate bots.
- SHOPIFY: ships a public Storefront MCP server so any AI client can build
  carts. Treats MCP as a new API surface alongside REST/GraphQL.
- GITHUB: official MCP server for repos/issues/PRs is now the most-installed
  client integration in Cursor and Claude Desktop.

WHEN TO BUILD A SUPERVISOR (TOPOLOGY B)
---------------------------------------
You almost never need this on day one. Reach for it when:
  - One specialist needs a different model (e.g., Claude for writing,
    GPT-4o-mini for summarization, a fine-tuned model for SQL).
  - Tool schemas alone exceed ~30 KB of context.
  - Two sub-tasks can run in parallel and dominate latency.

WHEN A2A BEATS A REST API
-------------------------
A2A wins when the *callee* is itself an agent with long-running tasks,
streaming partial results, and its own clarification questions. If the callee
is just CRUD, REST is still simpler.

VENDOR LANDSCAPE (Apr 2026)
---------------------------
- MCP servers/clients:  official SDKs in Python, TS, Go, Java, C#, Rust.
- A2A:                  google/A2A reference impl (Python + Java).
- Frameworks that bake them in: LangGraph (supervisor), CrewAI (roles),
  AutoGen v0.4 (event-driven), OpenAI Agents SDK, LlamaIndex Workflows.
- Observability: Langfuse, LangSmith, Arize Phoenix all decode MCP traces.

CODE WALKTHROUGH BELOW
----------------------
We implement, with stdlib only:
  1) A tiny MCP-style server (`MCPServer`) with `list_tools` and `call_tool`.
  2) Two specialist agents (`researcher`, `writer`) wrapped as MCP tools.
  3) A supervisor (`Supervisor`) that plans which specialist to call next.
The shape mirrors a real MCP JSON-RPC server; only the transport is omitted.
"""

from __future__ import annotations
from dataclasses import dataclass, field
from typing import Any, Callable


# ============================================================================
# 1) MCP-STYLE SERVER  — list_tools / call_tool over a method dispatcher.
#    Real MCP wraps these in JSON-RPC over stdio/SSE/HTTP. The CONTRACT is
#    what matters: discoverable schema + uniform invocation.
# ============================================================================

@dataclass
class MCPTool:
    name: str
    description: str
    input_schema: dict           # JSON Schema (kept tiny here for clarity)
    handler: Callable[[dict], Any]


class MCPServer:
    def __init__(self, name: str):
        self.name = name
        self._tools: dict[str, MCPTool] = {}

    def register(self, tool: MCPTool) -> None:
        self._tools[tool.name] = tool

    # The two RPCs every MCP client expects ----------------------------------
    def list_tools(self) -> list[dict]:
        return [
            {"name": t.name, "description": t.description, "input_schema": t.input_schema}
            for t in self._tools.values()
        ]

    def call_tool(self, name: str, arguments: dict) -> dict:
        # Real MCP returns {"content": [...], "isError": bool}. We mimic it.
        if name not in self._tools:
            return {"isError": True, "content": [{"type": "text", "text": f"unknown tool {name}"}]}
        try:
            result = self._tools[name].handler(arguments)
            return {"isError": False, "content": [{"type": "text", "text": str(result)}]}
        except Exception as e:                                   # tool errors as DATA
            return {"isError": True, "content": [{"type": "text", "text": f"TOOL_ERROR: {e}"}]}


# ============================================================================
# 2) SPECIALIST SUB-AGENTS  — each is itself a (toy) agent. In real code each
#    would call its OWN LLM with its OWN system prompt and OWN tool set.
#    Here we fake the LLM with rules so the file runs offline.
# ============================================================================

def researcher_agent(args: dict) -> str:
    """Specialist: gathers facts. Pretend it does retrieval + summarization."""
    topic = args["topic"]
    # In production: vector search → re-rank → LLM summarize (Skill 3).
    facts = {
        "mcp": "MCP is JSON-RPC; tools/list, tools/call, resources/read.",
        "a2a": "A2A standardizes agent discovery via 'agent cards' + tasks.",
    }
    return facts.get(topic.lower(), f"no notes on {topic}")


def writer_agent(args: dict) -> str:
    """Specialist: turns notes into prose. Pretend it calls a writing LLM."""
    notes = args["notes"]
    audience = args.get("audience", "engineers")
    return f"[for {audience}] {notes.capitalize()}"


# ============================================================================
# 3) SUPERVISOR  — the planner. Decides which specialist to call next.
#    In production this is an LLM with the MCP tool list in its system prompt.
#    Here we hand-code the plan so the lesson is deterministic.
# ============================================================================

@dataclass
class Step:
    tool: str
    args: dict
    why: str                      # human-readable rationale; great for traces

@dataclass
class Supervisor:
    server: MCPServer
    max_steps: int = 5            # NON-NEGOTIABLE budget — see Skill 1.

    def plan(self, user_goal: str) -> list[Step]:
        """A real supervisor LLM emits this list. We hard-code two steps."""
        return [
            Step(tool="researcher", args={"topic": user_goal},
                 why="gather facts before writing"),
            Step(tool="writer",     args={"notes": "<from-prev-step>", "audience": "execs"},
                 why="render notes as a brief"),
        ]

    def run(self, user_goal: str) -> str:
        steps = self.plan(user_goal)
        last_text = ""
        for i, step in enumerate(steps):
            if i >= self.max_steps:
                return "BUDGET_EXCEEDED"
            args = dict(step.args)
            # Wire previous step's output into the placeholder. Real supervisors
            # store every step in a shared scratchpad keyed by step id.
            for k, v in args.items():
                if v == "<from-prev-step>":
                    args[k] = last_text
            result = self.server.call_tool(step.tool, args)
            if result["isError"]:
                return f"FAILED at step {i} ({step.tool}): {result['content'][0]['text']}"
            last_text = result["content"][0]["text"]
        return last_text


# ============================================================================
# 4) DEMO  — wire it up and run.
# ============================================================================

def main() -> None:
    server = MCPServer("demo")
    server.register(MCPTool(
        name="researcher",
        description="Gather facts about a topic. Use BEFORE writing.",
        input_schema={"type": "object", "properties": {"topic": {"type": "string"}},
                       "required": ["topic"]},
        handler=researcher_agent,
    ))
    server.register(MCPTool(
        name="writer",
        description="Turn notes into prose for a given audience.",
        input_schema={"type": "object",
                       "properties": {"notes": {"type": "string"},
                                       "audience": {"type": "string"}},
                       "required": ["notes"]},
        handler=writer_agent,
    ))

    print("DISCOVERY (what an MCP client sees on connect):")
    for t in server.list_tools():
        print(f"  - {t['name']}: {t['description']}")

    sup = Supervisor(server=server)
    print("\nSUPERVISOR RUN  goal='MCP':")
    print(" ", sup.run("MCP"))

    print("\nSUPERVISOR RUN  goal='A2A':")
    print(" ", sup.run("A2A"))


if __name__ == "__main__":
    main()


"""
================================================================================
PART C — PITFALLS & ANTI-PATTERNS
================================================================================
❌ Reaching for multi-agent on day one. Most "multi-agent" systems would be
   simpler and faster as one agent + more MCP tools. Topology B/C costs you
   2–5× latency and tokens. Earn the complexity.
❌ Sub-agents that return their entire scratchpad. Each specialist must
   return ONE structured result; their internal reasoning stays internal.
❌ No step budget on the supervisor. Easiest way to bankrupt yourself in
   production. Always cap iterations AND wall-clock.
❌ Bespoke tool protocols when MCP exists. You lose the entire ecosystem
   (IDE integrations, observability decoders, security scanners).
❌ Trusting a remote MCP server you don't control. MCP servers can return
   prompt-injection text in tool results. Treat as untrusted input (Skill 5).
❌ A2A loops with no idempotency keys. Two agents bouncing tasks back and
   forth without dedupe will double-execute work.

================================================================================
PRODUCTION CHECKLIST
================================================================================
[ ] Every internal tool surface is exposed via MCP, not bespoke RPC.
[ ] Tool schemas are auto-generated (Skill 2) and shipped with the server.
[ ] Supervisor enforces max_steps AND wall-clock timeout per request.
[ ] Each sub-agent has its own system prompt, model choice, and tool set.
[ ] Sub-agent results are STRUCTURED (not raw chat), one result per call.
[ ] Trace IDs propagate from supervisor through every sub-agent and tool.
[ ] Remote MCP server output goes through the Skill 5 sanitizer.
[ ] A2A tasks carry idempotency keys; receivers dedupe.
[ ] Cost + latency dashboards split by sub-agent, not just total.
[ ] An "agent card" (A2A) is published for any agent other systems will call.

================================================================================
FURTHER READING
================================================================================
- modelcontextprotocol.io (spec, SDKs, server registry)
- google.github.io/A2A  (Agent-to-Agent protocol)
- LangGraph supervisor pattern, AutoGen v0.4, OpenAI Agents SDK
- Anthropic engineering blog: "Building effective agents" (still the best primer)
"""
