"""cycle-time: split work-item cycle time into spans and export Perfetto traces.

See docs/specs/cycle-time.md. The reports are stdlib-only and offline; they read
normalized input files. Only ``land`` uses the network.
"""

from workflow_automations.cycle_time.cli import main

__all__ = ["main"]
