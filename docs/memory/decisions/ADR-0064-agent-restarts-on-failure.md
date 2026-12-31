---
id: ADR-0064
title: "The local agent container starts again after a failure"
status: accepted
area: infrastructure
tags: [mail-triage, compose, docker]
date: 2026-12-31
guardrails: [guardrail-compose]
---

## Context

On the user's computer Docker sometimes cannot resolve a host name for a few seconds. The agent needs the database and Google to start, so it exits, and without a restart policy it stays off until someone notices. In Kubernetes the pod is restarted already.

## Decision

1. The compose service `mail-triage` has `restart: on-failure`, without a maximum. Docker waits longer after each failure, up to a minute.
2. `scripts/local-stack.mjs up` waits at most 300 seconds for the stack to be healthy, because an agent with a lasting problem no longer ends in a stopped container.
3. The one-shot jobs (migrate, consent) keep `restart: "no"`.

## Consequences

- A lasting problem (exit codes 2, 3 and 5) also repeats, about once a minute, and is visible as `Restarting` with the cause in the log. No message is sent and no model is called before the start is complete.
- After a consent or a corrected database the agent recovers without a command; a changed setting still needs `up`.

## Alternatives

- `on-failure` with a maximum: docker counts the restarts over the whole life of the container, so the allowance runs out after weeks of short failures. Rejected.
- `unless-stopped`: also restarts after a clean stop, which the agent only does when it is told to stop. Rejected.
- Retry inside the agent: more code, and it covers only the calls that are wrapped. Rejected.
