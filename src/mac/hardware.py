"""First-class hardware self-reporting.

Agents detect their local accelerator + CPU/memory and report it into the
registry (``resources["hardware"]``) at registration, so the fleet OWNS a
hardware inventory instead of relying on hand-maintained notes (which drift and
get an agent's silicon wrong). The hub can then derive compute/gen capability
from facts -- e.g. "which agent has a CUDA GPU" -- and operators query it with
``mac agent hardware``.

Pure stdlib + best-effort subprocess probes. Detection NEVER raises: a probe
failure yields ``accelerator: "none"`` / omitted fields, never a failed
registration. The snapshot shape::

    {"os": "linux", "arch": "aarch64", "cpu_count": 20, "memory_mb": 122000,
     "accelerator": "cuda",                       # cuda | metal | none
     "gpu": {"accelerator": "cuda", "name": "NVIDIA GB10", "vram_mb": 122000,
             "count": 1, "shared": True}}         # shared=True for unified-memory GPUs
"""
from __future__ import annotations

import os
import platform
import subprocess
from typing import Any, Dict, Optional

SCHEMA = "mac.hardware.v1"

# Tokens that nvidia-smi emits when VRAM is not individually reported
# (unified / shared-memory parts such as GB10 or Jetson-class modules).
_NVIDIA_SMI_NA_TOKENS = frozenset(["[N/A]", "[Not Supported]", "N/A"])


def _run(cmd: list, timeout: float = 5.0) -> Optional[str]:
    """Run a probe command, returning stdout on success or None on any failure
    (missing binary, non-zero exit, timeout). Never raises."""
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except Exception:  # noqa: BLE001 - probe is best-effort
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def _memory_mb() -> int:
    system = platform.system()
    try:
        if system == "Linux":
            with open("/proc/meminfo", encoding="utf-8") as handle:
                for line in handle:
                    if line.startswith("MemTotal:"):
                        return int(int(line.split()[1]) / 1024)  # kB -> MB
        elif system == "Darwin":
            out = _run(["sysctl", "-n", "hw.memsize"])
            if out:
                return int(int(out) / (1024 * 1024))  # bytes -> MB
    except Exception:  # noqa: BLE001
        pass
    return 0


def _parse_nvidia_smi_vram(raw: str) -> Optional[int]:
    """Parse a single memory.total field from nvidia-smi CSV output.

    Handles:
    - Bare integers with or without MiB suffix: ``24576``, ``24576 MiB``
    - N/A tokens for unified/shared-memory GPUs: ``[N/A]``, ``[Not Supported]``

    Returns the integer MiB value, or None when the value signals that VRAM is
    shared with system memory (caller should set shared=True).
    """
    raw = raw.strip()
    if raw in _NVIDIA_SMI_NA_TOKENS:
        return None  # caller sets shared=True
    # Strip optional trailing unit suffix, e.g. "24576 MiB" -> "24576"
    token = raw.split()[0] if raw else raw
    try:
        return int(float(token))
    except (ValueError, IndexError):
        return None  # unrecognised format -> treat as shared / unknown


def detect_nvidia() -> Optional[Dict[str, Any]]:
    """CUDA GPU via nvidia-smi.

    Queries ``memory.total,name`` (one CSV row per GPU) using
    ``--format=csv,noheader`` so that memory.total is returned with a unit
    suffix (e.g. ``24576 MiB``); ``[N/A]`` or ``[Not Supported]`` indicates a
    unified-memory part (e.g. GB10, Jetson) that shares system RAM.

    For multi-GPU hosts the per-GPU VRAM is taken from the first row (all
    GPUs in a homogeneous host are the same model) and the total count is the
    number of rows.  When the GPU reports a unified/shared token the result
    carries ``shared=True`` and ``vram_mb`` is set to 0 here; callers that
    know system_memory_mb (e.g. detect_hardware) should fill it in.
    """
    out = _run([
        "nvidia-smi",
        "--query-gpu=memory.total,name",
        "--format=csv,noheader",
    ])
    rows = [r.strip() for r in (out or "").splitlines() if r.strip()]
    if not rows:
        return None

    # Parse first row to obtain canonical GPU name and per-GPU VRAM.
    # Format is "memory.total, name" e.g. "24576 MiB, NVIDIA GeForce RTX 5090"
    first = rows[0].split(",", 1)
    mem_raw = first[0].strip() if first else ""
    name = first[1].strip() if len(first) > 1 else "NVIDIA GPU"

    vram_mb = _parse_nvidia_smi_vram(mem_raw)
    shared = vram_mb is None  # unified/shared-memory GPU
    if vram_mb is None:
        vram_mb = 0  # filled in by detect_hardware for shared parts

    result: Dict[str, Any] = {
        "accelerator": "cuda",
        "name": name,
        "vram_mb": vram_mb,
        "count": len(rows),
    }
    if shared:
        result["shared"] = True
    return result


def detect_apple_metal() -> Optional[Dict[str, Any]]:
    """Apple Silicon integrated GPU (Metal). Present on every arm64 Mac."""
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        return None
    chip = _run(["sysctl", "-n", "machdep.cpu.brand_string"]) or "Apple Silicon"
    return {"accelerator": "metal", "name": chip, "vram_mb": 0, "count": 1}


def detect_hardware() -> Dict[str, Any]:
    """Best-effort local hardware snapshot for the agent registry. Never raises."""
    system_memory_mb = _memory_mb()
    info: Dict[str, Any] = {
        "schema": SCHEMA,
        "os": platform.system().lower(),
        "arch": platform.machine(),
        "cpu_count": os.cpu_count() or 0,
        "memory_mb": system_memory_mb,
        "accelerator": "none",
    }
    try:
        gpu = detect_nvidia() or detect_apple_metal()
    except Exception:  # noqa: BLE001 - detection must never break registration
        gpu = None
    if gpu:
        # For unified/shared-memory GPUs the VRAM is the system memory.
        if gpu.get("shared") and gpu.get("vram_mb", 0) == 0 and system_memory_mb:
            gpu = dict(gpu)
            gpu["vram_mb"] = system_memory_mb
        info["gpu"] = gpu
        info["accelerator"] = gpu.get("accelerator", "none")
    return info


def summarize(hardware: Optional[Dict[str, Any]]) -> str:
    """One-line human summary for `mac agent hardware`."""
    if not isinstance(hardware, dict):
        return "(no hardware reported)"
    accel = hardware.get("accelerator", "none")
    gpu = hardware.get("gpu") if isinstance(hardware.get("gpu"), dict) else None
    parts = []
    if gpu:
        vram = gpu.get("vram_mb") or 0
        count = gpu.get("count") or 1
        label = "%s x%d" % (gpu.get("name", "GPU"), count) if count > 1 else str(gpu.get("name", "GPU"))
        shared_tag = " shared" if gpu.get("shared") else ""
        parts.append("%s [%s%s%s]" % (label, accel, shared_tag, (" %dGB" % (vram / 1024)) if vram else ""))
    else:
        parts.append("accelerator=%s" % accel)
    parts.append("%s/%s" % (hardware.get("os", "?"), hardware.get("arch", "?")))
    if hardware.get("cpu_count"):
        parts.append("%dcpu" % hardware["cpu_count"])
    if hardware.get("memory_mb"):
        parts.append("%dGB" % (hardware["memory_mb"] / 1024))
    return " · ".join(parts)
