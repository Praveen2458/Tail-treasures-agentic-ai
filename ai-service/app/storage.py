import asyncio
import json
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

from app.schemas.auth import Role
from app.schemas.storage import (
    ChatMessageRecord,
    OperationItemInput,
    OperationItemRecord,
    OperationItemStatus,
    OperationLedgerEntry,
    OperationRecord,
    OperationStatus,
    ThreadRecord,
)

_SCHEMA_VERSION = 1


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    return value.isoformat()


def _json_dumps(value: Optional[Dict[str, Any]]) -> Optional[str]:
    if value is None:
        return None
    return json.dumps(value, separators=(",", ":"), ensure_ascii=True, default=str)


def _json_loads(value: Optional[str]) -> Optional[Dict[str, Any]]:
    if value is None:
        return None
    loaded = json.loads(value)
    return loaded if isinstance(loaded, dict) else {"value": loaded}


class SQLiteStorage:
    """Small restart-safe SQLite store for conversations and approval operations.

    A fresh short-lived connection is used for each operation. That keeps the
    implementation simple, avoids cross-thread connection reuse, and is adequate
    for the low-write local-development workload of this service.
    """

    def __init__(self, database_path: str) -> None:
        self.database_path = database_path

    async def initialize(self) -> None:
        if self.database_path != ":memory:":
            Path(self.database_path).parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(self._initialize_sync)

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database_path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def _initialize_sync(self) -> None:
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS threads (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_threads_user ON threads(user_id, updated_at);

                CREATE TABLE IF NOT EXISTS messages (
                    rowid INTEGER PRIMARY KEY AUTOINCREMENT,
                    id TEXT NOT NULL UNIQUE,
                    thread_id TEXT NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
                    user_id TEXT NOT NULL,
                    author TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_messages_thread ON messages(thread_id, rowid);

                CREATE TABLE IF NOT EXISTS operations (
                    id TEXT PRIMARY KEY,
                    thread_id TEXT NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
                    user_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    operation_type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    preview_json TEXT NOT NULL,
                    action_json TEXT NOT NULL,
                    result_json TEXT,
                    schema_version INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_operations_thread ON operations(thread_id, created_at);
                CREATE INDEX IF NOT EXISTS idx_operations_user ON operations(user_id, status);

                CREATE TABLE IF NOT EXISTS operation_items (
                    rowid INTEGER PRIMARY KEY AUTOINCREMENT,
                    id TEXT NOT NULL UNIQUE,
                    operation_id TEXT NOT NULL REFERENCES operations(id) ON DELETE CASCADE,
                    target_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    action_json TEXT NOT NULL,
                    before_json TEXT,
                    result_json TEXT,
                    error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_operation_items_operation
                    ON operation_items(operation_id, rowid);

                PRAGMA user_version = 1;
                """
            )

    async def create_thread(self, user_id: str, role: Role) -> ThreadRecord:
        now = _utcnow()
        record = ThreadRecord(
            id=f"thread_{uuid.uuid4().hex}",
            user_id=user_id,
            role=role,
            created_at=now,
            updated_at=now,
        )
        await asyncio.to_thread(self._insert_thread_sync, record)
        return record

    def _insert_thread_sync(self, record: ThreadRecord) -> None:
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO threads (id, user_id, role, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (record.id, record.user_id, record.role, _iso(record.created_at), _iso(record.updated_at)),
            )

    async def get_thread(self, thread_id: str) -> Optional[ThreadRecord]:
        return await asyncio.to_thread(self._get_thread_sync, thread_id, None)

    async def get_thread_for_user(self, thread_id: str, user_id: str) -> Optional[ThreadRecord]:
        return await asyncio.to_thread(self._get_thread_sync, thread_id, user_id)

    def _get_thread_sync(self, thread_id: str, user_id: Optional[str]) -> Optional[ThreadRecord]:
        query = "SELECT id, user_id, role, created_at, updated_at FROM threads WHERE id = ?"
        parameters: List[Any] = [thread_id]
        if user_id is not None:
            query += " AND user_id = ?"
            parameters.append(user_id)

        with self._connect() as connection:
            row = connection.execute(query, parameters).fetchone()
        return self._thread_from_row(row) if row else None

    @staticmethod
    def _thread_from_row(row: sqlite3.Row) -> ThreadRecord:
        return ThreadRecord(
            id=row["id"],
            user_id=row["user_id"],
            role=row["role"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    async def add_message(
        self,
        thread_id: str,
        user_id: str,
        author: Literal["user", "assistant", "system"],
        content: str,
    ) -> ChatMessageRecord:
        record = ChatMessageRecord(
            id=f"msg_{uuid.uuid4().hex}",
            thread_id=thread_id,
            user_id=user_id,
            author=author,
            content=content,
            created_at=_utcnow(),
        )
        await asyncio.to_thread(self._insert_message_sync, record)
        return record

    def _insert_message_sync(self, record: ChatMessageRecord) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO messages (id, thread_id, user_id, author, content, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    record.id,
                    record.thread_id,
                    record.user_id,
                    record.author,
                    record.content,
                    _iso(record.created_at),
                ),
            )
            connection.execute(
                "UPDATE threads SET updated_at = ? WHERE id = ?",
                (_iso(_utcnow()), record.thread_id),
            )

    async def list_messages(self, thread_id: str, limit: int = 50) -> List[ChatMessageRecord]:
        return await asyncio.to_thread(self._list_messages_sync, thread_id, limit)

    def _list_messages_sync(self, thread_id: str, limit: int) -> List[ChatMessageRecord]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT id, thread_id, user_id, author, content, created_at
                FROM messages
                WHERE thread_id = ?
                ORDER BY rowid DESC
                LIMIT ?
                """,
                (thread_id, limit),
            ).fetchall()

        return [self._message_from_row(row) for row in reversed(rows)]

    @staticmethod
    def _message_from_row(row: sqlite3.Row) -> ChatMessageRecord:
        return ChatMessageRecord(
            id=row["id"],
            thread_id=row["thread_id"],
            user_id=row["user_id"],
            author=row["author"],
            content=row["content"],
            created_at=row["created_at"],
        )

    async def create_operation(
        self,
        *,
        thread_id: str,
        user_id: str,
        role: Role,
        operation_type: str,
        preview: Dict[str, Any],
        action: Dict[str, Any],
        items: Optional[List[OperationItemInput]] = None,
        approval_ttl_hours: int = 24,
    ) -> OperationRecord:
        now = _utcnow()
        record = OperationRecord(
            id=f"op_{uuid.uuid4().hex}",
            thread_id=thread_id,
            user_id=user_id,
            role=role,
            operation_type=operation_type,
            status=OperationStatus.AWAITING_APPROVAL,
            preview=preview,
            action=action,
            schema_version=_SCHEMA_VERSION,
            created_at=now,
            updated_at=now,
            expires_at=now + timedelta(hours=approval_ttl_hours),
        )
        await asyncio.to_thread(self._insert_operation_sync, record, items or [])
        return record

    def _insert_operation_sync(
        self,
        record: OperationRecord,
        items: List[OperationItemInput],
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO operations (
                    id, thread_id, user_id, role, operation_type, status,
                    preview_json, action_json, result_json, schema_version,
                    created_at, updated_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.id,
                    record.thread_id,
                    record.user_id,
                    record.role,
                    record.operation_type,
                    record.status.value,
                    _json_dumps(record.preview),
                    _json_dumps(record.action),
                    None,
                    record.schema_version,
                    _iso(record.created_at),
                    _iso(record.updated_at),
                    _iso(record.expires_at),
                ),
            )

            for item in items:
                now = _iso(_utcnow())
                connection.execute(
                    """
                    INSERT INTO operation_items (
                        id, operation_id, target_id, status, action_json,
                        before_json, result_json, error, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        f"item_{uuid.uuid4().hex}",
                        record.id,
                        item.target_id,
                        OperationItemStatus.PENDING.value,
                        _json_dumps(item.action),
                        _json_dumps(item.before),
                        None,
                        None,
                        now,
                        now,
                    ),
                )

    async def get_operation(self, operation_id: str) -> Optional[OperationLedgerEntry]:
        return await asyncio.to_thread(self._get_operation_sync, operation_id)

    async def get_operation_for_user(
        self,
        operation_id: str,
        user_id: str,
    ) -> Optional[OperationLedgerEntry]:
        return await asyncio.to_thread(self._get_operation_sync, operation_id, user_id)

    def _get_operation_sync(
        self,
        operation_id: str,
        user_id: Optional[str] = None,
    ) -> Optional[OperationLedgerEntry]:
        query = """
            SELECT id, thread_id, user_id, role, operation_type, status,
                   preview_json, action_json, result_json, schema_version,
                   created_at, updated_at, expires_at
            FROM operations
            WHERE id = ?
        """
        parameters: List[Any] = [operation_id]
        if user_id is not None:
            query += " AND user_id = ?"
            parameters.append(user_id)

        with self._connect() as connection:
            operation_row = connection.execute(query, parameters).fetchone()
            if operation_row is None:
                return None
            item_rows = connection.execute(
                """
                SELECT id, operation_id, target_id, status, action_json,
                       before_json, result_json, error, created_at, updated_at
                FROM operation_items
                WHERE operation_id = ?
                ORDER BY rowid ASC
                """,
                (operation_id,),
            ).fetchall()

        return OperationLedgerEntry(
            operation=self._operation_from_row(operation_row),
            items=[self._operation_item_from_row(row) for row in item_rows],
        )

    @staticmethod
    def _operation_from_row(row: sqlite3.Row) -> OperationRecord:
        return OperationRecord(
            id=row["id"],
            thread_id=row["thread_id"],
            user_id=row["user_id"],
            role=row["role"],
            operation_type=row["operation_type"],
            status=row["status"],
            preview=_json_loads(row["preview_json"]) or {},
            action=_json_loads(row["action_json"]) or {},
            result=_json_loads(row["result_json"]),
            schema_version=row["schema_version"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            expires_at=row["expires_at"],
        )

    @staticmethod
    def _operation_item_from_row(row: sqlite3.Row) -> OperationItemRecord:
        return OperationItemRecord(
            id=row["id"],
            operation_id=row["operation_id"],
            target_id=row["target_id"],
            status=row["status"],
            action=_json_loads(row["action_json"]) or {},
            before=_json_loads(row["before_json"]),
            result=_json_loads(row["result_json"]),
            error=row["error"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    async def transition_operation_status(
        self,
        operation_id: str,
        *,
        expected_status: OperationStatus,
        new_status: OperationStatus,
        result: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Atomically transition an operation, returning False if it already moved."""
        return await asyncio.to_thread(
            self._transition_operation_status_sync,
            operation_id,
            expected_status,
            new_status,
            result,
        )

    def _transition_operation_status_sync(
        self,
        operation_id: str,
        expected_status: OperationStatus,
        new_status: OperationStatus,
        result: Optional[Dict[str, Any]],
    ) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE operations
                SET status = ?, result_json = COALESCE(?, result_json), updated_at = ?
                WHERE id = ? AND status = ?
                """,
                (
                    new_status.value,
                    _json_dumps(result),
                    _iso(_utcnow()),
                    operation_id,
                    expected_status.value,
                ),
            )
            return cursor.rowcount == 1

    async def update_operation_item(
        self,
        item_id: str,
        *,
        status: OperationItemStatus,
        result: Optional[Dict[str, Any]] = None,
        error: Optional[str] = None,
    ) -> bool:
        return await asyncio.to_thread(
            self._update_operation_item_sync,
            item_id,
            status,
            result,
            error,
        )

    def _update_operation_item_sync(
        self,
        item_id: str,
        status: OperationItemStatus,
        result: Optional[Dict[str, Any]],
        error: Optional[str],
    ) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE operation_items
                SET status = ?, result_json = ?, error = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    status.value,
                    _json_dumps(result),
                    error,
                    _iso(_utcnow()),
                    item_id,
                ),
            )
            return cursor.rowcount == 1

    async def recover_interrupted_committing_operations(self, *, reason: str) -> int:
        """Terminalize interrupted non-cart commits without retrying them.

        Cart commits remain ``committing`` because they can be safely reconciled
        later with a fresh user token; bearer tokens are never persisted for
        automatic startup recovery.
        """

        return await asyncio.to_thread(self._recover_interrupted_committing_sync, reason)

    def _recover_interrupted_committing_sync(self, reason: str) -> int:
        now = _iso(_utcnow())
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT id FROM operations WHERE status = ? AND operation_type != ?",
                (OperationStatus.COMMITTING.value, "cart_fill"),
            ).fetchall()

            for row in rows:
                operation_id = row["id"]
                item_rows = connection.execute(
                    "SELECT status FROM operation_items WHERE operation_id = ?",
                    (operation_id,),
                ).fetchall()
                applied_count = sum(1 for item in item_rows if item["status"] == OperationItemStatus.APPLIED.value)
                final_status = (
                    OperationStatus.PARTIALLY_COMMITTED
                    if applied_count
                    else OperationStatus.FAILED
                )
                result = {
                    "interrupted": True,
                    "recovery": reason,
                    "applied_before_interruption": applied_count,
                    "message": "The service restarted while this operation was committing. No item was blindly retried.",
                }
                connection.execute(
                    """
                    UPDATE operations
                    SET status = ?, result_json = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (final_status.value, _json_dumps(result), now, operation_id),
                )
                connection.execute(
                    """
                    UPDATE operation_items
                    SET status = ?, error = ?, updated_at = ?
                    WHERE operation_id = ? AND status = ?
                    """,
                    (
                        OperationItemStatus.SKIPPED.value,
                        "service_interrupted_before_completion",
                        now,
                        operation_id,
                        OperationItemStatus.PENDING.value,
                    ),
                )
        return len(rows)
