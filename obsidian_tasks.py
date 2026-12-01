"""Create one follow-up task per Kia release through the existing task core."""

import calendar
import hashlib
import json
import os
from pathlib import Path
import socket
import tempfile
from datetime import date, datetime
from zoneinfo import ZoneInfo


def persist_state(filename, state):
    """Replace the state atomically, including pending task requests."""
    path = Path(filename)
    descriptor, temporary = tempfile.mkstemp(prefix=".kia-state-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(state, stream, indent=2, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def one_month_later(day):
    """Same day next calendar month, clamped to that month's last day."""
    year, month = day.year + day.month // 12, day.month % 12 + 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def _request(info, detected_on):
    year, month = info["post_date_tuple"]
    date(year, month, 1)  # Reject invalid release dates before creating a task.
    version = f"{year:04d}.{month:02d}"
    identity = hashlib.sha256(f"{info['vin']}:{version}".encode()).hexdigest()[:32]
    vehicle = info["vehicle_name"]
    planned = one_month_later(detected_on).isoformat()
    return {
        "op": "tasks",
        "action": "save_to_obsidian",
        "request_id": f"kia-update:{identity}",
        "args": {
            "entry_type": "task",
            "title": f"Kia {vehicle} Software-Update {month:02d}.{year:04d} prüfen / installieren",
            "content": (
                f"Neues Update am {detected_on.isoformat()} erkannt; einen Monat später "
                "Installation im Fahrzeug prüfen und gegebenenfalls per OTA oder Kia Navigation Updater installieren. "
                f"[Offizielle Kia Update-Mitteilung]({info['notice_url']}) · "
                "[[04_Projects/15_Kia_Map_Update_Check|Kia Map Update Check]]"
            ),
            "tags": ["kia", "update", "auto"],
            "planned_date": planned,
            "status": "next",
            "project": "15_Kia_Map_Update_Check.md",
            "source": "kia_update_check",
        },
    }


def _rpc(request, socket_path):
    data = json.dumps(request, ensure_ascii=False).encode("utf-8") + b"\n"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stream:
        stream.settimeout(180)
        stream.connect(str(socket_path))
        stream.sendall(data)
        with stream.makefile("rb") as reader:
            response = reader.readline(8 * 1024 * 1024 + 2)
    if not response.endswith(b"\n") or len(response) > 8 * 1024 * 1024 + 1:
        raise RuntimeError("Ungültige Antwort vom Aufgabendienst")
    return json.loads(response)


def ensure_update_task(state, info, socket_path, state_file, detected_on=None):
    """Persist before sending; retry the identical request until Git is synced.

    The task core remembers the request ID even after completion or archiving.
    Telegram delivery and task creation are independent.
    """
    if not socket_path:
        return None
    today = detected_on or datetime.now(ZoneInfo("Europe/Berlin")).date()
    request = _request(info, today)
    records = state.setdefault("obsidian_tasks", {})
    identity = request["request_id"]
    if identity not in records:
        records[identity] = {"request": request, "synced": False}
        persist_state(state_file, state)
    record = records[identity]
    if record.get("synced"):
        return record
    # Keep the original date and payload across later retries, including a
    # timeout after the server has already created the task.
    response = _rpc(record["request"], socket_path)
    if not isinstance(response, dict) or response.get("ok") is not True:
        raise RuntimeError("Aufgabendienst hat die Kia-Aufgabe nicht bestätigt")
    result = response.get("result")
    if not isinstance(result, dict) or result.get("status") != "success":
        raise RuntimeError("Kia-Aufgabe konnte nicht angelegt werden")
    record["task_hash"] = result.get("task_hash")
    record["synced"] = response.get("synced") is True
    persist_state(state_file, state)
    if not record["synced"]:
        raise RuntimeError("Kia-Aufgabe angelegt; Vault-Abgleich noch ausstehend")
    print(f"[INFO] Obsidian-Aufgabe gesichert: {record['request']['args']['planned_date']}")
    return record
