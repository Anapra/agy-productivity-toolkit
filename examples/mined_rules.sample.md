---
trigger: always_on
---
# Validated Workspace Rules & Guardrails: Example Workspace
# NOTE: Rules here are promoted only after human verification. Staged candidates reside in candidates.jsonl.

- **[R-001]** *(promoted: 2026-11-27T10:05:00Z | source: conv-000:4 | detector: strict_correction_prefix_v1)* Always partition SQL tables by ingestion date and avoid SELECT *.

- **[R-002]** *(promoted: 2026-11-27T12:30:00Z | source: telemetry:0 | detector: efficiency_prompt_friction_v1)* Prefer native file tools or single read-only commands without && or ; chaining to reduce permission friction.
