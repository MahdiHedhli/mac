# NemoClaw and MAC GPU Evidence Source Map

**Task:** task_16fa203cd94444efb9f42d17af4de9c8  
**Parent:** task_5c9009bee2194ce295892e23fd337ed2 — Investigate NemoClaw GPU/NVIDIA-approved inference claims: substance vs packaging (skeptical report)  
**Purpose:** Primary-source citation map. No code changes; no final verdict. Exact repo paths and line anchors for the skeptical-report subteam.

---

## 1. NemoClaw Repository Files

### 1.1 Deploy directory — NemoClaw pilot configs

| File | Lines of interest | Summary |
|---|---|---|
| `deploy/nemoclaw/RUNBOOK.md` | L1–L228 | Full YOLO migration runbook replacing hermes-gateway with NemoClaw on all fleet hosts. States NemoClaw hard-pins OpenShell == 0.0.72 (L15), uses `~/.mac/bin/nemoclaw-gateway` (L22), runs inside OpenClaw sandbox (L208), requires Node 22+ (L16), claims executor is **unchanged** (L17, L213-215). |
| `deploy/nemoclaw/config.yaml` | L1–L76 | NemoClaw pilot provider config template. Points at MAC router (`/v1`), uses `model: "*"` wildcard, Slack Socket Mode, toolsets: terminal/file/web/search (L71-76). No GPU-specific config here. |
| `deploy/nemoclaw/docker-compose.yaml` | L1–L122 | Single-host OpenClaw sandbox compose. Uses `localhost/mac-hermes:net` runtime image (L28), `MAC_OPENSHELL_REQUIRED: "1"` (L86), separate Hermes home `~/.hermes-nemoclaw` (L72). Resource limits: 2g memory (L119). No GPU limits or `nvidia.com/gpu` here. |
| `deploy/nemoclaw/AGENTS.md` | L1–L75 | Documents `mac-runtime-context.md` injection model for NemoClaw sessions. No GPU content. |

### 1.2 OpenShell bootstrap and image

| File | Lines of interest | Summary |
|---|---|---|
| `deploy/openshell/bootstrap-openshell.sh` | L16, L29 | `OPENSHELL_VERSION` default is `0.0.72`. Also installs `GH_VERSION=2.95.0` and `CODEGRAPH_VERSION=v1.1.6`. Downloads OpenShell from `https://github.com/NVIDIA/OpenShell/releases/download/v$OPENSHELL_VERSION/...` (L130, L346). GPU detection: `OSH_GPU=auto` via `nvidia-smi -L` (L36, L223). |
| `deploy/openshell/mac-hermes-policy.yaml` | L1–L261 | Guardrail policy template. `run_as_user: sandbox` (L67), deny-by-default network (L70+), no GPU/device-access rules. Explicitly no `credential_rewrite` section (L37 in 0.0.72 review). No `/dev/nvidia*` path, no `--gpu` flag. GPU egress (e.g. model API) allowed only via named MAC hub or model-gateway entries. |
| `deploy/openshell/mac-hermes.Containerfile` | L6, L40-52 | Multi-arch image (x86_64 + aarch64/GB10 L6). No `nvidia-smi`, no CUDA base, no GPU runtime. Installs: git, gh, codex, codegraph, Node 22, pnpm, lein, build-essential. `sandbox` user created (L64). Runtime image is `docker.io/library/python:3.12-slim-bookworm` (L19). |

### 1.3 OpenShell runtime source

| File | Lines | Summary |
|---|---|---|
| `src/mac/openshell_runtime.py` | L21 | `SANDBOX_BASE_PATH` — no GPU path. L8-15: `openshell_required` is data-driven from `agent.resources.openshell_required`, not a hardcoded list. |
| `src/mac/openshell/default-policy.yaml` | L1–L56 | Fail-closed default: `landlock: hard_requirement`, network_policies empty (all egress denied). No GPU entries. |
| `src/mac/openshell/gateway-default-policy.yaml` | L1–L63 | Gateway fail-closed: same lockdown, no GPU. |

---

## 2. docs.nvidia.com/nemo/relay Pages (in-repo references)

The MAC repo does not contain docs.nvidia.com pages directly, but cites the URL and behavioral contract in the following files:

| File | Line | Cited URL / claim |
|---|---|---|
| `src/mac/relay_observability.py` | L3 | `NeMo Relay (https://docs.nvidia.com/nemo/relay)` — the relay framework canonical docs URL, cited in the module docstring |
| `src/mac/relay_observability.py` | L49 | Claims to use `nemo_relay.scope.scope(name, ScopeType.X, data=...)` and `nemo_relay._native.flush_subscribers()` — described as "the real nemo-relay 0.3.0 API" |
| `docs/openshell-nemo-relay-integration.md` | L1–L4 | Describes "NeMo Relay (https://docs.nvidia.com/nemo/relay)" as a "framework-neutral agent execution runtime: hierarchical scopes, managed tool/LLM calls with lifecycle events (ATOF), middleware, and multi-backend export" |
| `docs/openshell-nemo-relay-e2e.md` | L57-58 | `MAC_RELAY_OBSERVABILITY=1` and `nemo_relay` installed: opens an Agent scope and flushes; absent/disabled: transparent no-op |

**Key gap for skeptical review:** The `nemo_relay` Python binding is a **soft dependency** guarded by try/import (relay_observability.py L105-112). The hub sets `MAC_RELAY_OBSERVABILITY=1` by default (`src/mac/deploy_env.py` L846), but the module silently degrades to no-op when the wheel is absent. No public pypi/wheel URL in the repo; no pip install line references a real `nemo_relay` package. The nemo-relay integration is implemented as instrumentation stubs only.

---

## 3. NVIDIA / NIM / vLLM / llm-router Blueprint References

### 3.1 NVIDIA NIM — media routing

| File | Lines | Summary |
|---|---|---|
| `src/mac/media_routing.py` | L27-29 | Config example shows `"provider": "nvidia-nim"`, `"base_url": "https://ai.api.nvidia.com/v1/genai"`, `"model": "black-forest-labs/flux.1-schnell"`, adapter `"nvidia_genai"` |
| `src/mac/media_routing.py` | L114-155 | `nvidia_genai_request` and `nvidia_genai_response` adapter functions: translates canonical MAC image request to NVIDIA genai REST shape |
| `src/mac/media_routing.py` | L367, L441-445 | `ADAPTERS["nvidia_genai"]` registered; fallback single-binding synthesized with `provider="nvidia-nim"` |
| `src/mac/fleet_setup.py` | L541-554 | Comments "hosted image/speech/video NIMs use separate endpoints + keys"; `NVIDIA_<M>_API_KEY` env routing; `secret:nvidia-<m>` vault escrow |
| `deploy/skills/fleet/nvidia-inference-multimodal/SKILL.md` | L95-96 | "a GPU node can host a NIM / vLLM / diffusion service" — stated as a fallback for custom models or data-privacy needs, NOT the primary MAC inference path |

### 3.2 vLLM — fleet brain (historical)

| File | Lines | Summary |
|---|---|---|
| `deploy/k8s/gpu-worker/README.md` | L8-12 | **The vLLM brain serves ≈0 hub traffic**: "live `llm.route` telemetry, 2026-06-11: 994/1000 routed to cloud `nvidia`, 0 to gpu-node's vLLM, because no caller requests its `Qwen/...` model." Recommends decommissioning it in favor of dedicating gpu-node to executor Jobs. |
| `docs/adr/0005-elastic-executor-tier-vs-static-fleet.md` | L57-59, L82 | "gpu-node (RTX 6000 Ada) serves vLLM as the fleet's LLM brain" — but vLLM is in "persistent tier" described as serving ≈0 requests, not the GPU inference path for tasks. |

**Key finding for skeptical review:** vLLM is referenced as a pre-existing long-lived service on `gpu-node`, not as something NemoClaw provisions or validates. The documented evidence is that it serves zero task-routed traffic.

### 3.3 llm-router / provider-router

| File | Lines | Summary |
|---|---|---|
| `src/mac/provider_router.py` | L1-23 | "the routing brain of the optional in-mac model router (ADR 0003)" — circuit-breaker with CLOSED/OPEN/HALF_OPEN states; transport-agnostic. No NVIDIA-specific logic. |
| `docs/adr/0003-tokenhub-core-into-mac.md` | — | ADR governing the in-MAC router; not examined in depth (no NIM/vLLM content found by grep) |
| `deploy/skills/fleet/nvidia-inference-multimodal/SKILL.md` | L20-28 | States the "fleet's chat already routes through the in-mac router to the NVIDIA inference hub"; confirms `https://ai.api.nvidia.com` as the real upstream for image generation via FLUX; confirmed HTTP 200 on FLUX paths. |

---

## 4. MAC / raw-openclaw / OpenShell Files — GPU Inference and Sandbox/Device Policy

### 4.1 GPU inference claims in MAC source

| File | Lines | Summary |
|---|---|---|
| `src/mac/hardware.py` | L1-26 | Hardware self-reporting schema (`mac.hardware.v1`). Uses `nvidia-smi --query-gpu=index,memory.total,name`. Identifies NVIDIA GB10 as unified-memory (L38, `_UNIFIED_MEMORY_SUBSTRINGS`). Never raises on failure (L46-51). |
| `src/mac/hardware.py` | L38 | `_UNIFIED_MEMORY_SUBSTRINGS = ("GB10",)` — GB10 is the agent's GPU; gets `shared=True` and memory from `_memory_mb()` (system RAM) instead of discrete VRAM. |
| `src/mac/local_gen_catalog.py` | L1-15 | "VRAM figures are approximate fp16 minimums; `vram_min_mb=0` means runs on CPU / no hard floor." Filtering uses reported GPU VRAM, falling back to system memory for unified-memory devices including NVIDIA GB10 (L13-14). |
| `src/mac/local_gen_catalog.py` | L40-77 | `LOCAL_GEN_MODELS` catalog: sd15/sdxl-turbo/sdxl/sd3.5-medium/flux.1-schnell/flux.1-dev + audio/video models. `cuda` accelerator required for most. No NIM inference entries here — these are self-hosted diffusers/transformers models. |
| `src/mac/local_gen_catalog.py` | L98-115 | `models_for_hardware` filter: checks `accelerator` must be cuda/rocm/metal/cpu and VRAM budget >= model minimum. GB10 with unified memory will fall back to `_memory_mb()` (L88-95). |

**Key claim:** GB10 (the ARM agent's GPU, e.g. `agent_natasha`) is classified as unified memory (`shared=True`). nvidia-smi reports `[N/A]` for its `memory.total`, so `_is_unified_memory_gpu` or `memory_unavailable` triggers the unified path. The agent then reports "VRAM" as system RAM, making available-model filtering permissive.

### 4.2 Sandbox device policy (OpenShell)

| File | Lines | Claim |
|---|---|---|
| `deploy/openshell/mac-hermes-policy.yaml` | L36-43 | `read_write: [/tmp, /dev, __CACHE_DIR__, __CONFIG_DIR__]`. `/dev` listed as directory (not individual device nodes). Comment: "The /dev directory satisfies ReadDir and covers /dev/null + /dev/urandom; a rootless container's /dev is a minimal safe set (null/zero/urandom/tty)." |
| `deploy/openshell/mac-hermes-policy.yaml` | L50-63 | `landlock: best_effort` — not `hard_requirement`. Reason given: egress proxy adds a non-directory ReadDir right on its proxy path; under hard_requirement on kernel 6.x this fails. One guarantee dropped: abort on kernel with NO Landlock (recovered by `_kernel_has_landlock()` precheck). |
| `src/mac/openshell/default-policy.yaml` | L46-49 | Bundled FAIL-CLOSED default uses `landlock: hard_requirement`. Denies all egress. |
| `docs/openshell-sandbox.md` | L62-64 | Docker Engine/Moby required, not Podman, "because different image stores, gateway configs, GPU behavior, and failure modes." GPU behavior is mentioned but not configured. |
| `docs/adr/0008-openshell-docker-engine-runtime.md` | L53-58 | "OpenShell 0.0.62 could accept the Docker-driver config above while the gateway logs still showed `openshell_driver_podman`... This mismatch is resolved in OpenShell 0.0.72." |
| `docs/security/openshell-0.0.72-compatibility-review.mdx` | L7-8 | "NemoClaw gateway pilot requires OpenShell == 0.0.72 exactly; MAC fleet was pinned at 0.0.62 in `deploy/openshell/bootstrap-openshell.sh`." |

### 4.3 raw-openclaw references in MAC source

The term "raw openclaw" appears in the following contexts:

| File | Lines | Context |
|---|---|---|
| `docs/openshell-sandbox.md` | L282-302 | "NemoClaw single-host pilot — Fallback decision: If NemoClaw's OpenShell pin is disruptive, fall back to **raw `openclaw`** confined by a MAC-authored OpenShell policy on the last validated MAC/OpenShell pin (currently 0.0.72; roll back to 0.0.62 only if a 0.0.72-specific failure is confirmed)." Describes 5-step fallback procedure to use raw openclaw with its own Slack credentials. |
| `deploy/nemoclaw/RUNBOOK.md` | L208 | Architecture diagram shows `OpenClaw sandbox` layer wrapping the runtime image. |
| `src/mac/_hermes/tools/delegate_tool.py` | L581-582 | Code comment: "modeled on OpenClaw's buildSubagentSystemPrompt (canSpawn branch at inspiration/openclaw/src/agents/subagent-system-prompt.ts:63-95)." |
| `src/mac/_hermes/gateway/stream_consumer.py` | L62, L144, L267, L1049 | Multiple "Ported from openclaw/openclaw#72038" comments — references to an OpenClaw GitHub issue number for streaming behavior. |
| `README.md` | L7 | "sit underneath a human-facing agent runtime such as `NousResearch/hermes-agent`, OpenClaw, or a compatible system." |

**Key observation:** "openclaw" in the MAC source primarily refers to an upstream agent runtime (with GitHub issue numbers `openclaw/openclaw#xxxxx`), not a separately packaged product. "NemoClaw" in the runbook means the gateway service built on that runtime, deployed inside an OpenShell sandbox. No separate `openclaw` binary is installed in the Containerfile or the bootstrap scripts beyond the OpenShell binary itself.

---

## 5. OpenShell 0.0.72 Compatibility Review (NemoClaw prerequisite)

| File | Lines | Summary |
|---|---|---|
| `docs/security/openshell-0.0.72-compatibility-review.mdx` | L1–L212 | Full surface audit: executor sandbox create, hub-verify tar-upload, gateway confinement — all PASS. New features in 0.0.72: credential rewrite (opt-in), WebSocket text-frame + REST body L7 enforcement, MCP/JSON-RPC enforcement, `policy get --base`. None affect existing MAC policy. |
| `docs/security/openshell-0.0.72-compatibility-review.mdx` | L175-178 | Pinned in three files: `deploy/openshell/bootstrap-openshell.sh` (line 29), `src/mac/openshell_reconcile.py` (`DEFAULT_OPENSHELL_VERSION`), `src/mac/cli.py` (`--openshell-version` default). |
| `docs/security/openshell-0.0.72-compatibility-review.mdx` | L200 | "NemoClaw's `openshell == 0.0.72` pin is now compatible with the MAC fleet pin." |

---

## 6. ADR Evidence for GPU Inference Claims

| ADR | Key claim | File |
|---|---|---|
| ADR 0005 | "gpu-node (RTX 6000 Ada) serves vLLM as the fleet's LLM brain"; vLLM = ≈0 traffic as of 2026-06-11 (994/1000 to cloud nvidia); macOS GPU (Metal) not schedulable via k8s | `docs/adr/0005-elastic-executor-tier-vs-static-fleet.md` L57-59, L153-175 |
| ADR 0008 | OpenShell Docker driver required; GPU/CDI behavior named as reason for Docker-only policy | `docs/adr/0008-openshell-docker-engine-runtime.md` L13 |

---

## 7. Kubernetes GPU Worker (device plugin, not NemoClaw-specific)

| File | Lines | Summary |
|---|---|---|
| `deploy/k8s/gpu-worker/README.md` | L1–L129 | Labels: `mac.fleet/capability-gpu=true`; optional taint `mac.fleet/gpu-only`. Device plugin `nvcr.io/nvidia/k8s-device-plugin:v0.17.1`. GPU Jobs not yet wired in `src/mac/k8s/runner.py` (draft only). |
| `deploy/k8s/gpu-worker/nvidia-device-plugin.yaml` | L53 | Image: `nvcr.io/nvidia/k8s-device-plugin:v0.17.1`. Requires `FAIL_ON_INIT_ERROR: "true"` (L58). `privileged: true` (L62). |
| `deploy/k8s/gpu-worker/README.md` | L87-112 | "Make GPU Jobs request the GPU (draft — not yet wired)" — `_build_executor_pod_template()` in `src/mac/k8s/runner.py` does not inject `nvidia.com/gpu` today. |

---

## 8. NeMo Relay Integration (Current Status)

| File | Lines | Summary |
|---|---|---|
| `src/mac/relay_observability.py` | L1–L439 | Complete implementation. **Implemented as no-op stubs** when `nemo_relay` absent or `MAC_RELAY_OBSERVABILITY != '1'`. Phase 1 (Agent scope), Phase 2 (Tool + Llm scopes) present. OCSF → observation translator fully implemented (no relay dep). |
| `docs/openshell-nemo-relay-integration.md` | L144-157 | "Deferred work": provision OpenShell on fleet hosts, tune policy, wire OCSF bridge into running ingestion, NeMo Relay phased rollout (scopes at task boundary → managed tool/LLM calls → exporters). |
| `src/mac/deploy_env.py` | L842-846 | `values.setdefault("MAC_RELAY_OBSERVABILITY", "1")` — relay ON by default for new nodes; but the module silently no-ops if `nemo_relay` pip package absent. |

---

## 9. Audit Findings File (dispatch starvation, NemoClaw family)

| File | Lines | Summary |
|---|---|---|
| `audit-findings.txt` | L1–L38 | Audit of NemoClaw priority-1 dispatch starvation: root cause is `_coordination_excluded_agent_ids()` consuming entire fleet via historical lease history for the NemoClaw task family. Named tasks: `task_dae5ccbd...` ("Validate NemoClaw/OpenShell compatibility for MAC pilot") and `task_5154ff7d...` ("Execute NemoClaw pilot on one eligible non-gke host"). States all 6 live healthy agents appeared in the related-family lease set. |

---

## Summary of Primary-Source Tensions for Skeptical Report

1. **NemoClaw "GPU inference" claim**: The NemoClaw deploy directory configures a chat gateway (Slack Socket Mode) — no GPU compute, no NIM endpoint, no model server. GPU inference routing (NVIDIA NIM at `ai.api.nvidia.com`) is a separate MAC media-routing layer independent of NemoClaw.

2. **OpenShell GPU policy**: The production sandbox policy (`mac-hermes-policy.yaml`) declares `/dev` as a writable directory but explicitly documents that "a rootless container's /dev is a minimal safe set (null/zero/urandom/tty)". No `/dev/nvidia*` device node is allowlisted. The `--gpu` flag for OpenShell is in bootstrap only for gateway smoke-test (`OSH_GPU=auto`, L223, L313-322 of bootstrap), not in runtime task execution policy.

3. **NeMo Relay / docs.nvidia.com/nemo/relay**: The integration is a soft-dep no-op stub. `deploy_env.py` turns on the env flag by default (`MAC_RELAY_OBSERVABILITY=1`), but activation requires the `nemo-relay==0.3.0` wheel. `pyproject.toml` lists it as the `[relay]` optional extra (line 56-58) — not in the default install. No Containerfile or bootstrap script installs the relay extra. Real activation requires `pip install 'mac[relay]'`.

4. **GB10 unified-memory handling**: `hardware.py` reports GB10 VRAM as system RAM, making GB10 appear as a large-memory GPU for model routing. This is architecturally correct for unified memory but may inflate VRAM-budget-based routing decisions.

5. **vLLM**: The vLLM service on `gpu-node` is acknowledged as serving ≈0 traffic and is a candidate for decommissioning. It is not a NemoClaw component.
