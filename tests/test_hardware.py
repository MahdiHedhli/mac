"""First-class hardware self-reporting: detection (best-effort, never raises) +
summary. Subprocess probes are monkeypatched so tests are host-independent.

New fixture outputs use the ``--query-gpu=memory.total,name --format=csv,noheader``
format (memory first, name second, with MiB suffix where applicable).
"""
from __future__ import annotations

import io
from types import SimpleNamespace

import mac.hardware as hw


# ---------------------------------------------------------------------------
# nvidia-smi fixture outputs (format: "memory.total, name" per row)
# ---------------------------------------------------------------------------

# RTX 5090: discrete GPU, 32 GB dedicated VRAM
_SMI_RTX_5090 = "32768 MiB, NVIDIA GeForce RTX 5090"

# RTX PRO 6000 Blackwell: workstation GPU, 96 GB dedicated VRAM
_SMI_RTX_PRO_6000_BLACKWELL = "98304 MiB, NVIDIA RTX PRO 6000 Blackwell"

# GB10: unified-memory Arm module; memory.total reports [N/A]
_SMI_GB10 = "[N/A], NVIDIA GB10"

# Multi-GPU: two RTX PRO 6000 Blackwell cards
_SMI_RTX_PRO_6000_MULTI = (
    "98304 MiB, NVIDIA RTX PRO 6000 Blackwell\n"
    "98304 MiB, NVIDIA RTX PRO 6000 Blackwell"
)


# ---------------------------------------------------------------------------
# detect_nvidia: fixture-driven unit tests
# ---------------------------------------------------------------------------

def test_detect_nvidia_rtx_5090(monkeypatch):
    """RTX 5090 returns vram_mb=32768, no shared flag."""
    monkeypatch.setattr(hw, "_run", lambda cmd, timeout=5.0: _SMI_RTX_5090)
    gpu = hw.detect_nvidia()
    assert gpu is not None
    assert gpu["name"] == "NVIDIA GeForce RTX 5090"
    assert gpu["vram_mb"] == 32768
    assert gpu["count"] == 1
    assert gpu["accelerator"] == "cuda"
    assert not gpu.get("shared")


def test_detect_nvidia_rtx_pro_6000_blackwell(monkeypatch):
    """RTX PRO 6000 Blackwell returns vram_mb=98304, no shared flag."""
    monkeypatch.setattr(hw, "_run", lambda cmd, timeout=5.0: _SMI_RTX_PRO_6000_BLACKWELL)
    gpu = hw.detect_nvidia()
    assert gpu is not None
    assert gpu["name"] == "NVIDIA RTX PRO 6000 Blackwell"
    assert gpu["vram_mb"] == 98304
    assert gpu["count"] == 1
    assert gpu["accelerator"] == "cuda"
    assert not gpu.get("shared")


def test_detect_nvidia_gb10_unified_memory(monkeypatch):
    """GB10 reports [N/A] for memory.total; detect_nvidia sets shared=True, vram_mb=0."""
    monkeypatch.setattr(hw, "_run", lambda cmd, timeout=5.0: _SMI_GB10)
    gpu = hw.detect_nvidia()
    assert gpu is not None
    assert gpu["name"] == "NVIDIA GB10"
    assert gpu["vram_mb"] == 0      # filled in by detect_hardware
    assert gpu["shared"] is True
    assert gpu["count"] == 1
    assert gpu["accelerator"] == "cuda"


def test_detect_nvidia_multi_gpu_with_vram(monkeypatch):
    """Multi-GPU hosts: count=2, vram_mb taken from first row."""
    monkeypatch.setattr(hw, "_run", lambda cmd, timeout=5.0: _SMI_RTX_PRO_6000_MULTI)
    gpu = hw.detect_nvidia()
    assert gpu is not None
    assert gpu["count"] == 2
    assert gpu["vram_mb"] == 98304
    assert gpu["accelerator"] == "cuda"
    assert not gpu.get("shared")


def test_detect_nvidia_absent_returns_none(monkeypatch):
    """nvidia-smi missing or failing → None."""
    monkeypatch.setattr(hw, "_run", lambda cmd, timeout=5.0: None)
    assert hw.detect_nvidia() is None


# ---------------------------------------------------------------------------
# Legacy-format compat tests (updated for new field order memory.total,name)
# ---------------------------------------------------------------------------

def test_detect_nvidia_parses_csv(monkeypatch):
    """GB10 unified-memory fixture: shared=True, vram_mb=0 from detect_nvidia."""
    monkeypatch.setattr(hw, "_run", lambda cmd, timeout=5.0: "[N/A], NVIDIA GB10")
    gpu = hw.detect_nvidia()
    assert gpu["name"] == "NVIDIA GB10"
    assert gpu["vram_mb"] == 0
    assert gpu["shared"] is True
    assert gpu["count"] == 1
    assert gpu["accelerator"] == "cuda"


# ---------------------------------------------------------------------------
# _parse_nvidia_smi_vram helpers
# ---------------------------------------------------------------------------

def test_parse_nvidia_smi_vram_mib_suffix():
    assert hw._parse_nvidia_smi_vram("24576 MiB") == 24576


def test_parse_nvidia_smi_vram_bare_integer():
    assert hw._parse_nvidia_smi_vram("49140") == 49140


def test_parse_nvidia_smi_vram_na_tokens():
    assert hw._parse_nvidia_smi_vram("[N/A]") is None
    assert hw._parse_nvidia_smi_vram("[Not Supported]") is None
    assert hw._parse_nvidia_smi_vram("N/A") is None


# ---------------------------------------------------------------------------
# detect_apple_metal
# ---------------------------------------------------------------------------

def test_detect_apple_metal_only_on_arm_darwin(monkeypatch):
    monkeypatch.setattr(hw.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(hw.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(hw, "_run", lambda cmd, timeout=5.0: "Apple M4 Pro")
    assert hw.detect_apple_metal() == {"accelerator": "metal", "name": "Apple M4 Pro", "vram_mb": 0, "count": 1}
    monkeypatch.setattr(hw.platform, "system", lambda: "Linux")
    assert hw.detect_apple_metal() is None


# ---------------------------------------------------------------------------
# detect_hardware: integration
# ---------------------------------------------------------------------------

def test_detect_hardware_composes_and_never_raises(monkeypatch):
    monkeypatch.setattr(hw.platform, "system", lambda: "Linux")
    monkeypatch.setattr(hw.platform, "machine", lambda: "aarch64")
    monkeypatch.setattr(hw.os, "cpu_count", lambda: 20)
    monkeypatch.setattr(hw, "_memory_mb", lambda: 122000)
    monkeypatch.setattr(hw, "detect_nvidia", lambda: {"accelerator": "cuda", "name": "NVIDIA GB10", "vram_mb": 0, "count": 1})
    info = hw.detect_hardware()
    assert info["accelerator"] == "cuda" and info["gpu"]["name"] == "NVIDIA GB10"
    assert info["cpu_count"] == 20 and info["memory_mb"] == 122000 and info["arch"] == "aarch64"


def test_detect_hardware_gb10_vram_filled_from_system_memory(monkeypatch):
    """detect_hardware fills vram_mb from system memory for shared=True GPUs."""
    monkeypatch.setattr(hw, "_memory_mb", lambda: 64000)
    monkeypatch.setattr(hw, "detect_nvidia", lambda: {
        "accelerator": "cuda", "name": "NVIDIA GB10",
        "vram_mb": 0, "count": 1, "shared": True,
    })
    monkeypatch.setattr(hw, "detect_apple_metal", lambda: None)
    info = hw.detect_hardware()
    assert info["gpu"]["vram_mb"] == 64000
    assert info["gpu"]["shared"] is True
    assert info["accelerator"] == "cuda"


def test_detect_hardware_no_accelerator(monkeypatch):
    monkeypatch.setattr(hw, "detect_nvidia", lambda: None)
    monkeypatch.setattr(hw, "detect_apple_metal", lambda: None)
    info = hw.detect_hardware()
    assert info["accelerator"] == "none" and "gpu" not in info


def test_detect_hardware_survives_probe_exception(monkeypatch):
    def _boom():
        raise RuntimeError("nvidia-smi exploded")

    monkeypatch.setattr(hw, "detect_nvidia", _boom)
    monkeypatch.setattr(hw, "detect_apple_metal", lambda: None)
    info = hw.detect_hardware()  # must not raise
    assert info["accelerator"] == "none"


# ---------------------------------------------------------------------------
# summarize
# ---------------------------------------------------------------------------

def test_summarize():
    assert "NVIDIA GB10" in hw.summarize({"accelerator": "cuda", "gpu": {"name": "NVIDIA GB10", "count": 1}, "os": "linux", "arch": "aarch64", "cpu_count": 20})
    assert hw.summarize(None) == "(no hardware reported)"
    assert "accelerator=none" in hw.summarize({"accelerator": "none", "os": "linux", "arch": "x86_64"})
    assert "16GB" in hw.summarize({"accelerator": "none", "os": "linux", "arch": "x86_64", "memory_mb": 16384})


def test_summarize_shared_gpu():
    hw_info = {
        "accelerator": "cuda",
        "os": "linux", "arch": "aarch64", "cpu_count": 20,
        "memory_mb": 64000,
        "gpu": {"accelerator": "cuda", "name": "NVIDIA GB10", "vram_mb": 64000, "count": 1, "shared": True},
    }
    summary = hw.summarize(hw_info)
    assert "NVIDIA GB10" in summary
    assert "shared" in summary


# ---------------------------------------------------------------------------
# probe / edge coverage
# ---------------------------------------------------------------------------

def test_probe_nonzero_and_linux_memory_edges(monkeypatch):
    monkeypatch.setattr(
        hw.subprocess,
        "run",
        lambda *_a, **_k: SimpleNamespace(returncode=1, stdout="ignored"),
    )
    assert hw._run(["missing-probe"]) is None

    monkeypatch.setattr(hw.platform, "system", lambda: "Linux")
    monkeypatch.setattr(
        "builtins.open",
        lambda *_a, **_k: io.StringIO("MemTotal:       2097152 kB\n"),
    )
    assert hw._memory_mb() == 2048


def test_memory_probe_exception_falls_back_to_zero(monkeypatch):
    monkeypatch.setattr(hw.platform, "system", lambda: "Linux")

    def fail_open(*_args, **_kwargs):
        raise OSError("unavailable")

    monkeypatch.setattr("builtins.open", fail_open)
    assert hw._memory_mb() == 0
