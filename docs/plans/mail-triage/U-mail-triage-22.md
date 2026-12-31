---
intent: INT-001
feature: mail-triage
---

# U-mail-triage-22: The agent starts again after a failure

- Layer: infra
- Component: mail-triage
- Contract: the compose service `mail-triage` restarts after a non-zero exit; `up` waits at most 300 seconds (ADR-0064).
- Files: `agents/mail-triage/compose.yaml`, `scripts/local-stack.mjs`
- Depends on: U-18
- Parallel: yes
- Guardrails: guardrail-compose, guardrail-pytest
- Criteria:
  1. Given the compose files, When they are read, Then the agent restarts on failure and the one-shot jobs do not (happy).
  2. Given a stack that does not become healthy, When `up` waits, Then the wait has a maximum of 300 seconds (error).
