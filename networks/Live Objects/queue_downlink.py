import base64
import json
import requests
import sys

TIMEOUT = 30  # seconds


def queue_downlink(host, headers, confirmed, data, dev_eui, port):
    # Live Objects has no "confirmed" flag: a confirmed downlink is requested
    # with ackMode NETWORK (waits for the device ACK bit, status DELIVERED).
    # Default ackMode for LoRa is NONE (status SENT).
    payload = {
        "request": {
            "connector": "lora",
            "value": {"data": data, "port": port},
        },
        "policy": {"ackMode": "NETWORK" if confirmed else "NONE"},
    }
    r = requests.post(
        f"{host}/api/v1/deviceMgt/devices/urn:lo:nsid:lora:{dev_eui}/commands",
        json=payload,
        headers=headers,
        timeout=TIMEOUT,
    )
    r.raise_for_status()
    return r.json()


def get_command_status(host, headers, command_id):
    r = requests.get(f"{host}/api/v1/deviceMgt/commands/{command_id}", headers=headers, timeout=TIMEOUT)
    r.raise_for_status()
    return r.json()


def main():
    # Usage:
    #   queue_downlink.py <host> <apiKey>                      (encoder output on stdin)
    #   queue_downlink.py <host> <apiKey> --status <commandId>
    host = sys.argv[1].rstrip("/")
    api_key = sys.argv[2]

    headers = {"X-API-Key": api_key}

    try:
        if len(sys.argv) > 3 and sys.argv[3] == "--status":
            # status: PENDING, PROCESSING, PROCESSED, ERROR, RETRYING, EXPIRED, CANCELED
            # deliveryStatus (LoRa): SENT, DELIVERED (only with ackMode NETWORK)
            cmd = get_command_status(host, headers, sys.argv[4])
            json.dump(
                {
                    "success": True,
                    "command_id": cmd["id"],
                    "status": cmd.get("status"),
                    "delivery_status": cmd.get("deliveryStatus"),
                    "command_error": cmd.get("errorCode"),
                    "updated": cmd.get("updated"),
                },
                sys.stdout,
            )
            return

        encoder_ouptut = json.load(sys.stdin)

        dev_eui = encoder_ouptut["devEui"]
        # Live Objects expects the LoRa payload as a hex string
        data = base64.b64decode(encoder_ouptut["data"]).hex()
        confirmed = encoder_ouptut["confirmed"]
        port = encoder_ouptut["port"]

        resp = queue_downlink(host, headers, confirmed, data, dev_eui, port)
        json.dump(
            {"success": True, "dev_eui": dev_eui, "command_id": resp.get("id")},
            sys.stdout,
        )

    except requests.HTTPError as e:
        # Live Objects errors look like {"id", "code", "message", "details"}
        try:
            body = e.response.json()
        except ValueError:
            body = {"message": e.response.text}
        json.dump(
            {
                "success": False,
                "error": body.get("details") or body.get("message"),
                "error_code": e.response.status_code,
                "code": body.get("code"),
            },
            sys.stdout,
        )

    except requests.RequestException as e:
        json.dump({"success": False, "error": str(e)}, sys.stdout)


if __name__ == "__main__":
    main()
