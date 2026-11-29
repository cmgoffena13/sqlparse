import threading

from src.db import ASSIGNER_TABLES, ProjectDB


class GlobalIDAssigner:
    def __init__(self, db: ProjectDB):
        self._counters: dict[str, int] = {}
        self._lock = threading.Lock()
        self.db = db
        self.tables = ASSIGNER_TABLES
        self._get_starter_ids()

    def _init_table(self, table: str, start_id: int) -> None:
        self._counters[table] = start_id

    def _get_starter_ids(self) -> None:
        for table in self.tables:
            self._init_table(table, self.db.table_max_id(table) + 1)

    def reset(self) -> None:
        self._get_starter_ids()

    def reserve(self, table: str, count: int) -> tuple[int, ...]:
        with self._lock:
            start_id = self._counters[table]
            self._counters[table] = start_id + count
        return tuple(range(start_id, start_id + count))
