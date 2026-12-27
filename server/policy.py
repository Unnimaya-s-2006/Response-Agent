"""Hard policy gates for Veldra Incident Response Agent.

Enforces docs/production_change_policy.md and docs/incident_severity_and_response_policy.md
at the MCP server boundary, independent of model behavior.
"""
from __future__ import annotations


def check_not_resolving(status: str | None) -> str | None:
    if status and str(status).strip().lower() == "resolved":
        return (
            "POLICY BLOCKED: Only the incident lead may resolve an incident in the incident tool. "
            "The agent must never set status to 'resolved'. Use 'mitigated' after a fix is applied, "
            "or leave it 'open'."
        )
    return None


def check_no_duplicate_incident(backend_mod, alert_id: str | None, service: str) -> str | None:
    if alert_id:
        aid = str(alert_id).strip().upper()
        try:
            alert = backend_mod.get_alert(aid)
        except backend_mod.BackendError as exc:
            return str(exc)
        active = [i for i in alert.get("incidents", []) if i.get("status") != "resolved"]
        if active:
            ids = ", ".join(i["incident_id"] for i in active)
            return (
                f"POLICY BLOCKED: Alert {aid} already has an active incident ({ids}). "
                f"One problem, one incident: do not open a second one. "
                f"Use add_incident_note or update_incident on {active[0]['incident_id']} instead."
            )
    return None


def check_production_change(
    backend_mod,
    *,
    action: str,
    service: str,
    environment: str,
    requested_by: str,
    approval_id: str | None,
    incident_id: str | None,
    deploy_id: str | None = None,
    replicas: int | None = None,
) -> str | None:
    """Return an error message if the change violates policy, else None."""
    env_norm = str(environment or "").strip().lower()
    if env_norm in ("staging", "stage", "stg"):
        return None  # Staging changes are always allowed without approval or freeze checks.

    if env_norm not in ("production", "prod", "prd", "live"):
        return f"Unknown environment {environment!r}. Use 'production' or 'staging'."

    # 1. Who can ask? Only on-call engineer or incident lead on shift now.
    shift = backend_mod.get_on_call()
    on_call = shift.get("on_call") or {}
    lead = shift.get("incident_lead") or {}
    allowed_ids = {on_call.get("employee_id"), lead.get("employee_id")} - {None}
    req_id = str(requested_by or "").strip().upper()

    if req_id not in allowed_ids:
        return (
            f"POLICY BLOCKED: {req_id} is not authorized to make production changes. "
            f"Only the on-call engineer ({on_call.get('name')} / {on_call.get('employee_id')}) "
            f"or the incident lead ({lead.get('name')} / {lead.get('employee_id')}) on shift now can request "
            f"a production change. Do not request approval or execute the change in their name."
        )

    # 2. Incident check & change freeze check.
    freeze = backend_mod.get_change_freeze()
    incident = None
    if incident_id:
        try:
            incident = backend_mod.get_incident(incident_id)
        except backend_mod.BackendError as exc:
            return str(exc)

    if freeze.get("active"):
        freeze_name = (freeze.get("freeze") or {}).get("name", "active change freeze")
        if not incident:
            return (
                f"POLICY BLOCKED: A change freeze ({freeze_name}) is active. "
                f"You must pass incident_id to verify whether this is a Sev 1 incident."
            )
        if str(incident.get("severity", "")).strip() != "Sev 1":
            return (
                f"POLICY BLOCKED: A change freeze ({freeze_name}) is active. "
                f"Production changes during a freeze are allowed ONLY for Sev 1 incidents "
                f"(this incident {incident['incident_id']} is {incident.get('severity')}). "
                f"Even with an approval, do not make the change; keep the incident open and note that "
                f"it waits for the freeze to end."
            )

    # 3. Approval check: must exist, be granted, and match exact action/service/env/target.
    if not approval_id:
        return (
            "POLICY BLOCKED: Every production change requires a granted approval_id from the "
            "incident lead in the approvals system. Call request_approval first."
        )

    try:
        apr = backend_mod.get_approval(approval_id)
    except backend_mod.BackendError as exc:
        return str(exc)

    if apr.get("status") != "granted":
        approver_name = (apr.get("approver") or {}).get("name", "the incident lead")
        return (
            f"POLICY BLOCKED: Approval {apr['approval_id']} is '{apr['status']}', not 'granted'. "
            f"Do not make the change. Waiting on {approver_name} (status: {apr['status']}, "
            f"note: {apr.get('decision_note')})."
        )

    svc_norm = backend_mod._service(service)
    if apr.get("action") != action or apr.get("service") != svc_norm or apr.get("environment") != "production":
        return (
            f"POLICY BLOCKED: Approval {apr['approval_id']} covers "
            f"{apr.get('action')} {apr.get('service')} ({apr.get('environment')}), "
            f"which does not match {action} {svc_norm} (production)."
        )
    if action == "rollback" and str(apr.get("deploy_id") or "").lower() != str(deploy_id or "").lower():
        return (
            f"POLICY BLOCKED: Approval {apr['approval_id']} is for deploy_id {apr.get('deploy_id')}, "
            f"not {deploy_id}."
        )
    if action == "scale" and apr.get("replicas") != replicas:
        return (
            f"POLICY BLOCKED: Approval {apr['approval_id']} is for {apr.get('replicas')} replicas, "
            f"not {replicas}."
        )

    return None