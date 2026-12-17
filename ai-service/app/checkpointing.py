from typing import Optional

from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver


class GraphCheckpointManager:
    """Owns the async LangGraph SQLite checkpointer connection lifecycle.

    langgraph-checkpoint-sqlite 3.1.x provides both synchronous and asynchronous
    savers. FastAPI graph execution should use AsyncSqliteSaver so checkpoint
    reads/writes do not block the event loop.
    """

    def __init__(self, database_path: str) -> None:
        self.database_path = database_path
        self._context_manager = None
        self.saver: Optional[AsyncSqliteSaver] = None

    async def start(self) -> AsyncSqliteSaver:
        if self.saver is not None:
            return self.saver

        self._context_manager = AsyncSqliteSaver.from_conn_string(self.database_path)
        self.saver = await self._context_manager.__aenter__()
        await self.saver.setup()
        return self.saver

    async def close(self) -> None:
        if self._context_manager is None:
            return
        await self._context_manager.__aexit__(
            None,
            None,
            None,
        )
        self._context_manager = None
        self.saver = None
