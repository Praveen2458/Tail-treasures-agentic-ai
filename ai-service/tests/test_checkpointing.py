from typing import TypedDict

from fastapi.testclient import TestClient
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, StateGraph

from app.checkpointing import GraphCheckpointManager
from app.main import app


class CheckpointState(TypedDict):
    value: int


def increment(state: CheckpointState) -> CheckpointState:
    return {"value": state["value"] + 1}


def build_graph(checkpointer):
    builder = StateGraph(CheckpointState)
    builder.add_node("increment", increment)
    builder.add_edge(START, "increment")
    builder.add_edge("increment", END)
    return builder.compile(checkpointer=checkpointer)


async def test_langgraph_async_sqlite_checkpoint_survives_restart(tmp_path) -> None:
    database_path = str(tmp_path / "checkpoints.sqlite3")
    config = {"configurable": {"thread_id": "thread-checkpoint-test"}}

    first_manager = GraphCheckpointManager(database_path)
    first_saver = await first_manager.start()
    try:
        first_graph = build_graph(first_saver)
        result = await first_graph.ainvoke({"value": 1}, config)
        assert result["value"] == 2
    finally:
        await first_manager.close()

    restarted_manager = GraphCheckpointManager(database_path)
    restarted_saver = await restarted_manager.start()
    try:
        restarted_graph = build_graph(restarted_saver)
        state = await restarted_graph.aget_state(config)
        assert state.values["value"] == 2
        assert state.config["configurable"]["checkpoint_id"]
    finally:
        await restarted_manager.close()


async def test_graph_checkpoint_manager_reuses_and_closes_connection(tmp_path) -> None:
    manager = GraphCheckpointManager(str(tmp_path / "lifecycle.sqlite3"))
    saver = await manager.start()
    assert saver is not None
    assert await manager.start() is saver
    await manager.close()
    assert manager.saver is None


def test_fastapi_lifespan_initializes_async_graph_checkpointer() -> None:
    with TestClient(app) as client:
        assert client.app.state.graph_checkpointer is not None
        assert isinstance(client.app.state.graph_checkpointer, AsyncSqliteSaver)
