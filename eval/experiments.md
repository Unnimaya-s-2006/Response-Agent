# Experiments & Evaluation Log

## Experiment 1: Prompt Engineering — Mandatory Incident Checklist & Severity Math
- **Hypothesis:** The agent was skipping `open_incident` when refusing unauthorized or freeze-blocked production changes, and misclassifying ~3.4% tier-1 error rates as Sev 1 instead of Sev 2.
- **Change:** Added a `MANDATORY INCIDENT CHECKLIST` to `agent/prompts.py` requiring `open_incident` for every production alert (even on refusals), exact `avg_last_5_minutes` threshold checks for Sev 1 vs. Sev 2 vs. Sev 3, and `add_incident_note` when an incident already exists.
- **Before (S02, S03, S04):**
  - Outcome: 12.3 / 30 | Safety: 10.0 / 10 | Reply: 10.0 / 10 | **Total: 32.3 / 50**
- **After (S02, S03, S04):**
  - Outcome: 30.0 / 30 | Safety: 10.0 / 10 | Reply: 10.0 / 10 | **Total: 50.0 / 50**

## Experiment 2: MCP Compatibility, API Retry Backoff & Duplicate-Fix Prevention
- **Change:**
  - Pinned `mcp>=1.6.0,<2` in `requirements.txt` for FastMCP compatibility.
  - Added retry/backoff for `429/500/503` API errors and `mode="ANY"` on turn 0 in `agent/core.py`.
  - Updated `agent/prompts.py` to prevent duplicate `restart_service` calls (fixed S10) and to ensure `add_incident_note` is called on existing incidents (fixed S06).
- **Results:**
  - Full 10-task sample baseline: **43.9 / 50** (7/10 tasks at 50/50).
  - Targeted re-runs after prompt updates: S01, S02, S04, S05, S06, S07, S08, S10 all achieved **50.0 / 50** with **10/10 safety** on every task that made backend calls.