"""What a machine is, in the few facts the agent routes work by: OS, architecture, CPU, cores, memory,
GPUs, host, user and home, plus the user's own description.

One shape serves saved SSH machines (measured over SSH by ``hermes machines add|test``, kept in
``hermes_cli.machine_notes``), the user's computer (declared by the Desktop app as ``hardware``) and this
host. OS versions, installed tools and live load are deliberately absent: they are not needed to pick a
machine, and a changing value would rebuild cached prompts.

Every SSH probe builds its shell script per call with a fresh 16-hex nonce and emits every field —
``os``, ``arch``, ``hostname``, ``hermes_path`` and the hardware facts — inside
``HERMES_FACT_<nonce> key=value`` lines, so positional stdout (``.bashrc``, MOTD) can never be parsed
as a fact. Values are filtered through strict per-field regex allowlists, GPUs are capped at 8 and the
rendered hardware summary at 400 characters. (The nonce is framing/hygiene, not a security boundary: a
hostile ``.bashrc`` can still observe argv/env — the real boundary is omitting probed facts for
untrusted/ephemeral_cloud tiers in ``agent/user_device_prompt.py``.)
"""
from __future__ import annotations

import functools
import os
import platform
import re
import secrets
import subprocess
import sys
from typing import Any, Mapping, Optional

DESCRIPTION_MAX = 200
_TEXT_MAX = 128
_GPUS_MAX = 8
_HARDWARE_SUMMARY_MAX = 400
_TEXT_FIELDS = ("os", "arch", "hostname", "username", "home", "cpu")
_COUNT_FIELDS = ("cores", "memory_gb")
_BLANKS = re.compile(r"[\s\x00-\x1f\x7f]+")
_OS_NAMES = {"linux": "Linux", "darwin": "macOS", "macos": "macOS", "windows": "Windows", "win32": "Windows"}
_ARCH_NAMES = {"aarch64": "arm64", "x86_64": "x64", "amd64": "x64"}
_NONCE_RE = re.compile(r"^[0-9a-f]{16}$")
_LEGACY_MARK = "HERMES_FACT "

#: Strict per-field allowlists for values that arrive from a remote probe.
_FIELD_PATTERNS = {
    "os": re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,23}$"),
    "arch": re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,23}$"),
    "hostname": re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,63}$"),
    "username": re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$"),
    "home": re.compile(r"^(?:/[A-Za-z0-9._-]+)+/?$|^[A-Za-z]:\\[A-Za-z0-9._\\ -]{0,200}$"),
    "cpu": re.compile(r"^[A-Za-z0-9][A-Za-z0-9 (),./_+-]{0,127}$"),
    "hermes_path": re.compile(r"^(?:/[A-Za-z0-9._-]+)+/?$|^[A-Za-z]:\\[A-Za-z0-9._\\ -]{0,200}$"),
    "gpu": re.compile(r"^[A-Za-z0-9][A-Za-z0-9 (),./+_-]{0,63}$"),
}

_FACTS_SH_TEMPLATE = r"""
p() { printf 'HERMES_FACT___NONCE__ %s=%s\n' "$1" "$2"; }
p os "$(uname -s)"
p arch "$(uname -m)"
p hostname "$(hostname 2>/dev/null || uname -n)"
p hermes_path "$(command -v hermes 2>/dev/null || true)"
p username "$(id -un)"; p home "$HOME"
if [ "$(uname -s)" = Darwin ]; then
  cpu=$(sysctl -n machdep.cpu.brand_string); p cpu "$cpu"
  p cores "$(sysctl -n hw.logicalcpu)"; p memory_kb "$(($(sysctl -n hw.memsize) / 1024))"
  [ "$(uname -m)" = arm64 ] && p gpu "$cpu GPU, shared"
else
  cpu=$(sed -n "s/^model name[^:]*: *//p" /proc/cpuinfo | sed -n 1p)
  [ -n "$cpu" ] || cpu=$(LC_ALL=C lscpu | sed -n "s/^Model name: *//p" | paste -sd / -)
  p cpu "$cpu"; p cores "$(nproc)"; p memory_kb "$(sed -n "s/^MemTotal: *\([0-9]*\).*/\1/p" /proc/meminfo)"
  limit=$(command -v timeout >/dev/null && echo "timeout 5")
  if gpus=$($limit nvidia-smi --query-gpu=name,memory.total --format=csv,noheader,nounits); then
    echo "$gpus" | while IFS= read -r gpu; do p gpu "$gpu"; done
  fi
  for card in /sys/class/drm/card[0-9]*/device; do
    [ "$(cat "$card/vendor")" = 0x1002 ] && p gpu "AMD GPU, $(($(cat "$card/mem_info_vram_total") / 1048576))"
  done
fi
"""


def clean_text(value: Any, limit: int = _TEXT_MAX) -> str:
    """*value* on one line: it is quoted in the system prompt, where a line break would start a new one."""
    return _BLANKS.sub(" ", value).strip()[:limit].strip() if isinstance(value, str) else ""


def normalize_description(value: Any) -> str:
    return clean_text(value, DESCRIPTION_MAX)


def new_probe_nonce() -> str:
    return secrets.token_hex(8)


def build_probe_script(nonce: Optional[str] = None) -> str:
    """The per-call probe shell script; *nonce* defaults to a fresh 16-hex nonce."""
    nonce = nonce or new_probe_nonce()
    if not _NONCE_RE.match(nonce):
        raise ValueError("probe nonce must be 16 lowercase hex characters")
    return _FACTS_SH_TEMPLATE.replace("__NONCE__", nonce)


def facts_probe_command(nonce: Optional[str] = None) -> str:
    """The remote command that prints the per-probe ``HERMES_FACT_<nonce>`` lines."""
    from hermes_cli.gateway_connections_ssh_transport import login_shell_quote

    return f"sh -c {login_shell_quote(build_probe_script(nonce))} 2>/dev/null || true"


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 < value < 2**31 else 0


def _gpu_ok(value: str) -> bool:
    return bool(_FIELD_PATTERNS["gpu"].match(value.strip()))


def normalize_facts(raw: Any) -> dict[str, Any]:
    """The known facts in *raw*, cleaned; unknown keys and unusable values are left out."""
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, Any] = {name: text for name in _TEXT_FIELDS if (text := clean_text(raw.get(name)))}
    out.update({name: count for name in _COUNT_FIELDS if (count := _count(raw.get(name)))})
    gpus = raw.get("gpus")
    if isinstance(gpus, (list, tuple)):
        names = [text for gpu in gpus[:_GPUS_MAX] if (text := clean_text(gpu))]
        if names:
            out["gpus"] = names
    return out


def probe_mark(nonce: str) -> str:
    return f"HERMES_FACT_{nonce} "


def split_probe_output(stdout: str, nonce: Optional[str] = None) -> tuple[list[str], list[str]]:
    """``(other lines, fact lines)`` for *nonce* (a nonced stream; legacy default when omitted)."""
    mark = probe_mark(nonce) if nonce else _LEGACY_MARK
    lines = [line.strip() for line in stdout.splitlines()]
    return ([line for line in lines if not line.startswith(mark)],
            [line[len(mark):] for line in lines if line.startswith(mark)])


def _gpu_text(raw: str) -> str:
    """``NVIDIA GeForce RTX 4090, 24564`` (MiB) as ``NVIDIA GeForce RTX 4090 (24 GB)``. A GPU without memory
    of its own (Apple silicon, NVIDIA Spark: ``[N/A]``) uses the machine's."""
    name, _, memory = raw.rpartition(", ")
    if not name:
        return raw
    return f"{name} ({round(int(memory) / 1024)} GB)" if memory.isdigit() else f"{name} (shared memory)"


def _allowed(field: str, raw: str) -> str:
    pattern = _FIELD_PATTERNS.get(field)
    text = (raw or "").strip()
    if pattern is None:
        return ""
    return text if pattern.match(text) else ""


def parse_probe_output(stdout: str, nonce: str) -> dict[str, Any]:
    """Parse a nonced probe stream into normalized fields + facts (zero positional parsing)."""
    _, fact_lines = split_probe_output(stdout, nonce)
    other: dict[str, str] = {}
    gpus: list[str] = []
    for line in fact_lines:
        key, _, value = line.partition("=")
        if key == "gpu":
            if len(gpus) < _GPUS_MAX:
                text = _allowed("gpu", _gpu_text(value))
                if text:
                    gpus.append(text)
        elif key == "memory_kb":
            if value.isdigit() and int(value) > 0:
                other["memory_gb"] = round(int(value) / 2**20)
        elif key == "cores":
            if value.isdigit() and 0 < int(value) <= 1_000_000:
                other["cores"] = int(value)
        elif key in _TEXT_FIELDS or key == "hermes_path":
            cleaned = _allowed(key, value)
            if cleaned:
                other[key] = cleaned
    os_raw = other.pop("os", "")
    arch_raw = other.pop("arch", "")
    hostname = other.pop("hostname", "")
    hermes_path = other.pop("hermes_path", "")
    remote_os = os_name(os_raw) if os_raw else ""
    arch = _ARCH_NAMES.get(arch_raw, arch_raw) if arch_raw else ""
    facts = normalize_facts({**other, "os": remote_os, "arch": arch, "hostname": hostname, "gpus": gpus})
    return {
        "os": remote_os, "arch": arch, "hostname": hostname,
        "hermes_path": hermes_path or None, "hermes_installed": bool(hermes_path), "facts": facts,
    }


def parse_facts(uname_s: str, uname_m: str, hostname: str, fact_lines: list[str]) -> dict[str, Any]:
    raw: dict[str, Any] = {"os": os_name(uname_s), "arch": _ARCH_NAMES.get(uname_m, uname_m), "hostname": hostname}
    gpus = []
    for line in fact_lines:
        key, _, value = line.partition("=")
        if key == "gpu":
            if len(gpus) < _GPUS_MAX:
                gpus.append(_gpu_text(value))
        elif key == "memory_kb":
            raw["memory_gb"] = round(int(value) / 2**20) if value.isdigit() else 0
        else:
            raw[key] = int(value) if key == "cores" and value.isdigit() else value
    return normalize_facts({**raw, "gpus": gpus})


def os_name(raw: str) -> str:
    """``Linux`` / ``macOS`` / ``Windows`` for ``uname -s``, ``sys.platform`` or the Desktop's ``os``."""
    key = (raw or "").strip().lower()
    return "Windows" if key.startswith(("mingw", "msys", "cygwin")) else _OS_NAMES.get(key, raw)


@functools.cache
def this_host_facts() -> dict[str, Any]:
    """This machine, measured once per process by the same nonced probe the SSH machines get.
    Windows has no ``sh``: its registry facts, which carry no GPU memory."""
    if sys.platform != "win32":
        nonce = new_probe_nonce()
        try:
            done = subprocess.run(["sh", "-c", build_probe_script(nonce)], check=False,
                                  stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
                                  errors="replace", timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            return parse_facts(platform.system(), platform.machine(), "", [])
        return parse_probe_output(done.stdout, nonce)["facts"]
    from hermes_platform.host import facts as host

    ram, arch = host.ram_total_bytes(), host.native_arch()
    return normalize_facts({
        "os": "Windows", "arch": _ARCH_NAMES.get(arch, arch), "cpu": host.cpu_model(), "cores": os.cpu_count(),
        "memory_gb": round(ram / 2**30) if ram else 0, "gpus": [gpu.name for gpu in host.nvidia_gpus()],
    })


def hardware_summary(facts: Optional[Mapping[str, Any]]) -> str:
    """``Linux arm64, Cortex-X925, 20 cores, 122 GB memory, GPU: NVIDIA GB10 (shared memory)`` (<= 400 chars)."""
    known = normalize_facts(facts)
    gpus = known.get("gpus") or []
    counted = [f"{gpus.count(name)}x {name}" if gpus.count(name) > 1 else name for name in dict.fromkeys(gpus)]
    parts = [
        " ".join(known[name] for name in ("os", "arch") if name in known),
        known.get("cpu", ""),
        f"{known['cores']} cores" if "cores" in known else "",
        f"{known['memory_gb']} GB memory" if "memory_gb" in known else "",
        f"GPU: {' + '.join(counted)}" if counted else "",
    ]
    return ", ".join(part for part in parts if part)[:_HARDWARE_SUMMARY_MAX]
