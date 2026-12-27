from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Dict

from .utils import save_json


def linux_serial_devices(dev: Path = Path("/dev")) -> list[str]:
    """Return only numbered device nodes. Never expose aliases or USB serial numbers."""
    try:
        return sorted(f"/dev/{entry.name}" for entry in dev.iterdir()
                      if re.fullmatch(r"tty(?:ACM|USB|AMA)[0-9]+", entry.name))
    except OSError:
        return []


def list_serial_ports() -> list[str]:
    try:
        from serial.tools import list_ports

        return sorted(port.device for port in list_ports.comports())
    except (ImportError, OSError, NotImplementedError):
        return linux_serial_devices() if os.name == "posix" else []


def serial_permissions(device: str) -> dict[str, Any]:
    return {"device": device, "readable": os.access(device, os.R_OK),
            "writable": os.access(device, os.W_OK)}


def serial_permission_hint(ports: list[dict[str, Any]]) -> str | None:
    if any(not (port["readable"] and port["writable"]) for port in ports):
        return "Check device ACLs and dialout/uucp membership. Log in again after group changes."
    return None


def build_serial_packet(action: Dict[str, Any], lip_sync: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "type": "robot_head_action",
        "version": "v1.0",
        "expression": action.get("expression", "neutral"),
        "gaze": action.get("gaze", "look_at_user"),
        "blink": action.get("blink", "natural"),
        "servo_targets": action.get("servo_targets_placeholder", {}),
        "lip_sync": lip_sync,
    }


def save_serial_packet(packet: Dict[str, Any], output_path: Path) -> None:
    save_json(output_path, packet)


def send_serial_packet(packet: Dict[str, Any], port: str, baudrate: int = 115200) -> bool:
    try:
        import serial
    except ImportError:
        print(
            "[SERIAL] pyserial 未安装，无法发送串口数据。"
            "请运行：python -m pip install pyserial"
        )
        return False

    try:
        payload = json.dumps(packet, ensure_ascii=False, allow_nan=False) + "\n"
        with serial.Serial(port, baudrate, timeout=1) as ser:
            ser.write(payload.encode("utf-8"))
        print(f"[SERIAL] 已发送到 {port}")
        return True
    except Exception as exc:
        print(
            "[SERIAL] 串口发送失败："
            f"port={port}, baudrate={baudrate}, "
            f"error={type(exc).__name__}: {exc}"
        )
        return False
