"""First-class hardware self-reporting: detection (best-effort, never raises) +
summary. Subprocess probes are monkeypatched so tests are host-independent.
"""
from __future__ import annotations

import io
from types import SimpleNamespace

import mac.hardware as hw


# ---------------------------------------------------------------------------
# Fixture helpers: real nvidia-smi --query-gpu=name,memory.total --format=csv,noheader,nounits
# output for the three GPU families required by the task acceptance criteria.
# ---------------------------------------------------------------------------

# RTX 5090 (discrete, high-end Blackwell consumer GPU, ~32 GB VRAM)
NVIDIA_SMI_RTX5090 = "NVIDIA GeForce RTX 5090, 32510"

# RTX PRO 6000 Blackwell (discrete workstation GPU, ~96 GB VRAM)
NVIDIA_SMI_RTX_PRO_6000 = "NVIDIA RTX PRO 6000 Blackwell, 98304"

# GB10 (Grace-Blackwell unified-memory SoC, memory.total is [N/A])
NVIDIA_SMI_GB10 = "NVIDIA GB10, [N/A]"

# Multi-GPU: two RTX PRO 6000 Blackwell cards
NVIDIA_SMI_RTX_PRO_6000_X2 = (
    "NVIDIA RTX PRO 6000 Blackwell, 98304\nNVIDIA RTX PRO 6000 Blackwell, 98304"
)


# ---------------------------------------------------------------------------
# detect_nvidia — existing behaviour
# ---------------------------------------------------------------------------


def test_detect_nvidia_parses_csv(monkeypatch):
    monkeypatch.setattr(hw, "_run", lambda cmd, timeout=5.0: "NVIDIA GB10, [N/A]")
    gpu = hw.detect_nvidia(system_memory_mb=122000)
    assert gpu["name"] == "NVIDIA GB10"
    assert gpu["vram_mb"] == 122000
    assert gpu["shared"] is True
    assert gpu["accelerator"] == "cuda"
    assert gpu["count"] == 1


def test_detect_nvidia_multi_gpu_with_vram(monkeypatch):
    monkeypatch.setattr(hw, "_run", lambda cmd, timeout=5.0: "NVIDIA RTX 6000 Ada, 49140\nNVIDIA RTX 6000 Ada, 49140")
    gpu = hw.detect_nvidia()
    assert gpu["count"] == 2 and gpu["vram_mb"] == 49140 and gpu["accelerator"] == "cuda"
    assert gpu.get("shared", False) is False


def test_detect_nvidia_absent_returns_none(monkeypatch):
    monkeypatch.setattr(hw, "_run", lambda cmd, timeout=5.0: None)  # nvidia-smi missing
    assert hw.detect_nvidia() is None


# ---------------------------------------------------------------------------
# detect_nvidia — fixture tests for RTX 5090, RTX PRO 6000 Blackwell, GB10
# ---------------------------------------------------------------------------


def test_detect_nvidia_rtx5090(monkeypatch):
    """RTX 5090: discrete GPU, large VRAM, shared=False."""
    monkeypatch.setattr(hw, "_run", lambda cmd, timeout=5.0: NVIDIA_SMI_RTX5090)
    gpu = hw.detect_nvidia()
    assert gpu is not None
    assert "5090" in gpu["name"]
    assert gpu["vram_mb"] == 32510
    assert gpu.get("shared", False) is False
    assert gpu["accelerator"] == "cuda"
    assert gpu["count"] == 1


def test_detect_nvidia_rtx_pro_6000_blackwell(monkeypatch):
    """RTX PRO 6000 Blackwell: discrete workstation GPU, ~96 GB VRAM, shared=False."""
    monkeypatch.setattr(hw, "_run", lambda cmd, timeout=5.0: NVIDIA_SMI_RTX_PRO_6000)
    gpu = hw.detect_nvidia()
    assert gpu is not None
    assert "6000" in gpu["name"] and "Blackwell" in gpu["name"]
    assert gpu["vram_mb"] == 98304
    assert gpu.get("shared", False) is False
    assert gpu["accelerator"] == "cuda"
    assert gpu["count"] == 1


def test_detect_nvidia_rtx_pro_6000_blackwell_multi(monkeypatch):
    """Two RTX PRO 6000 Blackwell: count==2, vram_mb from first row."""
    monkeypatch.setattr(hw, "_run", lambda cmd, timeout=5.0: NVIDIA_SMI_RTX_PRO_6000_X2)
    gpu = hw.detect_nvidia()
    assert gpu is not None
    assert gpu["count"] == 2
    assert gpu["vram_mb"] == 98304
    assert gpu.get("shared", False) is False


def test_detect_nvidia_gb10_unified_memory(monkeypatch):
    """GB10 (Grace-Blackwell unified memory): [N/A] sentinel → shared=True,
    vram_mb equals system_memory_mb."""
    system_mem = 97792  # 96 GB in MB
    monkeypatch.setattr(hw, "_run", lambda cmd, timeout=5.0: NVIDIA_SMI_GB10)
    gpu = hw.detect_nvidia(system_memory_mb=system_mem)
    assert gpu is not None
    assert "GB10" in gpu["name"]
    assert gpu["vram_mb"] == system_mem
    assert gpu["shared"] is True
    assert gpu["accelerator"] == "cuda"
    assert gpu["count"] == 1


def test_detect_nvidia_gb10_no_system_mem(monkeypatch):
    """GB10 with no system_memory_mb provided (default 0) still returns shared=True."""
    monkeypatch.setattr(hw, "_run", lambda cmd, timeout=5.0: NVIDIA_SMI_GB10)
    gpu = hw.detect_nvidia()
    assert gpu is not None
    assert gpu["shared"] is True
    assert gpu["vram_mb"] == 0


# ---------------------------------------------------------------------------
# detect_apple_metal
# ---------------------------------------------------------------------------


def test_detect_apple_metal_only_on_arm_darwin(monkeypatch):
    monkeypatch.setattr(hw.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(hw.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(hw, "_run", lambda cmd, timeout=5.0: "Apple M4 Pro")
    monkeypatch.setattr(hw, "_memory_mb", lambda: 32768)
    result = hw.detect_apple_metal()
    assert result == {
        "accelerator": "metal",
        "name": "Apple M4 Pro",
        "vram_mb": 32768,
        "count": 1,
        "shared": True,
    }
    monkeypatch.setattr(hw.platform, "system", lambda: "Linux")
    assert hw.detect_apple_metal() is None


def test_detect_apple_metal_shared_uses_system_memory(monkeypatch):
    """Apple Silicon always reports shared=True with system memory as vram_mb."""
    monkeypatch.setattr(hw.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(hw.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(hw, "_run", lambda cmd, timeout=5.0: "Apple M3 Max")
    monkeypatch.setattr(hw, "_memory_mb", lambda: 131072)
    result = hw.detect_apple_metal()
    assert result is not None
    assert result["shared"] is True
    assert result["vram_mb"] == 131072


# ---------------------------------------------------------------------------
# detect_hardware — composition tests
# ---------------------------------------------------------------------------


def test_detect_hardware_composes_and_never_raises(monkeypatch):
    monkeypatch.setattr(hw.platform, "system", lambda: "Linux")
    monkeypatch.setattr(hw.platform, "machine", lambda: "aarch64")
    monkeypatch.setattr(hw.os, "cpu_count", lambda: 20)
    monkeypatch.setattr(hw, "_memory_mb", lambda: 122000)
    monkeypatch.setattr(
        hw,
        "detect_nvidia",
        lambda system_memory_mb=0: {
            "accelerator": "cuda",
            "name": "NVIDIA GB10",
            "vram_mb": 122000,
            "count": 1,
            "shared": True,
        },
    )
    info = hw.detect_hardware()
    assert info["accelerator"] == "cuda" and info["gpu"]["name"] == "NVIDIA GB10"
    assert info["gpu"]["shared"] is True
    assert info["cpu_count"] == 20 and info["memory_mb"] == 122000 and info["arch"] == "aarch64"


def test_detect_hardware_passes_system_memory_to_nvidia(monkeypatch):
    """detect_hardware must pass system_memory_mb so GB10 gets correct vram_mb."""
    captured = {}

    def fake_detect_nvidia(system_memory_mb=0):
        captured["system_memory_mb"] = system_memory_mb
        return {"accelerator": "cuda", "name": "NVIDIA GB10", "vram_mb": system_memory_mb, "count": 1, "shared": True}

    monkeypatch.setattr(hw, "_memory_mb", lambda: 97792)
    monkeypatch.setattr(hw, "detect_nvidia", fake_detect_nvidia)
    info = hw.detect_hardware()
    assert captured["system_memory_mb"] == 97792
    assert info["gpu"]["vram_mb"] == 97792


def test_detect_hardware_no_accelerator(monkeypatch):
    monkeypatch.setattr(hw, "detect_nvidia", lambda system_memory_mb=0: None)
    monkeypatch.setattr(hw, "detect_apple_metal", lambda: None)
    info = hw.detect_hardware()
    assert info["accelerator"] == "none" and "gpu" not in info


def test_detect_hardware_survives_probe_exception(monkeypatch):
    def _boom(system_memory_mb=0):
        raise RuntimeError("nvidia-smi exploded")

    monkeypatch.setattr(hw, "detect_nvidia", _boom)
    monkeypatch.setattr(hw, "detect_apple_metal", lambda: None)
    info = hw.detect_hardware()  # must not raise
    assert info["accelerator"] == "none"


# ---------------------------------------------------------------------------
# summarize
# ---------------------------------------------------------------------------


def test_summarize():
    assert "NVIDIA GB10" in hw.summarize(
        {"accelerator": "cuda", "gpu": {"name": "NVIDIA GB10", "count": 1, "vram_mb": 0}, "os": "linux", "arch": "aarch64", "cpu_count": 20}
    )
    assert hw.summarize(None) == "(no hardware reported)"
    assert "accelerator=none" in hw.summarize({"accelerator": "none", "os": "linux", "arch": "x86_64"})
    assert "16GB" in hw.summarize({"accelerator": "none", "os": "linux", "arch": "x86_64", "memory_mb": 16384})


def test_summarize_shows_shared_label(monkeypatch):
    """Unified-memory GPUs show 'shared' in the summary VRAM label."""
    summary = hw.summarize({
        "accelerator": "cuda",
        "gpu": {"name": "NVIDIA GB10", "count": 1, "vram_mb": 97792, "shared": True},
        "os": "linux",
        "arch": "aarch64",
    })
    assert "GB10" in summary
    assert "shared" in summary


def test_summarize_rtx5090():
    """RTX 5090 summary shows VRAM without 'shared'."""
    summary = hw.summarize({
        "accelerator": "cuda",
        "gpu": {"name": "NVIDIA GeForce RTX 5090", "count": 1, "vram_mb": 32510, "shared": False},
        "os": "linux",
        "arch": "x86_64",
    })
    assert "5090" in summary
    assert "shared" not in summary


def test_summarize_rtx_pro_6000_blackwell():
    """RTX PRO 6000 Blackwell summary shows VRAM."""
    summary = hw.summarize({
        "accelerator": "cuda",
        "gpu": {"name": "NVIDIA RTX PRO 6000 Blackwell", "count": 1, "vram_mb": 98304},
        "os": "linux",
        "arch": "x86_64",
    })
    assert "6000" in summary or "Blackwell" in summary


# ---------------------------------------------------------------------------
# Low-level helpers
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
