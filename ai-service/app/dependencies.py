from typing import Annotated

from fastapi import Depends, Request
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from app.llm.base import LLMProvider
from app.storage import SQLiteStorage


def get_storage(request: Request) -> SQLiteStorage:
    return request.app.state.storage


def get_llm_provider(request: Request) -> LLMProvider:
    return request.app.state.llm_provider


def get_graph_checkpointer(request: Request) -> AsyncSqliteSaver:
    return request.app.state.graph_checkpointer


StorageDep = Annotated[SQLiteStorage, Depends(get_storage)]
LLMProviderDep = Annotated[LLMProvider, Depends(get_llm_provider)]
GraphCheckpointerDep = Annotated[AsyncSqliteSaver, Depends(get_graph_checkpointer)]
