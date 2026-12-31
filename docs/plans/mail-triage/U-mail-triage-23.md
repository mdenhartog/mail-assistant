---
intent: INT-001
feature: mail-triage
---

# U-mail-triage-23: The check script starts Python tools as modules

- Layer: tooling
- Component: mail-triage (tests), scripts
- Contract: `scripts/check.mjs` starts pyright, bandit and pytest with `python -m`, so a Windows policy that blocks unsigned launchers does not stop the local checks.
- Files: `scripts/check.mjs`
- Depends on: -
- Parallel: yes
- Guardrails: guardrail-pytest
- Criteria:
  1. Given a Python component, When the full check is planned, Then pyright, bandit and pytest start as Python modules (happy).
  2. Given a changed Python file, When the unit check is planned, Then the same holds (happy).
