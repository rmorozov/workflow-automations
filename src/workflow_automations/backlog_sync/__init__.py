"""backlog-sync: requirements as code, synced with ADO.

See docs/specs/backlog-sync.md. This first slice (BS-001) validates item trees
offline; it reads no ADO data and writes nothing.
"""

from workflow_automations.backlog_sync.cli import main

__all__ = ["main"]
