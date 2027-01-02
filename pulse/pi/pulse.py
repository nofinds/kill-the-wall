#!/usr/bin/env python3
"""Pi local monitor for the mihomo HKG strategy group.

Reads GET /group/HKG on the local controller. Does not call /delay.
HKG is Down only after alive is false for 3 consecutive checks.
Controller failures are reported separately and are not treated as HKG Down.
Webhook is sent only when entering Down, recovering, or when the controller
itself stays unavailable. Notification uses a direct connection.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_CONTROLLER = "http://127.0.0.1:9090"
DEFAULT_STATE = "/var/lib/pulse/state.json"
DEFAULT_THRESHOLD = 3
GROUP = "HKG"


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def load_state(path: Path) -> dict:
    if not path.exists():
        return {
            "consecutive_down": 0,
            "alerted_down": False,
            "consecutive_controller_fail": 0,
            "alerted_controller": False,
        }
    with path.open(encoding="utf-8") as fh:
        data = json.load(fh)
    return {
        "consecutive_down": int(data.get("consecutive_down", 0)),
        "alerted_down": bool(data.get("alerted_down", False)),
        "consecutive_controller_fail": int(data.get("consecutive_controller_fail", 0)),
        "alerted_controller": bool(data.get("alerted_controller", False)),
    }


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    tmp.replace(path)


def direct_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def read_hkg(controller: str, secret: str, timeout: float) -> dict:
    url = controller.rstrip("/") + "/group/" + GROUP
    req = urllib.request.Request(
        url,
        headers={"Authorization": "Bearer " + secret},
        method="GET",
    )
    with direct_opener().open(req, timeout=timeout) as resp:
        body = resp.read()
        status = resp.status
    if status != 200:
        raise RuntimeError(f"controller HTTP {status}")
    data = json.loads(body.decode("utf-8"))
    if data.get("name") != GROUP:
        raise RuntimeError("controller response is not the HKG group")
    if "alive" not in data:
        raise RuntimeError("controller response has no alive field")
    return data


def post_webhook(url: str, token: str, payload: dict, timeout: float) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json", "User-Agent": "pulse"}
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with direct_opener().open(req, timeout=timeout) as resp:
        if resp.status < 200 or resp.status >= 300:
            raise RuntimeError(f"webhook HTTP {resp.status}")


def event_payload(event: str, detail: dict) -> dict:
    payload = {
        "source": "pi",
        "group": GROUP,
        "event": event,
        "checked_at": now_iso(),
    }
    payload.update(detail)
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description="Check mihomo HKG group status on this Pi.")
    parser.add_argument("--dry-run", action="store_true", help="Print the decision and do not POST.")
    parser.add_argument("--state", default=os.environ.get("PULSE_STATE", DEFAULT_STATE))
    parser.add_argument("--threshold", type=int, default=int(os.environ.get("PULSE_THRESHOLD", DEFAULT_THRESHOLD)))
    args = parser.parse_args()

    controller = os.environ.get("MIHOMO_CONTROLLER", DEFAULT_CONTROLLER)
    secret = os.environ.get("MIHOMO_SECRET", "")
    webhook_url = os.environ.get("PULSE_WEBHOOK_URL", "")
    webhook_token = os.environ.get("PULSE_WEBHOOK_SECRET", "")
    timeout = float(os.environ.get("PULSE_TIMEOUT", "5"))
    state_path = Path(args.state)
    threshold = max(1, args.threshold)

    if not secret:
        print("MIHOMO_SECRET is not set", file=sys.stderr)
        return 2

    state = load_state(state_path)
    pending: list[dict] = []

    try:
        group = read_hkg(controller, secret, timeout)
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, RuntimeError, json.JSONDecodeError, OSError) as exc:
        state["consecutive_controller_fail"] += 1
        # A failed read does not say whether HKG itself is down.
        if (
            state["consecutive_controller_fail"] >= threshold
            and not state["alerted_controller"]
        ):
            pending.append(
                event_payload(
                    "controller_unavailable",
                    {
                        "consecutive": state["consecutive_controller_fail"],
                        "error": type(exc).__name__,
                    },
                )
            )
        decision = {
            "result": "controller_unavailable",
            "consecutive_controller_fail": state["consecutive_controller_fail"],
            "error": type(exc).__name__,
        }
    else:
        if state["alerted_controller"]:
            pending.append(
                event_payload(
                    "controller_recovered",
                    {"alive": bool(group.get("alive")), "now": group.get("now")},
                )
            )
        state["consecutive_controller_fail"] = 0
        state["alerted_controller"] = False

        alive = bool(group.get("alive"))
        if alive:
            if state["alerted_down"]:
                pending.append(
                    event_payload(
                        "recovered",
                        {
                            "alive": True,
                            "now": group.get("now"),
                            "type": group.get("type"),
                        },
                    )
                )
            state["consecutive_down"] = 0
            state["alerted_down"] = False
            decision = {
                "result": "up",
                "alive": True,
                "now": group.get("now"),
                "type": group.get("type"),
            }
        else:
            state["consecutive_down"] += 1
            if state["consecutive_down"] >= threshold and not state["alerted_down"]:
                pending.append(
                    event_payload(
                        "down",
                        {
                            "alive": False,
                            "now": group.get("now"),
                            "type": group.get("type"),
                            "consecutive": state["consecutive_down"],
                        },
                    )
                )
            decision = {
                "result": "down_pending" if not state["alerted_down"] else "down",
                "alive": False,
                "now": group.get("now"),
                "type": group.get("type"),
                "consecutive_down": state["consecutive_down"],
            }

    sent = []
    failed = []
    for payload in pending:
        if args.dry_run or not webhook_url:
            sent.append({"event": payload["event"], "delivery": "not_sent"})
            continue
        try:
            post_webhook(webhook_url, webhook_token, payload, timeout)
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, RuntimeError, OSError) as exc:
            failed.append({"event": payload["event"], "error": type(exc).__name__})
            continue
        sent.append({"event": payload["event"], "delivery": "sent"})
        if payload["event"] == "down":
            state["alerted_down"] = True
        elif payload["event"] == "recovered":
            state["alerted_down"] = False
        elif payload["event"] == "controller_unavailable":
            state["alerted_controller"] = True
        elif payload["event"] == "controller_recovered":
            state["alerted_controller"] = False

    # Dry-run and missing webhook must not mark an alert as delivered.
    if args.dry_run or not webhook_url:
        # Keep alert flags unchanged for events that were not sent, except
        # recovery flags already computed above only when a send succeeds.
        # Reload delivered flags from disk so a dry run cannot swallow a later real alert.
        previous = load_state(state_path)
        if any(item["event"] == "down" for item in pending):
            state["alerted_down"] = previous["alerted_down"]
        if any(item["event"] == "recovered" for item in pending):
            state["alerted_down"] = previous["alerted_down"]
        if any(item["event"] == "controller_unavailable" for item in pending):
            state["alerted_controller"] = previous["alerted_controller"]
        if any(item["event"] == "controller_recovered" for item in pending):
            state["alerted_controller"] = previous["alerted_controller"]

    if failed:
        previous = load_state(state_path)
        for item in failed:
            if item["event"] in ("down", "recovered"):
                state["alerted_down"] = previous["alerted_down"]
            if item["event"] in ("controller_unavailable", "controller_recovered"):
                state["alerted_controller"] = previous["alerted_controller"]

    save_state(state_path, state)
    decision["events"] = sent + failed
    decision["dry_run"] = bool(args.dry_run or not webhook_url)
    print(json.dumps(decision, ensure_ascii=False))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
