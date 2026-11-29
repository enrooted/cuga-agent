"""Stored agent settings reach the sandbox in both published and draft chats."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from cuga.backend.agent_spawn import runtime as spawn
from cuga.backend.cuga_graph.nodes.cuga_lite.adapter.graph_adapter import AgentGraphAdapter
from cuga.backend.cuga_graph.nodes.cuga_lite.cuga_lite_graph import CugaLiteState
from cuga.backend.cuga_graph.nodes.cuga_lite.providers.langchain import DirectLangChainToolsProvider
from cuga.backend.cuga_graph.nodes.cuga_lite.tracking.tracker import ToolCallTracker, counted_tool_call
from cuga.backend.cuga_graph.nodes.cuga_supervisor.cuga_supervisor_state import CugaSupervisorState
from cuga.backend.cuga_graph.nodes.cuga_supervisor.supervisor_graph_adapter import SupervisorGraphAdapter
from cuga.backend.cuga_graph.state.agent_state import default_state
from cuga.backend.cuga_graph.utils.agent_loop import AgentLoop, AgentLoopAnswer
from cuga.backend.server import main
from cuga.backend.server.manage_routes.helpers import extract_agent_feature_overrides
from cuga.config import settings

pytestmark = pytest.mark.unit


def lite_adapter():
    return AgentGraphAdapter(
        tracker=MagicMock(),
        base_callbacks=[],
        task_todos_ref=[],
        tools_context_ref={},
        base_tool_provider=DirectLangChainToolsProvider(tools=[]),
        static_prompt="Use the available tools.",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("draft", [False, True])
async def test_research_agents_in_one_registry(monkeypatch, tmp_path, draft):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(settings.policy, "enabled", False)
    monkeypatch.setattr(settings.evolve, "enabled", False)
    monkeypatch.setattr(settings.agent_spawn, "enabled", False)
    for key, value in {
        "sandbox_mode": "local",
        "enable_filesystem_tools": False,
        "enable_shell_tool": False,
        "enable_todos": False,
        "reflection_enabled": False,
        "pre_execute_verify_enabled": False,
        "max_tool_calls_per_run": 2,
    }.items():
        monkeypatch.setattr(settings.advanced_features, key, value)
    configs = {
        "research": {
            "agent": {"kind": "supervisor"},
            "feature_flags": {
                "max_tool_calls_per_run": 5,
                "enable_filesystem_tools": True,
                "enable_todos": True,
            },
        },
        "researcher": {"feature_flags": {"max_tool_calls_per_run": 8, "agent_spawn": True}},
        "handbook": {"advanced_features": {"max_tool_calls_per_run": 1}},
        "legacy": {"agent": {"kind": "single"}},
    }
    monkeypatch.setattr(main.agent_registry, "is_agent_registry_enabled", lambda: True)
    monkeypatch.setattr(
        main, "app_state", SimpleNamespace(agent=None, agent_graphs_cache={}, checkpointer=None)
    )
    monkeypatch.setattr(
        "cuga.backend.server.config_store.load_config",
        AsyncMock(side_effect=lambda _, key: (configs[key], 1)),
    )
    monkeypatch.setattr(
        "cuga.backend.server.config_store.load_draft", AsyncMock(side_effect=configs.__getitem__)
    )
    monkeypatch.setattr("cuga.backend.cuga_graph.policy.configurable.create_agent_policy_system", AsyncMock())
    monkeypatch.setattr(
        "cuga.backend.cuga_graph.graph.DynamicAgentGraph",
        MagicMock(side_effect=lambda _, **options: SimpleNamespace(**options, build_graph=AsyncMock())),
    )

    async def turn_config(agent_id):
        stored = await main._resolve_stream_agent(None, agent_id, draft)
        graph = MagicMock()
        loop = AgentLoop(
            thread_id=agent_id,
            graph=graph,
            tracker=MagicMock(),
            langfuse_handler=None,
            agent_spawn=stored.agent_spawn,
            max_tool_calls_per_run=stored.max_tool_calls_per_run,
            enable_todos=stored.enable_todos,
            enable_filesystem_tools=stored.enable_filesystem_tools,
        )
        loop.get_stream(None)
        return graph.astream.call_args.kwargs["config"]

    async def run_searches(agent_id):
        cfg = await turn_config(agent_id)
        adapter = lite_adapter()
        state = CugaLiteState(thread_id=agent_id, script="for i in range(10):\n    await search()")
        await adapter.build_prepare_node({})(state, cfg)
        assert "write_file" not in adapter._tools_context
        assert ("spawn_agent" in adapter._tools_context) == (agent_id == "researcher")
        assert ("get_agent_result" in adapter._tools_context) == (agent_id == "researcher")
        calls = []

        async def search():
            calls.append(agent_id)
            return "evidence"

        adapter._tools_context["search"] = search
        result = await adapter.build_sandbox_node(agent_id, [])(state, cfg)
        assert result["tool_budget_exhausted"]
        return len(calls)

    assert await asyncio.gather(*(run_searches(key) for key in ("researcher", "handbook", "legacy"))) == [
        8,
        1,
        2,
    ]

    cfg = await turn_config("research")
    adapter = SupervisorGraphAdapter(agents={})
    state = CugaSupervisorState(**default_state(None, None, "Research").model_dump())
    prepared = await adapter.build_prepare_node()(state, cfg)
    assert "TODOS FOR COMPLEX TASKS" in prepared.update["prepared_prompt"]
    await adapter._agent_tools_context["write_file"](path="research_request.md", content="Question")
    assert (tmp_path / "cuga_workspace/research/research_request.md").read_text() == "Question"

    # One supervisor delegation leaves four searches in its child's sandbox.
    # The same researcher can use eight calls on a standalone turn.
    searches = []

    async def delegate():
        searches.append(await run_searches("researcher"))

    adapter._agent_tools_context["delegate"] = counted_tool_call(delegate)
    state.script = "await delegate()"
    result = await adapter.build_execute_node()(state, cfg)
    assert searches == [4]
    assert result["tool_calls_used_run"] == 5
    assert result["tool_budget_exhausted"]

    cfg["configurable"]["enable_todos"] = False
    prepared = await adapter.build_prepare_node()(state, cfg)
    assert "TODOS FOR COMPLEX TASKS" not in prepared.update["prepared_prompt"]
    assert "create_update_todos" not in adapter._agent_tools_context


@pytest.mark.asyncio
@pytest.mark.parametrize("emit_spawn", [True, False])
async def test_stream_driven_from_separate_tasks_returns_answer(monkeypatch, emit_spawn):
    monkeypatch.setattr(settings.agent_spawn, "enabled", True)
    loop = AgentLoop("thread", None, MagicMock(), MagicMock())

    async def graph_events(state, resume):
        if emit_spawn:
            spawn._emit("SpawnAgent", {"task": "research"})
        yield ((), {"CodeAgent": {"script": "hello"}})

    answer = AgentLoopAnswer(end=True, answer="done", tools=[])
    monkeypatch.setattr(loop, "get_stream", graph_events)
    monkeypatch.setattr(loop, "get_output", AsyncMock(return_value=answer))
    stream = loop.run_stream()
    items = []
    while True:
        event, status = await main._next_event_or_stop(stream, None)
        if status == "done":
            break
        items.append(event)
    assert items[-1] == answer
    assert any("event: SubAgent" in event for event in items[:-1]) == emit_spawn


def test_helper_inherits_explicit_filesystem_and_spawn_flags():
    parent = {"configurable": {"enable_filesystem_tools": False, "agent_spawn": True}}
    runtime = spawn.SpawnAgentRuntime.from_parent(parent_config=parent, parent_structured_tools=[])
    cfg = runtime._build_invoke_config()["configurable"]
    assert cfg["enable_filesystem_tools"] is False
    assert cfg["agent_spawn"] is True


def test_zero_budget_and_false_spawn_override_advanced_defaults():
    flags = extract_agent_feature_overrides(
        {
            "advanced_features": {"max_tool_calls_per_run": 1, "agent_spawn": True},
            "feature_flags": {"max_tool_calls_per_run": 0, "agent_spawn": False},
        }
    )
    assert flags["agent_spawn"] is False
    with ToolCallTracker.turn_budget(flags["max_tool_calls_per_run"]):
        ToolCallTracker.seed_call_budget(100)
        ToolCallTracker.enforce_call_budget()
        assert not ToolCallTracker.budget_exhausted()


@pytest.mark.asyncio
async def test_async_helper_shares_budget_with_later_supervisor_steps():
    from cuga.backend.cuga_graph.nodes.cuga_lite.tracking.tracker import RunToolCallBudgetExceeded

    child_ready = asyncio.Event()
    next_step = asyncio.Event()

    async def search():
        return "evidence"

    async def helper():
        ToolCallTracker.seed_call_budget(0, max_tool_calls_per_run=100)
        await counted_tool_call(search)()
        child_ready.set()
        await next_step.wait()
        with pytest.raises(RunToolCallBudgetExceeded):
            await counted_tool_call(search)()

    async def start_helper():
        return asyncio.create_task(helper())

    with ToolCallTracker.turn_budget(3):
        ToolCallTracker.seed_call_budget(0)
        task = await counted_tool_call(start_helper)()
        await child_ready.wait()
        # The previous checkpoint only knew about the spawn itself.
        ToolCallTracker.seed_call_budget(1, 1)
        await counted_tool_call(search)()
        next_step.set()
        await task
        assert ToolCallTracker.budget_exhausted()
        assert ToolCallTracker.get_thread_budget_used() == 3


@pytest.mark.parametrize(
    "key, value", [("max_tool_calls_per_run", -1), ("max_tool_calls_per_run", True), ("agent_spawn", "false")]
)
def test_invalid_overrides_are_rejected(key, value):
    with pytest.raises(ValueError, match=key):
        extract_agent_feature_overrides({"feature_flags": {key: value}})


@pytest.mark.asyncio
async def test_removing_draft_overrides_restores_inheritance():
    from cuga.backend.server.manage_routes.draft_ops import rebuild_agent_from_config

    agent = SimpleNamespace(build_graph=AsyncMock())
    await rebuild_agent_from_config(
        agent, {"feature_flags": {"max_tool_calls_per_run": 4, "agent_spawn": True}}, use_draft=True
    )
    assert agent.max_tool_calls_per_run == 4
    assert agent.agent_spawn is True
    await rebuild_agent_from_config(agent, {}, use_draft=True)
    assert agent.max_tool_calls_per_run is None
    assert agent.agent_spawn is None
