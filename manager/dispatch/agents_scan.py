"""Read-only agent/model scanner, Browse validator, and host config generator (X8 / C1)."""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import datetime as dt
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import time
from typing import Any, Callable, Mapping, Sequence
import urllib.error
import urllib.parse
import urllib.request

from . import (
    DEFAULT_HUB_CONFIG_PATH,
    DEFAULT_LANES_PATH,
    HUB_ROOT,
    SCHEMAS_DIR,
)
from .registry import is_pseudo_lane
from .schema import load_schema, validate_against_schema

SHIM_EXTENSIONS = frozenset({".cmd", ".bat", ".ps1"})
AGENT_PRODUCTS = ("claude", "codex", "agy", "vibe")
ALL_PRODUCTS = ("claude", "codex", "agy", "vibe", "ollama")
DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"
BROWSE_TIMEOUT_S = 120.0
DEFAULT_PROBE_TIMEOUT_S = 15.0
DEFAULT_HTTP_TIMEOUT_S = 3.0
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

PRODUCT_ALIASES: dict[str, str] = {
    "claude": "claude",
    "claude-code": "claude",
    "claude_code": "claude",
    "claude code": "claude",
    "codex": "codex",
    "openai-codex": "codex",
    "agy": "agy",
    "antigravity": "agy",
    "vibe": "vibe",
    "mistral-vibe": "vibe",
    "mistral_vibe": "vibe",
    "mistral vibe": "vibe",
    "ollama": "ollama",
}

PRODUCT_SPECS: dict[str, dict[str, Any]] = {
    "claude": {
        "display_name": "Claude Code",
        "exe_stem": "claude",
        "usable_as": "both",
        "expected_tokens": ("claude", "claude code"),
        "winget_keywords": ("anthropic", "claude"),
        "default_lanes": ("sonnet",),
    },
    "codex": {
        "display_name": "Codex",
        "exe_stem": "codex",
        "usable_as": "both",
        "expected_tokens": ("codex",),
        "winget_keywords": ("openai", "codex"),
        "default_lanes": ("luna", "terra-medium", "terra", "terra-xhigh"),
    },
    "agy": {
        "display_name": "Antigravity",
        "exe_stem": "agy",
        "usable_as": "worker_lane",
        "expected_tokens": ("agy", "antigravity"),
        "winget_keywords": ("google", "antigravity"),
        "default_lanes": ("hydrogen-high",),
    },
    "vibe": {
        "display_name": "Mistral Vibe",
        "exe_stem": "vibe",
        "usable_as": "worker_lane",
        "expected_tokens": ("vibe", "mistral vibe"),
        "winget_keywords": ("mistral", "vibe"),
        "default_lanes": ("mistral.extract", "mistral.analyze", "mistral.review"),
    },
    "ollama": {
        "display_name": "Ollama",
        "exe_stem": "ollama",
        "usable_as": "both",
        "expected_tokens": ("ollama",),
        "winget_keywords": ("ollama",),
        "default_lanes": (),
    },
}

VERSION_RE = re.compile(r"\bv?(\d+\.\d+(?:\.\d+)*(?:[-+._][A-Za-z0-9]+)*)\b")
BARE_VERSION_RE = re.compile(r"^\s*v?\d+\.\d+(?:\.\d+)*(?:[-+._][A-Za-z0-9]+)*\s*$")

CommandRunner = Callable[[Sequence[str], float], tuple[int, str, str]]
HttpGetJson = Callable[[str, float], dict[str, Any]]


@dataclass(frozen=True)
class DiscoveryResult:
    """Result of locating an agent or tool executable without accepting shims."""

    product: str
    path: str | None
    source: str | None
    rejected_shims: tuple[str, ...]
    searched_locations: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def normalize_product(product: str) -> str | None:
    """Normalize product aliases to a canonical product identifier."""
    key = product.strip().lower()
    return PRODUCT_ALIASES.get(key)


def _is_shim(path: Path) -> bool:
    return path.suffix.lower() in SHIM_EXTENSIONS


def _is_exe(path: Path) -> bool:
    return path.suffix.lower() == ".exe"


def _default_command_runner(cmd: Sequence[str], timeout_s: float) -> tuple[int, str, str]:
    proc = subprocess.run(
        list(cmd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_s,
        check=False,
    )
    return int(proc.returncode), proc.stdout or "", proc.stderr or ""


def validate_loopback_ollama_url(url: str) -> str:
    """Ensure the Ollama endpoint is HTTP on a loopback host only."""
    parsed = urllib.parse.urlparse(url.strip())
    if parsed.scheme.lower() != "http":
        raise ValueError(f"Ollama URL must use http:// on loopback, got scheme {parsed.scheme!r}")
    host = (parsed.hostname or "").lower()
    if host not in LOOPBACK_HOSTS:
        raise ValueError(f"Refusing non-loopback Ollama host {host!r}; loopback only is allowed")
    return url.strip().rstrip("/")


def _default_http_get_json(url: str, timeout_s: float) -> dict[str, Any]:
    validated = validate_loopback_ollama_url(url)
    req = urllib.request.Request(validated, method="GET")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout_s) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object from {validated}, got {type(data).__name__}")
    return data


def _extract_version(output: str) -> str | None:
    text = output.strip()
    if not text:
        return None
    for line in text.splitlines():
        m = VERSION_RE.search(line)
        if m:
            return m.group(1)
    return text.splitlines()[0].strip()


def _iter_shallow_files(
    root: Path,
    target_names_lower: set[str],
    *,
    max_depth: int = 3,
) -> list[Path]:
    """Find files matching target_names_lower up to max_depth using os.scandir only."""
    matches: list[Path] = []
    if not root.is_dir():
        return matches

    def _walk(current: Path, depth: int) -> None:
        try:
            with os.scandir(current) as entries:
                subdirs: list[Path] = []
                for entry in entries:
                    try:
                        if entry.is_file(follow_symlinks=False):
                            if entry.name.lower() in target_names_lower:
                                matches.append(Path(entry.path))
                        elif depth < max_depth and entry.is_dir(follow_symlinks=False):
                            subdirs.append(Path(entry.path))
                    except OSError:
                        continue
        except OSError:
            return
        for sub in sorted(subdirs, key=lambda p: p.name.lower()):
            _walk(sub, depth + 1)

    _walk(root, 0)
    return matches


def _known_install_candidates(
    product: str,
    env: Mapping[str, str],
) -> tuple[list[tuple[str, Path]], list[str]]:
    """Build ordered candidate executable paths in known install folders."""
    spec = PRODUCT_SPECS[product]
    stem = spec["exe_stem"]
    exe_name = f"{stem}.exe"
    target_names = {exe_name.lower()} | {f"{stem}{ext}".lower() for ext in SHIM_EXTENSIONS}

    candidates: list[tuple[str, Path]] = []
    searched: list[str] = []

    appdata = env.get("APPDATA", "").strip()
    localappdata = env.get("LOCALAPPDATA", "").strip()
    userprofile = env.get("USERPROFILE", "").strip()

    # 1) %APPDATA%\npm\node_modules
    if appdata:
        npm_modules = Path(appdata) / "npm" / "node_modules"
        searched.append(str(npm_modules))
        if product == "claude":
            candidates.append(("npm", npm_modules / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"))
        elif product == "codex":
            codex_pkg = npm_modules / "@openai" / "codex"
            if codex_pkg.is_dir():
                for found in sorted(codex_pkg.glob("**/bin/codex.exe")):
                    candidates.append(("npm", found))
        else:
            if npm_modules.is_dir():
                for found in _iter_shallow_files(npm_modules, target_names, max_depth=3):
                    candidates.append(("npm", found))

    # 2) WinGet packages (%LOCALAPPDATA%\Microsoft\WinGet\Packages)
    if localappdata:
        winget_root = Path(localappdata) / "Microsoft" / "WinGet" / "Packages"
        searched.append(str(winget_root))
        if winget_root.is_dir():
            keywords = tuple(k.lower() for k in spec["winget_keywords"])
            try:
                with os.scandir(winget_root) as pkg_entries:
                    pkg_dirs = sorted(
                        (
                            Path(e.path)
                            for e in pkg_entries
                            if e.is_dir(follow_symlinks=False)
                            and any(kw in e.name.lower() for kw in keywords)
                        ),
                        key=lambda p: p.name.lower(),
                    )
            except OSError:
                pkg_dirs = []
            for pkg_dir in pkg_dirs:
                for found in _iter_shallow_files(pkg_dir, target_names, max_depth=3):
                    candidates.append(("winget", found))

    # 3) %LOCALAPPDATA%\Programs and standard per-user bin folders
    if localappdata:
        programs_dir = Path(localappdata) / "Programs"
        searched.append(str(programs_dir))
        if product == "claude":
            candidates.append(("localappdata_programs", programs_dir / "Claude" / "claude.exe"))
        elif product == "codex":
            candidates.append(("localappdata_programs", programs_dir / "OpenAI" / "Codex" / "bin" / "codex.exe"))
        elif product == "agy":
            candidates.append(("localappdata", Path(localappdata) / "agy" / "bin" / "agy.exe"))
            candidates.append(("localappdata_programs", programs_dir / "agy" / "bin" / "agy.exe"))
        elif product == "ollama":
            candidates.append(("localappdata_programs", programs_dir / "Ollama" / "ollama.exe"))

        if programs_dir.is_dir():
            for found in _iter_shallow_files(programs_dir, target_names, max_depth=3):
                candidates.append(("localappdata_programs", found))

    if userprofile:
        local_bin = Path(userprofile) / ".local" / "bin"
        searched.append(str(local_bin))
        for ext in (".exe", ".cmd", ".bat", ".ps1"):
            candidates.append(("user_local_bin", local_bin / f"{stem}{ext}"))

    return candidates, searched


def discover_executable(
    product: str,
    *,
    config_executables: Mapping[str, Any] | None = None,
    extra_dirs: Sequence[str | Path] = (),
    env: Mapping[str, str] | None = None,
) -> DiscoveryResult:
    """Locate a native .exe for product using hub executable() search order, rejecting shims."""
    canonical = normalize_product(product)
    if canonical is None:
        raise ValueError(f"Unsupported product {product!r}")

    active_env = os.environ if env is None else env
    stem = PRODUCT_SPECS[canonical]["exe_stem"]
    rejected_shims: list[str] = []
    rejected_shims_norm: set[str] = set()
    searched_locations: list[str] = []

    def _record_shim(p: Path) -> None:
        text = str(p)
        norm = os.path.normcase(text)
        if norm not in rejected_shims_norm:
            rejected_shims_norm.add(norm)
            rejected_shims.append(text)

    def _check_candidate(path: Path, source: str) -> DiscoveryResult | None:
        if _is_shim(path):
            if path.is_file():
                _record_shim(path)
            return None
        if _is_exe(path) and path.is_file():
            return DiscoveryResult(
                product=canonical,
                path=str(path),
                source=source,
                rejected_shims=tuple(rejected_shims),
                searched_locations=tuple(searched_locations),
            )
        return None

    # 1. Path saved in config
    if config_executables and isinstance(config_executables.get(canonical), str):
        raw_cfg = config_executables[canonical].strip()
        if raw_cfg:
            cfg_path = Path(raw_cfg)
            searched_locations.append(f"config:{cfg_path}")
            hit = _check_candidate(cfg_path, "config")
            if hit is not None:
                return hit

    # 2. User-supplied search folders ("Add folder to search")
    for raw_dir in extra_dirs:
        folder = Path(raw_dir)
        searched_locations.append(f"extra_dir:{folder}")
        for base in (folder, folder / "bin"):
            hit = _check_candidate(base / f"{stem}.exe", "search_dir")
            if hit is not None:
                return hit
            for ext in sorted(SHIM_EXTENSIONS):
                _check_candidate(base / f"{stem}{ext}", "search_dir")

    # 3. Known install folders
    candidates, folder_labels = _known_install_candidates(canonical, active_env)
    searched_locations.extend(folder_labels)
    seen_paths: set[str] = set()
    for source, cand in candidates:
        norm = os.path.normcase(str(cand))
        if norm in seen_paths:
            continue
        seen_paths.add(norm)
        hit = _check_candidate(cand, source)
        if hit is not None:
            return hit

    # 4. PATH directories (checking .exe explicitly and logging rejected shims)
    path_env = active_env.get("PATH", "")
    searched_locations.append("PATH")
    for entry in path_env.split(os.pathsep):
        cleaned = entry.strip().strip('"')
        if not cleaned:
            continue
        p_dir = Path(cleaned)
        hit = _check_candidate(p_dir / f"{stem}.exe", "path")
        if hit is not None:
            return hit
        for ext in sorted(SHIM_EXTENSIONS):
            _check_candidate(p_dir / f"{stem}{ext}", "path")

    # Fallback shutil.which with explicit PATH (for Windows App Execution Aliases)
    which_exe = shutil.which(f"{stem}.exe", path=path_env)
    if which_exe:
        hit = _check_candidate(Path(which_exe), "path")
        if hit is not None:
            return hit
    which_any = shutil.which(stem, path=path_env)
    if which_any:
        _check_candidate(Path(which_any), "path")

    return DiscoveryResult(
        product=canonical,
        path=None,
        source=None,
        rejected_shims=tuple(rejected_shims),
        searched_locations=tuple(searched_locations),
    )


def _check_signed_in(
    product: str,
    exe_path: str,
    *,
    timeout_s: float,
    runner: CommandRunner,
) -> tuple[str, str]:
    """Query sign-in state via confirmed CLI commands only; never read credential files."""
    if product == "claude":
        try:
            rc, stdout, stderr = runner([exe_path, "auth", "status"], timeout_s)
        except (subprocess.TimeoutExpired, OSError):
            return "unknown", "claude auth status failed or timed out"
        combined = (stdout or stderr).strip()
        if stdout.strip().startswith("{"):
            try:
                payload = json.loads(stdout.strip())
                if isinstance(payload, dict) and "loggedIn" in payload:
                    if bool(payload["loggedIn"]):
                        return "signed_in", "claude auth status: loggedIn=true"
                    return "not_signed_in", "claude auth status: loggedIn=false"
            except ValueError:
                pass
        lower = combined.lower()
        if "not logged in" in lower or "logged out" in lower:
            return "not_signed_in", "claude auth status reported not logged in"
        if rc == 0 and "logged in" in lower:
            return "signed_in", "claude auth status reported logged in"
        return "unknown", "claude auth status output unconfirmed"

    if product == "codex":
        try:
            rc, stdout, stderr = runner([exe_path, "login", "status"], timeout_s)
        except (subprocess.TimeoutExpired, OSError):
            return "unknown", "codex login status failed or timed out"
        combined = f"{stdout}\n{stderr}".strip()
        lower = combined.lower()
        if "not logged in" in lower or "logged out" in lower:
            return "not_signed_in", "codex login status reported not logged in"
        if rc == 0 and "logged in" in lower:
            return "signed_in", "codex login status reported logged in"
        return "unknown", "codex login status output unconfirmed"

    return "unknown", "no confirmed sign-in status command"


def _probe_version(
    exe_path: str,
    *,
    timeout_s: float,
    runner: CommandRunner,
) -> tuple[str | None, str, str | None]:
    """Run `<exe> --version` and return (parsed_version, raw_output, error)."""
    try:
        rc, stdout, stderr = runner([exe_path, "--version"], timeout_s)
    except subprocess.TimeoutExpired:
        return None, "", f"--version timed out after {timeout_s:g}s"
    except OSError as exc:
        return None, "", f"--version failed: {exc}"

    raw = (stdout or stderr or "").strip()
    if rc != 0:
        return _extract_version(raw), raw, f"--version exited with code {rc}"
    return _extract_version(raw), raw, None


def probe_ollama(
    *,
    config_executables: Mapping[str, Any] | None = None,
    extra_dirs: Sequence[str | Path] = (),
    env: Mapping[str, str] | None = None,
    ollama_url: str = DEFAULT_OLLAMA_URL,
    cli_timeout_s: float = DEFAULT_PROBE_TIMEOUT_S,
    http_timeout_s: float = DEFAULT_HTTP_TIMEOUT_S,
    runner: CommandRunner | None = None,
    http_get_json: HttpGetJson | None = None,
    has_localscout: bool = False,
) -> dict[str, Any]:
    """Scan Ollama CLI version and loopback /api/version and /api/tags."""
    base_url = validate_loopback_ollama_url(ollama_url)
    active_runner = runner or _default_command_runner
    active_http = http_get_json or _default_http_get_json

    disc = discover_executable(
        "ollama",
        config_executables=config_executables,
        extra_dirs=extra_dirs,
        env=env,
    )
    client_version: str | None = None
    version_output = ""
    cli_error: str | None = None
    if disc.path is not None:
        client_version, version_output, cli_error = _probe_version(
            disc.path,
            timeout_s=cli_timeout_s,
            runner=active_runner,
        )

    server_version: str | None = None
    running = False
    http_error: str | None = None
    tags: list[dict[str, Any]] = []

    try:
        ver_payload = active_http(f"{base_url}/api/version", http_timeout_s)
        if isinstance(ver_payload.get("version"), str):
            server_version = ver_payload["version"]
        running = True
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        http_error = f"{type(exc).__name__}: {exc}"

    if running:
        try:
            tags_payload = active_http(f"{base_url}/api/tags", http_timeout_s)
            raw_models = tags_payload.get("models")
            if isinstance(raw_models, list):
                tag_usable_as = "both" if has_localscout else "thinking_model"
                for item in raw_models:
                    if not isinstance(item, dict):
                        continue
                    details = item.get("details") if isinstance(item.get("details"), dict) else {}
                    families = details.get("families") if isinstance(details.get("families"), list) else []
                    family = details.get("family") or (families[0] if families else None)
                    quant = details.get("quantization_level") or details.get("quantisation")
                    name = item.get("name") or item.get("model")
                    if not name:
                        continue
                    tags.append(
                        {
                            "name": str(name),
                            "size": item.get("size"),
                            "family": family,
                            "quantisation": quant,
                            "parameter_size": details.get("parameter_size"),
                            "usable_as": tag_usable_as,
                        }
                    )
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            http_error = f"tags query failed: {type(exc).__name__}: {exc}"

    return {
        "product": "ollama",
        "display_name": "Ollama",
        "installed": disc.path is not None,
        "running": running,
        "path": disc.path,
        "source": disc.source,
        "client_version": client_version,
        "server_version": server_version,
        "version": server_version or client_version,
        "version_output": version_output,
        "usable_as": "both" if has_localscout else "thinking_model",
        "endpoint": base_url,
        "tags": tags,
        "rejected_shims": list(disc.rejected_shims),
        "cli_error": cli_error,
        "http_error": http_error,
    }


def _detect_local_roots(
    hub_root: Path,
    state_root: str,
    *,
    localscout_root_override: str | Path | None = None,
    vibe_root_override: str | Path | None = None,
) -> tuple[str | None, str | None]:
    """Detect LocalScout and vibe-worker directories on disk without hardcoding user names."""
    ls_root: str | None = None
    if localscout_root_override is not None:
        cand = Path(localscout_root_override)
        if cand.is_dir():
            ls_root = str(cand)
    else:
        for cand in (
            Path(state_root) / "LocalScout",
            hub_root.parent.parent / "LocalScout",
            hub_root.parent / "LocalScout",
        ):
            if cand.is_dir() and ((cand / "localscout_cli.py").is_file() or (cand / "scout_runtime").is_dir()):
                ls_root = str(cand)
                break

    vb_root: str | None = None
    if vibe_root_override is not None:
        cand = Path(vibe_root_override)
        if cand.is_dir():
            vb_root = str(cand)
    else:
        vibe_candidates: list[Path] = []
        if ls_root is not None:
            vibe_candidates.append(Path(ls_root) / "integrations" / "vibe-worker")
        vibe_candidates.append(Path(state_root) / "vibe-worker")
        for cand in vibe_candidates:
            if cand.is_dir() and (cand / "vibe_worker").is_dir():
                vb_root = str(cand)
                break

    return ls_root, vb_root


def _load_json_optional(path: Path | None) -> dict[str, Any]:
    if path is None or not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def scan_agents(
    *,
    hub_config_path: Path | None = DEFAULT_HUB_CONFIG_PATH,
    hub_config: Mapping[str, Any] | None = None,
    lanes_path: Path | None = DEFAULT_LANES_PATH,
    extra_dirs: Sequence[str | Path] = (),
    env: Mapping[str, str] | None = None,
    ollama_url: str = DEFAULT_OLLAMA_URL,
    cli_timeout_s: float = DEFAULT_PROBE_TIMEOUT_S,
    http_timeout_s: float = DEFAULT_HTTP_TIMEOUT_S,
    runner: CommandRunner | None = None,
    http_get_json: HttpGetJson | None = None,
    hub_root: Path = HUB_ROOT,
    state_root_override: str | Path | None = None,
    localscout_root_override: str | Path | None = None,
    vibe_root_override: str | Path | None = None,
) -> dict[str, Any]:
    """Run a read-only scan of agent programs and Ollama loopback models."""
    active_env = os.environ if env is None else env
    active_runner = runner or _default_command_runner
    cfg = dict(hub_config) if hub_config is not None else _load_json_optional(hub_config_path)
    config_executables = cfg.get("executables") if isinstance(cfg.get("executables"), dict) else {}
    lanes_data = _load_json_optional(lanes_path)

    computer_name = active_env.get("COMPUTERNAME") or socket.gethostname() or "unknown"
    state_root = (
        str(state_root_override)
        if state_root_override is not None
        else (
            str(hub_root.parent.parent)
            if hub_root.parent.name.lower() == "tools"
            else str(hub_root.parent / "state")
        )
    )
    localscout_root, vibe_root = _detect_local_roots(
        hub_root,
        state_root,
        localscout_root_override=localscout_root_override,
        vibe_root_override=vibe_root_override,
    )

    # Map provider -> configured hub lanes if config.json has them
    provider_lanes: dict[str, list[str]] = {p: [] for p in AGENT_PRODUCTS}
    if isinstance(cfg.get("lanes"), dict):
        for lane_id, lane_spec in cfg["lanes"].items():
            if isinstance(lane_spec, dict):
                prov = lane_spec.get("provider")
                if prov in provider_lanes:
                    provider_lanes[prov].append(lane_id)

    agents: dict[str, dict[str, Any]] = {}
    for product in AGENT_PRODUCTS:
        spec = PRODUCT_SPECS[product]
        disc = discover_executable(
            product,
            config_executables=config_executables,
            extra_dirs=extra_dirs,
            env=active_env,
        )
        version: str | None = None
        version_output = ""
        version_error: str | None = None
        signed_in = "unknown"
        sign_in_detail = "not installed"

        if disc.path is not None:
            version, version_output, version_error = _probe_version(
                disc.path,
                timeout_s=cli_timeout_s,
                runner=active_runner,
            )
            signed_in, sign_in_detail = _check_signed_in(
                product,
                disc.path,
                timeout_s=cli_timeout_s,
                runner=active_runner,
            )

        lanes = provider_lanes.get(product) or list(spec["default_lanes"])
        agents[product] = {
            "product": product,
            "display_name": spec["display_name"],
            "installed": disc.path is not None,
            "path": disc.path,
            "source": disc.source,
            "version": version,
            "version_output": version_output,
            "version_error": version_error,
            "signed_in": signed_in,
            "sign_in_detail": sign_in_detail,
            "usable_as": spec["usable_as"],
            "lanes": lanes,
            "rejected_shims": list(disc.rejected_shims),
        }

    ollama = probe_ollama(
        config_executables=config_executables,
        extra_dirs=extra_dirs,
        env=active_env,
        ollama_url=ollama_url,
        cli_timeout_s=cli_timeout_s,
        http_timeout_s=http_timeout_s,
        runner=active_runner,
        http_get_json=http_get_json,
        has_localscout=localscout_root is not None,
    )

    result: dict[str, Any] = {
        "schema": "dispatch.agents_scan.v1",
        "scanned_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "computer_name": computer_name,
        "host_name": computer_name.strip().lower() or "unknown",
        "search_dirs": [str(Path(d)) for d in extra_dirs],
        "agents": agents,
        "ollama": ollama,
        "localscout_root": localscout_root,
        "vibe_root": vibe_root,
    }

    if lanes_data:
        host_cfg = build_host_config(
            result,
            hub_root=hub_root,
            state_root=state_root,
        )
        result["lanes"] = evaluate_lane_availability(
            result,
            lanes_data=lanes_data,
            hub_config=cfg,
            host_config=host_cfg,
        )

    return result


def validate_executable(
    exe_path: str | Path,
    product: str,
    *,
    timeout_s: float = BROWSE_TIMEOUT_S,
    runner: CommandRunner | None = None,
) -> dict[str, Any]:
    """Validate a user-browsed executable for Browse: .exe only, <=120s, output names product."""
    canonical = normalize_product(product)
    raw_input = str(exe_path).strip()
    if canonical is None:
        return {
            "ok": False,
            "product": product,
            "path": raw_input,
            "version": None,
            "output": "",
            "reason": f"Unknown expected product {product!r}",
        }

    if not raw_input:
        return {
            "ok": False,
            "product": canonical,
            "path": raw_input,
            "version": None,
            "output": "",
            "reason": "No executable path provided",
        }

    path = Path(raw_input)
    if not path.exists():
        return {
            "ok": False,
            "product": canonical,
            "path": str(path),
            "version": None,
            "output": "",
            "reason": f"File does not exist: {path}",
        }
    if not path.is_file():
        return {
            "ok": False,
            "product": canonical,
            "path": str(path),
            "version": None,
            "output": "",
            "reason": f"Path is not a file: {path}",
        }

    suffix = path.suffix.lower()
    if suffix in SHIM_EXTENSIONS:
        return {
            "ok": False,
            "product": canonical,
            "path": str(path),
            "version": None,
            "output": "",
            "reason": f"Rejected {suffix} shim; expected a native .exe executable",
        }
    if suffix != ".exe":
        return {
            "ok": False,
            "product": canonical,
            "path": str(path),
            "version": None,
            "output": "",
            "reason": f"File must be an .exe executable (got {suffix or 'no extension'})",
        }

    active_runner = runner or _default_command_runner
    started = time.monotonic()
    try:
        rc, stdout, stderr = active_runner([str(path), "--version"], timeout_s)
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "product": canonical,
            "path": str(path),
            "version": None,
            "output": "",
            "reason": f"--version did not finish within {timeout_s:g}s",
        }
    except OSError as exc:
        return {
            "ok": False,
            "product": canonical,
            "path": str(path),
            "version": None,
            "output": "",
            "reason": f"Failed to run executable: {exc}",
        }

    output = "\n".join(part for part in (stdout.strip(), stderr.strip()) if part).strip()
    if rc != 0:
        return {
            "ok": False,
            "product": canonical,
            "path": str(path),
            "version": None,
            "output": output,
            "reason": f"--version exited with code {rc}: {output or 'no output'}",
        }

    tokens = tuple(t.lower() for t in PRODUCT_SPECS[canonical]["expected_tokens"])
    lower_out = output.lower()
    matched = any(tok in lower_out for tok in tokens)

    # Antigravity CLI (`agy.exe --version` -> "1.5.9") emits a bare version string;
    # verify product identity via `--help` within the remaining 120s budget.
    if not matched and canonical == "agy" and BARE_VERSION_RE.fullmatch(output):
        remaining = max(1.0, timeout_s - (time.monotonic() - started))
        try:
            h_rc, h_out, h_err = active_runner([str(path), "--help"], remaining)
            help_text = "\n".join(part for part in (h_out.strip(), h_err.strip()) if part).strip()
            if h_rc == 0 and any(tok in help_text.lower() for tok in tokens):
                matched = True
        except (subprocess.TimeoutExpired, OSError):
            pass

    if not matched:
        return {
            "ok": False,
            "product": canonical,
            "path": str(path),
            "version": _extract_version(output),
            "output": output,
            "reason": f"--version output {output!r} does not name expected product {canonical!r}",
        }

    return {
        "ok": True,
        "product": canonical,
        "path": str(path.resolve()),
        "version": _extract_version(output),
        "output": output,
        "reason": None,
    }


def build_executables_block(scan_result: Mapping[str, Any]) -> dict[str, str]:
    """Build the config.json `executables` mapping from discovered native executables."""
    executables: dict[str, str] = {}
    agents = scan_result.get("agents") or {}
    for product in AGENT_PRODUCTS:
        info = agents.get(product)
        if isinstance(info, Mapping) and info.get("installed") and info.get("path"):
            executables[product] = str(info["path"])
    return executables


def build_host_config(
    scan_result: Mapping[str, Any],
    *,
    host_name: str | None = None,
    computer_name: str | None = None,
    state_root: str | Path | None = None,
    hub_root: str | Path = HUB_ROOT,
    peer_ledgers: Sequence[str] = (),
) -> dict[str, Any]:
    """Construct a dispatch.host.v1 object from scan results."""
    raw_comp = (computer_name or str(scan_result.get("computer_name") or "UNKNOWN")).strip()
    resolved_name = (host_name or str(scan_result.get("host_name") or raw_comp.lower())).strip().lower()
    if not resolved_name:
        resolved_name = "unknown"

    hub_root_path = Path(hub_root)
    resolved_state_root = (
        str(state_root)
        if state_root is not None
        else (
            str(hub_root_path.parent.parent)
            if hub_root_path.parent.name.lower() == "tools"
            else str(hub_root_path.parent / "state")
        )
    )

    localscout_root = scan_result.get("localscout_root")
    vibe_root = scan_result.get("vibe_root")
    vibe_agent = (scan_result.get("agents") or {}).get("vibe") or {}
    vibe_installed = bool(vibe_agent.get("installed"))

    launchers: list[str] = ["hub"]
    if localscout_root:
        launchers.append("localscout")
    if vibe_root and vibe_installed:
        launchers.append("vibe")

    host_cfg = {
        "schema": "dispatch.host.v1",
        "name": resolved_name,
        "computer_names": [raw_comp] if raw_comp else [resolved_name.upper()],
        "state_root": resolved_state_root,
        "hub_root": str(hub_root_path),
        "launchers": launchers,
        "localscout_root": localscout_root,
        "vibe_root": vibe_root,
        "peer_ledgers": list(peer_ledgers),
    }

    host_schema = load_schema("host.v1.json", schemas_dir=SCHEMAS_DIR)
    errs = validate_against_schema(host_cfg, host_schema, path=f"hosts/{resolved_name}.json")
    if errs:
        raise ValueError(f"Generated host config failed host.v1.json validation: {'; '.join(errs)}")
    return host_cfg


def evaluate_lane_availability(
    scan_result: Mapping[str, Any],
    *,
    lanes_data: Mapping[str, Any],
    hub_config: Mapping[str, Any],
    host_config: Mapping[str, Any],
) -> dict[str, dict[str, Any]]:
    """Evaluate every lane in lanes.json and mark lanes with missing programs as `not_on_host`."""
    agents = scan_result.get("agents") or {}
    host_name = str(host_config.get("name", ""))
    host_launchers = set(host_config.get("launchers") or ())
    hub_lanes = hub_config.get("lanes") if isinstance(hub_config.get("lanes"), Mapping) else {}

    availability: dict[str, dict[str, Any]] = {}
    for lane_id, spec in (lanes_data.get("lanes") or {}).items():
        if not isinstance(spec, Mapping):
            continue
        if is_pseudo_lane(dict(spec)):
            availability[lane_id] = {
                "lane": lane_id,
                "pseudo": spec["pseudo"],
                "available_on_host": True,
                "status": "available",
                "reason": None,
            }
            continue

        launcher = str(spec.get("launcher") or "")
        allowed_hosts = spec.get("hosts")
        reason: str | None = None

        if allowed_hosts is not None and host_name not in allowed_hosts:
            reason = f"not_on_host: host={host_name} not in allowed hosts {list(allowed_hosts)}"
        elif launcher not in host_launchers:
            reason = f"not_on_host: launcher={launcher} unavailable on {host_name}"
        elif launcher == "hub":
            hub_lane_id = str(spec.get("hub_lane") or lane_id)
            hub_lane_spec = hub_lanes.get(hub_lane_id) if isinstance(hub_lanes, Mapping) else None
            provider = str(hub_lane_spec.get("provider")) if isinstance(hub_lane_spec, Mapping) and hub_lane_spec.get("provider") else None
            if provider is None:
                # Fallback from family name when hub_config does not define the lane
                family_map = {"anthropic": "claude", "openai": "codex", "google": "agy"}
                provider = family_map.get(str(spec.get("family") or ""))
            if not provider or not (agents.get(provider) or {}).get("installed"):
                reason = f"not_on_host: missing executable for provider {provider or 'unknown'}"
        elif launcher == "vibe":
            if not (agents.get("vibe") or {}).get("installed"):
                reason = "not_on_host: missing executable for vibe"
        elif launcher == "localscout":
            if not host_config.get("localscout_root"):
                reason = "not_on_host: localscout_root missing"

        available = reason is None
        availability[lane_id] = {
            "lane": lane_id,
            "launcher": launcher,
            "pool": spec.get("pool"),
            "state": spec.get("state"),
            "available_on_host": available,
            "status": "available" if available else "not_on_host",
            "reason": reason,
        }

    return availability


def _build_config_json(
    out_config_path: Path,
    *,
    executables: Mapping[str, str],
    base_hub_config: Mapping[str, Any],
    state_root: str,
) -> dict[str, Any]:
    """Create or update config.json with generated executables block."""
    if out_config_path.is_file():
        existing = _load_json_optional(out_config_path)
    else:
        existing = dict(base_hub_config) if base_hub_config else {}

    cfg: dict[str, Any] = dict(existing)
    cfg.setdefault("default_workspace", state_root)
    if not out_config_path.is_file():
        cfg["default_workspace"] = state_root
    cfg.setdefault("default_lane", "hydrogen-high")
    cfg.setdefault("default_timeout", 1800)
    cfg["executables"] = dict(executables)
    if "lanes" not in cfg or not isinstance(cfg.get("lanes"), dict):
        cfg["lanes"] = dict(base_hub_config.get("lanes") or {})
    return cfg


def generate_configs(
    out_dir: Path,
    *,
    scan_result: Mapping[str, Any] | None = None,
    hub_config_path: Path | None = DEFAULT_HUB_CONFIG_PATH,
    hub_config: Mapping[str, Any] | None = None,
    lanes_path: Path | None = DEFAULT_LANES_PATH,
    lanes_data: Mapping[str, Any] | None = None,
    extra_dirs: Sequence[str | Path] = (),
    env: Mapping[str, str] | None = None,
    ollama_url: str = DEFAULT_OLLAMA_URL,
    host_name: str | None = None,
    computer_name: str | None = None,
    state_root: str | Path | None = None,
    hub_root: Path = HUB_ROOT,
    localscout_root_override: str | Path | None = None,
    vibe_root_override: str | Path | None = None,
    peer_ledgers: Sequence[str] = (),
    runner: CommandRunner | None = None,
    http_get_json: HttpGetJson | None = None,
) -> dict[str, Any]:
    """Generate hosts/<computer>.json and config.json executables block under out_dir."""
    cfg_base = dict(hub_config) if hub_config is not None else _load_json_optional(hub_config_path)
    lanes_base = dict(lanes_data) if lanes_data is not None else _load_json_optional(lanes_path)

    if scan_result is None:
        active_scan = scan_agents(
            hub_config_path=hub_config_path,
            hub_config=cfg_base,
            lanes_path=None,
            extra_dirs=extra_dirs,
            env=env,
            ollama_url=ollama_url,
            runner=runner,
            http_get_json=http_get_json,
            hub_root=hub_root,
            state_root_override=state_root,
            localscout_root_override=localscout_root_override,
            vibe_root_override=vibe_root_override,
        )
    else:
        active_scan = dict(scan_result)

    host_cfg = build_host_config(
        active_scan,
        host_name=host_name,
        computer_name=computer_name,
        state_root=state_root,
        hub_root=hub_root,
        peer_ledgers=peer_ledgers,
    )
    executables = build_executables_block(active_scan)
    lane_availability = (
        evaluate_lane_availability(
            active_scan,
            lanes_data=lanes_base,
            hub_config=cfg_base,
            host_config=host_cfg,
        )
        if lanes_base
        else {}
    )
    active_scan["lanes"] = lane_availability

    out_path = Path(out_dir)
    hosts_out = out_path / "hosts"
    hosts_out.mkdir(parents=True, exist_ok=True)

    host_file = hosts_out / f"{host_cfg['name']}.json"
    host_file.write_text(json.dumps(host_cfg, indent=2) + "\n", encoding="utf-8")

    config_file = out_path / "config.json"
    generated_cfg = _build_config_json(
        config_file,
        executables=executables,
        base_hub_config=cfg_base,
        state_root=host_cfg["state_root"],
    )
    config_file.write_text(json.dumps(generated_cfg, indent=2) + "\n", encoding="utf-8")

    executables_file = out_path / "executables.json"
    executables_file.write_text(
        json.dumps({"executables": executables}, indent=2) + "\n",
        encoding="utf-8",
    )

    scan_file = out_path / "scan.json"
    scan_file.write_text(json.dumps(active_scan, indent=2) + "\n", encoding="utf-8")

    return {
        "schema": "dispatch.agents_generate.v1",
        "host_config": host_cfg,
        "executables": executables,
        "lanes": lane_availability,
        "files_written": [
            str(host_file),
            str(config_file),
            str(executables_file),
            str(scan_file),
        ],
        "scan": active_scan,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dispatch.agents_scan",
        description="Read-only agent and local model scanner, Browse validator, and host config generator.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def _add_scan_flags(p: argparse.ArgumentParser) -> None:
        p.add_argument("--hub-config", type=Path, default=DEFAULT_HUB_CONFIG_PATH, help="Path to worker-hub config.json.")
        p.add_argument("--lanes", type=Path, default=DEFAULT_LANES_PATH, help="Path to lanes.json.")
        p.add_argument(
            "--add-dir",
            "--search-dir",
            dest="add_dirs",
            action="append",
            default=[],
            help="Add a folder to search for agent executables (repeatable).",
        )
        p.add_argument("--ollama-url", default=DEFAULT_OLLAMA_URL, help="Loopback Ollama base URL.")
        p.add_argument("--timeout", type=float, default=DEFAULT_PROBE_TIMEOUT_S, help="CLI probe timeout in seconds.")

    scan_p = sub.add_parser("scan", help="Scan installed agent programs and Ollama loopback models.")
    _add_scan_flags(scan_p)

    val_p = sub.add_parser("validate", help="Validate a user-chosen executable for Browse.")
    val_p.add_argument("exe", help="Path to candidate .exe file.")
    val_p.add_argument("product", help="Expected product (claude, codex, agy, vibe, ollama).")
    val_p.add_argument("--timeout", type=float, default=BROWSE_TIMEOUT_S, help="Validation timeout in seconds (default 120).")

    gen_p = sub.add_parser("generate", help="Generate host config and config.json executables block.")
    _add_scan_flags(gen_p)
    gen_p.add_argument("--out", type=Path, required=True, help="Output directory (e.g. <install>/coordinator).")
    gen_p.add_argument("--host-name", default=None, help="Override host name (defaults to lowercase COMPUTERNAME).")
    gen_p.add_argument("--computer-name", default=None, help="Override computer name (defaults to COMPUTERNAME).")
    gen_p.add_argument("--state-root", default=None, help="Override state_root in generated host config.")
    gen_p.add_argument("--hub-root", type=Path, default=HUB_ROOT, help="Override hub_root in generated host config.")
    gen_p.add_argument("--peer-ledger", action="append", default=[], help="Peer ledger path (repeatable).")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "scan":
        try:
            payload = scan_agents(
                hub_config_path=args.hub_config,
                lanes_path=args.lanes,
                extra_dirs=args.add_dirs,
                ollama_url=args.ollama_url,
                cli_timeout_s=args.timeout,
            )
        except ValueError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
            return 2
        print(json.dumps(payload, indent=2))
        return 0

    if args.command == "validate":
        outcome = validate_executable(args.exe, args.product, timeout_s=args.timeout)
        print(json.dumps(outcome, indent=2))
        return 0 if outcome["ok"] else 1

    if args.command == "generate":
        try:
            payload = generate_configs(
                args.out,
                hub_config_path=args.hub_config,
                lanes_path=args.lanes,
                extra_dirs=args.add_dirs,
                ollama_url=args.ollama_url,
                host_name=args.host_name,
                computer_name=args.computer_name,
                state_root=args.state_root,
                hub_root=args.hub_root,
                peer_ledgers=args.peer_ledger,
            )
        except ValueError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
            return 2
        print(json.dumps(payload, indent=2))
        return 0

    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
