"""AppState — cross-session working state, stored in ~/.noveltrans/state.json.

Remembers which novel you were working on (and the ones before it) so the app
can reopen right where you left off, without pasting the URL again.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_STATE_DIR = Path.home() / ".noveltrans"
STATE_FILE = "state.json"
MAX_RECENT = 20


@dataclass(frozen=True)
class OpenTab:
    """One outer workspace tab worth restoring: its novel and which inner step was showing."""

    path: str
    step: int = 0


def _is_project(path: str) -> bool:
    return bool(path) and (Path(path) / "meta.json").is_file()


def _parse_open_tabs(raw) -> list[OpenTab] | None:
    """Lenient reader: a bare string is a path, junk entries are skipped, blanks are dropped.

    None means "never saved" (key absent or not a list) — the caller falls back to the
    single-`last_project` behaviour of older versions.
    """
    if not isinstance(raw, list):
        return None
    tabs = []
    for entry in raw:
        if isinstance(entry, str):
            path, step = entry, 0
        elif isinstance(entry, dict):
            path, step = entry.get("path", ""), entry.get("step", 0)
        else:
            continue
        if not isinstance(path, str) or not path:
            continue
        tabs.append(OpenTab(path, step if isinstance(step, int) and step >= 0 else 0))
    return tabs


class AppState:
    def __init__(self, state_dir: Path = DEFAULT_STATE_DIR):
        self.path = Path(state_dir) / STATE_FILE
        self.last_project: str = ""
        self.recent: list[str] = []  # project paths, most recent first
        # Outer workspace tabs open at last save, in display order. None = never saved.
        self.open_tabs: list[OpenTab] | None = None
        self.current_tab: int = 0
        self._load()

    def _load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        self.last_project = str(data.get("last_project", ""))
        recent = data.get("recent", [])
        if isinstance(recent, list):
            self.recent = [str(p) for p in recent][:MAX_RECENT]
        self.open_tabs = _parse_open_tabs(data.get("open_tabs"))
        current = data.get("current_tab", 0)
        self.current_tab = current if isinstance(current, int) and current >= 0 else 0

    def save(self) -> None:
        """Write the whole file atomically — it is rewritten on every tab change now, and a
        torn write would make `_load` drop all state."""
        data: dict = {"last_project": self.last_project, "recent": self.recent}
        if self.open_tabs is not None:
            data["open_tabs"] = [{"path": t.path, "step": t.step} for t in self.open_tabs]
            data["current_tab"] = self.current_tab
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    def set_open_tabs(self, tabs: list[OpenTab], current: int) -> None:
        """Record the open tabs (blanks dropped by the caller); no write if nothing changed."""
        tabs = [t for t in tabs if t.path]
        current = max(0, min(current, len(tabs) - 1)) if tabs else 0
        if tabs == self.open_tabs and current == self.current_tab:
            return
        self.open_tabs = tabs
        self.current_tab = current
        self.save()

    def restorable_tabs(self) -> tuple[list[OpenTab], int] | None:
        """The saved tabs that can be reopened, and which one to select.

        None if tabs were never saved. Duplicate paths keep their first occurrence (one
        project may be open in one workspace only); vanished projects are dropped. The
        selected tab follows its entry, or the nearest surviving one before it.
        """
        if self.open_tabs is None:
            return None
        kept: list[OpenTab] = []
        seen: set[str] = set()
        current = 0
        for i, tab in enumerate(self.open_tabs):
            if tab.path in seen or not _is_project(tab.path):
                continue
            seen.add(tab.path)
            if i <= self.current_tab:
                current = len(kept)
            kept.append(tab)
        return kept, current

    def touch_project(self, project_path: str) -> None:
        """Record `project_path` as the most recently used project."""
        if not project_path:
            return
        self.last_project = project_path
        self.recent = [project_path] + [p for p in self.recent if p != project_path]
        self.recent = self.recent[:MAX_RECENT]
        self.save()

    def valid_last_project(self) -> str:
        """The last project path if its folder still exists, else ""."""
        if _is_project(self.last_project):
            return self.last_project
        return ""
