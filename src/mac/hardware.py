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
     "gpu": {"accelerator": "cuda", "name": "NVIDIA GB10", "vram_mb": 97792,
             "count": 1, "shared": True}}

Unified-memory GPUs (GB10, Apple Silicon) report ``shared=True`` with
``vram_mb`` set to the host's total system memory because GPU and CPU share the
same physical DRAM pool.  Discrete GPUs (RTX 5090, RTX PRO 6000 Blackwell)
report ``shared=False`` (or omit the key) with the card's own VRAM.
"""
from __future__ import annotations

import os
import platform
import subprocess
from typing import Any, Dict, Optional

SCHEMA = "mac.hardware.v1"

# nvidia-smi memory.total value when the GPU uses unified/shared memory
_UNIFIED_MEMORY_SENTINEL = "[N/A]"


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


def detect_nvidia(system_memory_mb: int = 0) -> Optional[Dict[str, Any]]:
    """CUDA GPU via nvidia-smi.  One CSV row per GPU: ``name, memory.total``.

    For discrete GPUs (RTX 5090, RTX PRO 6000 Blackwell, etc.) ``memory.total``
    is reported in MiB as a plain integer; ``vram_mb`` is set to that value and
    ``shared`` is False.

    For unified-memory GPUs (GB10 and other Jetson/Grace-Blackwell parts)
    ``memory.total`` is reported as ``[N/A]``; ``vram_mb`` is set to
    *system_memory_mb* (the host's total DRAM, which the GPU shares) and
    ``shared`` is True.

    Multi-GPU: ``count`` reflects all GPUs found.  ``vram_mb`` is taken from
    the first row because all cards in a homogeneous fleet node are identical;
    mixed-GPU nodes are uncommon and can be addressed in a future task.
    """
    out = _run([
        "nvidia-smi",
        "--query-gpu=name,memory.total",
        "--format=csv,noheader,nounits",
    ])
    rows = [r.strip() for r in (out or "").splitlines() if r.strip()]
    if not rows:
        return None

    # Parse the first row for name + memory; use count from total rows.
    fields = [c.strip() for c in rows[0].split(",", 1)]
    name = fields[0] if fields else "NVIDIA GPU"

    raw_mem = fields[1].strip() if len(fields) > 1 else ""

    # Unified-memory sentinel: nvidia-smi reports "[N/A]" for memory.total on
    # GB10 / Grace-Blackwell parts that share system DRAM with the CPU.
    if raw_mem.upper() in ("[N/A]", "N/A", "") or raw_mem.startswith("["):
        vram_mb = system_memory_mb
        shared = True
    else:
        try:
            vram_mb = int(float(raw_mem))
        except ValueError:
            vram_mb = 0
        shared = False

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
    """Apple Silicon integrated GPU (Metal). Present on every arm64 Mac.

    Apple Silicon uses unified memory shared with the CPU; ``shared=True`` and
    ``vram_mb`` reflects the host system memory so callers see a consistent
    picture alongside NVIDIA unified-memory parts.
    """
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        return None
    chip = _run(["sysctl", "-n", "machdep.cpu.brand_string"]) or "Apple Silicon"
    system_mem = _memory_mb()
    return {
        "accelerator": "metal",
        "name": chip,
        "vram_mb": system_mem,
        "count": 1,
        "shared": True,
    }


def detect_hardware() -> Dict[str, Any]:
    """Best-effort local hardware snapshot for the agent registry. Never raises."""
    system_mem = _memory_mb()
    info: Dict[str, Any] = {
        "schema": SCHEMA,
        "os": platform.system().lower(),
        "arch": platform.machine(),
        "cpu_count": os.cpu_count() or 0,
        "memory_mb": system_mem,
        "accelerator": "none",
    }
    try:
        gpu = detect_nvidia(system_memory_mb=system_mem) or detect_apple_metal()
    except Exception:  # noqa: BLE001 - detection must never break registration
        gpu = None
    if gpu:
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
        shared = gpu.get("shared", False)
        label = "%s x%d" % (gpu.get("name", "GPU"), count) if count > 1 else str(gpu.get("name", "GPU"))
        vram_label = ""
        if vram:
            vram_label = " %dGB%s" % (vram / 1024, " shared" if shared else "")
        parts.append("%s [%s%s]" % (label, accel, vram_label))
    else:
        parts.append("accelerator=%s" % accel)
    parts.append("%s/%s" % (hardware.get("os", "?"), hardware.get("arch", "?")))
    if hardware.get("cpu_count"):
        parts.append("%dcpu" % hardware["cpu_count"])
    if hardware.get("memory_mb"):
        parts.append("%dGB" % (hardware["memory_mb"] / 1024))
    return " · ".join(parts)
