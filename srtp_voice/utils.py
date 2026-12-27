from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any


def ensure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)


def save_json(path: Path, data: Any) -> None:
    ensure_dir(path.parent)
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False),
        encoding="utf-8",
    )


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return default


def _finite_float(value: object, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return number if math.isfinite(number) else default


def _clamp(value: object, minimum: float, maximum: float, default: float = 0.0) -> float:
    return max(minimum, min(maximum, _finite_float(value, default)))


def _clamp01(value: object, default: float = 0.0) -> float:
    return _clamp(value, 0.0, 1.0, default)


def require_int(value: int, name: str, *, positive: bool = False) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an integer")
    minimum = 1 if positive else 0
    if value < minimum:
        bound = "at least 1" if positive else "non-negative"
        raise ValueError(f"{name} must be {bound}")


def require_positive_seconds(value: float, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be numeric")
    if value <= 0 or not math.isfinite(value):
        raise ValueError(f"{name} must be finite and greater than zero")


def close_quietly(target: Any) -> None:
    """Do not mask the original error or cancellation. Propagate BaseException."""
    try:
        close = getattr(target, "close", None)
        if callable(close):
            close()
    except Exception:
        pass
