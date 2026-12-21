"""Process-local gates for CPU/disk-heavy media work."""
from contextlib import contextmanager
import os
from threading import BoundedSemaphore

from fastapi import HTTPException


def _capacity(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError:
        raise RuntimeError(f"{name} must be a positive integer.") from None
    if not 1 <= value <= 64:
        raise RuntimeError(f"{name} must be between 1 and 64.")
    return value


_inspection_gate = BoundedSemaphore(_capacity("MAX_CONCURRENT_MEDIA_INSPECTIONS", 2))
_import_gate = BoundedSemaphore(_capacity("MAX_CONCURRENT_MEDIA_IMPORTS", 1))


@contextmanager
def _slot(gate: BoundedSemaphore, label: str):
    if not gate.acquire(blocking=False):
        raise HTTPException(429, f"{label} is temporarily busy.", headers={"Retry-After": "1"})
    try:
        yield
    finally:
        gate.release()


def media_inspection_slot():
    return _slot(_inspection_gate, "Media inspection")


def media_import_slot():
    return _slot(_import_gate, "Media import")


def reset_gates_for_tests():
    global _inspection_gate, _import_gate
    _inspection_gate = BoundedSemaphore(_capacity("MAX_CONCURRENT_MEDIA_INSPECTIONS", 2))
    _import_gate = BoundedSemaphore(_capacity("MAX_CONCURRENT_MEDIA_IMPORTS", 1))
