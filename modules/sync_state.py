"""
Remembers what each title returned, so unchanged titles are not fetched again.

A record is trusted only while the MediUX change feed covers every day since the
last completed run.
"""

import json
import logging
import os
from datetime import UTC, date, datetime, timedelta
from typing import Any

from modules.file_manager import _atomic_write_text
from modules.mediux_api import MediuxClient

logger = logging.getLogger(__name__)

# The feed keeps today and this many days before it.
FEED_DAYS = 13
# How long "MediUX has no such title" is believed.
UNKNOWN_TITLE_DAYS = 7
# The feed can be an hour behind, so a run vouches only for slightly earlier.
FEED_LAG = timedelta(hours=2)


class SyncState:
    """Per-title records for one run.

    Only titles confirmed during this run are saved: a record that was not
    checked against the feed must not inherit the new sync date.
    """

    def __init__(self, path: str | None, now: datetime | None = None) -> None:
        """
        Args:
            path: State file, or None to neither read nor write.
            now: Start of the run, timezone aware.
        """
        now = now or datetime.now(UTC)
        self.path = path
        self.today: date = now.astimezone(UTC).date()
        self._stamp: date = (now - FEED_LAG).astimezone(UTC).date()
        self._known: dict[str, dict[str, Any]] = {}
        self._trusted = False
        self._changed: set[str] = set()
        self._next: dict[str, dict[str, Any]] = {}

    def load(self, client: MediuxClient, process_all: bool) -> None:
        """Read the state file and the feed days since it was written."""
        if not self.path or not os.path.exists(self.path):
            return
        try:
            with open(self.path, encoding="utf-8") as handle:
                data = json.load(handle)
            synced = date.fromisoformat(data["synced"])
            known = dict(data["titles"])
            for record in known.values():
                date.fromisoformat(record["checked"])
                if not {"found", "ids", "key"} <= record.keys():
                    raise ValueError("incomplete record")
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            logger.warning(f"Ignoring unreadable sync state {self.path}: {e}")
            return

        self._known = known
        if process_all:
            return
        if not 0 <= (self.today - synced).days <= FEED_DAYS:
            logger.info(f"Last sync was {synced}; checking every title again")
            return
        changed = client.changed_ids(synced, self.today)
        if changed is None:
            logger.warning("Change feed incomplete; checking every title again")
            return
        self._changed = changed
        self._trusted = True

    def known_key(self, title: str) -> str | None:
        """YAML key the title was last written under."""
        return self._known.get(title, {}).get("key")

    def should_skip(self, title: str, present: list[bool]) -> bool:
        """Whether nothing can have changed for this title.

        Args:
            title: "movie:<tmdb id>" or "tv:<tmdb id>".
            present: For each library holding the title, whether its YAML
                already has an entry.
        """
        record = self._known.get(title) if self._trusted else None
        if record is None or not present:
            return False
        if any(in_yaml != record["found"] for in_yaml in present):
            return False
        if record["ids"]:
            if self._changed.intersection(record["ids"]):
                return False
        else:
            age = self.today - date.fromisoformat(record["checked"])
            if age.days >= UNKNOWN_TITLE_DAYS:
                return False
        self._next[title] = record
        return True

    def remember(self, title: str, *, found: bool, ids: list[str], key: str) -> None:
        """Record the result of fetching a title."""
        self._next[title] = {
            "found": found,
            "ids": ids,
            "checked": self.today.isoformat(),
            "key": key,
        }

    def save(self) -> None:
        """Persist. Call only after a complete run whose YAML was written."""
        if not self.path:
            return
        _atomic_write_text(
            self.path,
            json.dumps({"synced": self._stamp.isoformat(), "titles": self._next}),
        )
