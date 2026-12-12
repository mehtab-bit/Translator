from __future__ import annotations

from dataclasses import dataclass, field

from app.db import Database
from app.llm.models_dl import ModelDownloader
from app.llm.server_mgr import LlamaServerManager
from app.translator.pipeline import EventBus, TranslationWorker


@dataclass
class AppState:
    db: Database = field(default_factory=Database)
    server_mgr: LlamaServerManager = field(default_factory=LlamaServerManager)
    bus: EventBus = field(default_factory=EventBus)
    downloader: ModelDownloader = field(default_factory=ModelDownloader)
    worker: TranslationWorker | None = None

    def __post_init__(self) -> None:
        if self.worker is None:
            self.worker = TranslationWorker(self.db, self.server_mgr, self.bus)


app_state = AppState()
