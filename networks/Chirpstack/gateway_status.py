"""
Detect ChirpStack gateway status changes (offline / back online).

Usage:
    CHIRPSTACK_API_TOKEN=<admin_api_key> python gateway_status.py <server> <state_file> [offline_after_minutes]

    CHIRPSTACK_API_TOKEN   environment variable holding a ChirpStack *admin* API key (needed to
                           list gateways of all tenants). Passed through the environment rather
                           than as an argument so it does not appear in process lists or in the
                           NiFi FlowFile attributes / provenance.
    server                 ChirpStack gRPC API address, e.g. "chirpstack:8080"
    state_file             JSON file keeping the last known state of each gateway
    offline_after_minutes  a gateway not seen for longer than this is offline (default: 15)

Each run lists all gateways, compares them with the state file and rewrites it.
stdout contains a plain-text email body when something changed, and nothing otherwise,
so the caller (NiFi) only has to send stdout when it is not empty.

ChirpStack API errors are reported once ("cannot reach ChirpStack"), then once again when
the API is reachable again. Unexpected errors exit with a non-zero status.
"""

import json
import os
import sys
from datetime import datetime, timedelta, timezone

import grpc
from chirpstack_api import api

PAGE_SIZE = 100
GRPC_TIMEOUT_SECONDS = 30
DEFAULT_OFFLINE_AFTER_MINUTES = 15


def list_tenant_names(channel, auth_token):
    client = api.TenantServiceStub(channel)
    names = {}
    offset = 0
    while True:
        req = api.ListTenantsRequest(limit=PAGE_SIZE, offset=offset)
        resp = client.List(req, metadata=auth_token, timeout=GRPC_TIMEOUT_SECONDS)
        for tenant in resp.result:
            names[tenant.id] = tenant.name
        offset += len(resp.result)
        if not resp.result or offset >= resp.total_count:
            return names


def list_gateways(channel, auth_token):
    # No tenant_id: lists the gateways of all tenants (requires an admin API key)
    client = api.GatewayServiceStub(channel)
    gateways = []
    offset = 0
    while True:
        req = api.ListGatewaysRequest(limit=PAGE_SIZE, offset=offset)
        resp = client.List(req, metadata=auth_token, timeout=GRPC_TIMEOUT_SECONDS)
        gateways.extend(resp.result)
        offset += len(resp.result)
        if not resp.result or offset >= resp.total_count:
            return gateways


def fetch_gateways(server, api_token):
    """Return {gateway_id: {"name", "tenant", "last_seen"}} for gateways seen at least once."""
    auth_token = [("authorization", "Bearer %s" % api_token)]
    with grpc.insecure_channel(server) as channel:
        tenant_names = list_tenant_names(channel, auth_token)
        gateways = list_gateways(channel, auth_token)

    result = {}
    for gateway in gateways:
        # Never seen gateways (provisioned but not installed yet) are not monitored
        if not gateway.HasField("last_seen_at"):
            continue
        last_seen = datetime.fromtimestamp(gateway.last_seen_at.seconds, tz=timezone.utc)
        result[gateway.gateway_id] = {
            "name": gateway.name,
            "tenant": tenant_names.get(gateway.tenant_id, gateway.tenant_id),
            "last_seen": last_seen,
        }
    return result


def load_state(state_file):
    if not os.path.exists(state_file):
        return {"api_reachable": True, "gateways": {}}
    with open(state_file, "r", encoding="utf-8") as file:
        state = json.load(file)
    state.setdefault("api_reachable", True)
    state.setdefault("gateways", {})
    return state


def save_state(state_file, state):
    # Write to a temporary file then rename, so the state file is never half written
    tmp_file = state_file + ".tmp"
    with open(tmp_file, "w", encoding="utf-8") as file:
        json.dump(state, file, indent=2, ensure_ascii=False)
    os.replace(tmp_file, state_file)


def format_time(value):
    return value.strftime("%Y-%m-%d %H:%M UTC")


def format_duration(delta):
    # Clamped at 0: a small clock skew between this host and ChirpStack can give a negative delta
    minutes = max(int(delta.total_seconds() // 60), 0)
    if minutes == 0:
        return "less than 1 min"
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 48:
        return f"{hours} h {minutes:02d} min"
    days, hours = divmod(hours, 24)
    return f"{days} d {hours} h"


def gateway_line(gateway_id, gateway, now):
    return (
        f"  - [{gateway['tenant']}] {gateway['name']} ({gateway_id})"
        f" - last seen {format_time(gateway['last_seen'])}"
        f" ({format_duration(now - gateway['last_seen'])} ago)"
    )


def compute_changes(state, gateways, now, offline_after):
    """Update state in place and return (went_offline, back_online) lists of email lines."""
    went_offline = []
    back_online = []
    new_gateways = {}

    for gateway_id, gateway in sorted(
        gateways.items(), key=lambda item: (item[1]["tenant"], item[1]["name"])
    ):
        online = now - gateway["last_seen"] <= offline_after
        # Unknown gateways (first run, newly added) are considered previously online,
        # so only gateways that are already offline produce an alert
        previous_online = state["gateways"].get(gateway_id, {}).get("online", True)

        if previous_online and not online:
            went_offline.append(gateway_line(gateway_id, gateway, now))
        elif not previous_online and online:
            back_online.append(gateway_line(gateway_id, gateway, now))

        new_gateways[gateway_id] = {
            "name": gateway["name"],
            "tenant": gateway["tenant"],
            "online": online,
            "last_seen": gateway["last_seen"].isoformat(),
        }

    # Gateways deleted from ChirpStack are dropped from the state
    state["gateways"] = new_gateways
    return went_offline, back_online


def build_email(now, offline_after_minutes, went_offline, back_online, api_recovered):
    lines = [f"ChirpStack gateway status changes - {format_time(now)}", ""]
    if api_recovered:
        lines += ["The ChirpStack API is reachable again.", ""]
    if went_offline:
        lines += [
            f"OFFLINE - not seen for more than {offline_after_minutes} min ({len(went_offline)})",
            *went_offline,
            "",
        ]
    if back_online:
        lines += [f"BACK ONLINE ({len(back_online)})", *back_online, ""]
    return "\n".join(lines)


def main():
    if len(sys.argv) not in (3, 4):
        sys.exit(
            "Usage: CHIRPSTACK_API_TOKEN=<admin_api_key> "
            "gateway_status.py <server> <state_file> [offline_after_minutes]"
        )
    api_token = os.environ.get("CHIRPSTACK_API_TOKEN")
    if not api_token:
        sys.exit("Missing CHIRPSTACK_API_TOKEN environment variable")
    server = sys.argv[1]
    state_file = sys.argv[2]
    offline_after_minutes = (
        int(sys.argv[3]) if len(sys.argv) == 4 else DEFAULT_OFFLINE_AFTER_MINUTES
    )

    now = datetime.now(timezone.utc).replace(microsecond=0)
    state = load_state(state_file)

    try:
        gateways = fetch_gateways(server, api_token)
    except grpc.RpcError as e:
        # Alert only once per outage of the API, not on every run
        if state["api_reachable"]:
            print(
                f"ChirpStack gateway monitoring - {format_time(now)}\n\n"
                f"The ChirpStack API cannot be reached, gateway status is unknown "
                f"until it is reachable again.\n\n"
                f"Server: {server}\n"
                f"Error: {e.code().name} - {e.details()}"
            )
            state["api_reachable"] = False
            state["updated_at"] = now.isoformat()
            save_state(state_file, state)
        return

    api_recovered = not state["api_reachable"]
    went_offline, back_online = compute_changes(
        state, gateways, now, timedelta(minutes=offline_after_minutes)
    )
    state["api_reachable"] = True
    state["updated_at"] = now.isoformat()
    save_state(state_file, state)

    if went_offline or back_online or api_recovered:
        print(
            build_email(now, offline_after_minutes, went_offline, back_online, api_recovered)
        )


if __name__ == "__main__":
    main()
