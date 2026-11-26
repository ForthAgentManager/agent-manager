"""Tests for templates/models.catalog.json, schemas/models.catalog.v1.json, and scripts/setup-fam.ps1."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from dispatch.schema import SchemaValidationError, validate_json

REPO_ROOT = Path(__file__).resolve().parents[2]
CATALOG_PATH = REPO_ROOT / "templates" / "models.catalog.json"
SCHEMAS_DIR = REPO_ROOT / "schemas"
SCHEMA_PATH = SCHEMAS_DIR / "models.catalog.v1.json"
SETUP_SCRIPT = REPO_ROOT / "scripts" / "setup-fam.ps1"


def _shell_binaries() -> list[tuple[str, str]]:
    shells: list[tuple[str, str]] = []
    for label, exe in (("pwsh", "pwsh"), ("powershell51", "powershell.exe")):
        resolved = shutil.which(exe)
        if resolved:
            shells.append((label, resolved))
    return shells


def _run_dry_run(shell_exe: str, extra_args: list[str]) -> tuple[subprocess.CompletedProcess[str], dict]:
    cmd = [
        shell_exe,
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(SETUP_SCRIPT),
        "-DryRun",
        *extra_args,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", check=False)
    assert proc.stdout.strip(), f"Expected JSON stdout from {shell_exe}; stderr={proc.stderr!r}"
    payload = json.loads(proc.stdout)
    return proc, payload


def test_models_catalog_matches_schema_and_expected_entries() -> None:
    assert CATALOG_PATH.is_file()
    assert SCHEMA_PATH.is_file()

    catalog = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))

    assert validate_json(catalog, "models.catalog.v1.json", schemas_dir=SCHEMAS_DIR) == []

    by_id = {entry["id"]: entry for entry in catalog["models"]}
    assert set(by_id) == {"qwen7b", "qwen14b", "qwen30b-moe"}
    assert by_id["qwen7b"]["ollama_tag"] == "qwen2.5-coder:7b"
    assert by_id["qwen7b"]["size_gb"] == pytest.approx(5.4)
    assert by_id["qwen14b"]["ollama_tag"] == "qwen2.5-coder:14b"
    assert by_id["qwen14b"]["size_gb"] == pytest.approx(9.0)
    assert by_id["qwen30b-moe"]["ollama_tag"] == "qwen3-coder:30b-a3b-q4_K_M"
    assert by_id["qwen30b-moe"]["size_gb"] == pytest.approx(18.5)

    expected_fields = {
        "id",
        "name",
        "ollama_tag",
        "size_gb",
        "min_vram_gb",
        "min_ram_gb",
        "license",
        "role",
        "notes",
    }
    for entry in catalog["models"]:
        assert expected_fields.issubset(entry.keys())

    try:
        import jsonschema  # type: ignore[import-untyped]
    except ImportError:
        jsonschema = None
    if jsonschema is not None:
        jsonschema.validate(instance=catalog, schema=schema)


def test_models_catalog_schema_rejects_invalid_instances() -> None:
    catalog = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))

    empty_models = dict(catalog, models=[])
    with pytest.raises(SchemaValidationError):
        validate_json(empty_models, "models.catalog.v1.json", schemas_dir=SCHEMAS_DIR)

    bad_entry = dict(catalog["models"][0])
    bad_entry.pop("ollama_tag")
    missing_tag = dict(catalog, models=[bad_entry])
    with pytest.raises(SchemaValidationError):
        validate_json(missing_tag, "models.catalog.v1.json", schemas_dir=SCHEMAS_DIR)


def test_both_powershell_shells_are_present() -> None:
    labels = {label for label, _ in _shell_binaries()}
    assert "pwsh" in labels
    assert "powershell51" in labels


@pytest.mark.parametrize("shell_label,shell_exe", _shell_binaries())
@pytest.mark.parametrize(
    "vram,ram,free_disk,expected_rec,expect_moe_compat",
    [
        (0, 16, 50, "qwen7b", False),
        (8, 16, 50, "qwen7b", False),
        (12, 16, 50, "qwen14b", False),
        (12, 32, 50, "qwen14b", True),
    ],
)
def test_setup_fam_dry_run_hardware_profiles(
    shell_label: str,
    shell_exe: str,
    vram: int,
    ram: int,
    free_disk: int,
    expected_rec: str,
    expect_moe_compat: bool,
) -> None:
    proc, data = _run_dry_run(
        shell_exe,
        [
            "-MockVramGb",
            str(vram),
            "-MockRamGb",
            str(ram),
            "-MockFreeDiskGb",
            str(free_disk),
        ],
    )
    assert proc.returncode == 0, f"{shell_label} failed: {proc.stderr}"
    for key in (
        "hardware",
        "prerequisites",
        "recommended_model",
        "selected_models",
        "disk_ok",
        "planned_actions",
        "local_config_preview",
    ):
        assert key in data

    assert data["hardware"]["vram_gb"] == vram
    assert data["hardware"]["ram_gb"] == ram
    assert data["hardware"]["free_disk_gb"] == free_disk
    assert data["recommended_model"] == expected_rec
    assert data["disk_ok"] is True
    assert ("qwen30b-moe" in data["compatible_models"]) is expect_moe_compat
    assert [m["id"] for m in data["selected_models"]] == [expected_rec]
    assert data["local_config_preview"]["ollama_url"] == "http://localhost:11434"
    assert data["local_config_preview"]["default_model"] == data["selected_models"][0]["ollama_tag"]


@pytest.mark.parametrize("shell_label,shell_exe", _shell_binaries())
def test_setup_fam_dry_run_low_disk_guard_and_force(shell_label: str, shell_exe: str) -> None:
    proc_blocked, data_blocked = _run_dry_run(
        shell_exe,
        [
            "-MockVramGb",
            "12",
            "-MockRamGb",
            "32",
            "-MockFreeDiskGb",
            "5",
            "-Models",
            "qwen14b",
        ],
    )
    assert proc_blocked.returncode != 0, f"{shell_label} unexpectedly succeeded on low disk"
    assert data_blocked["disk_ok"] is False

    proc_forced, data_forced = _run_dry_run(
        shell_exe,
        [
            "-MockVramGb",
            "12",
            "-MockRamGb",
            "32",
            "-MockFreeDiskGb",
            "5",
            "-Models",
            "qwen14b",
            "-Force",
        ],
    )
    assert proc_forced.returncode == 0, f"{shell_label} failed with -Force: {proc_forced.stderr}"
    assert data_forced["disk_ok"] is False
    assert data_forced["force"] is True


@pytest.mark.parametrize("shell_label,shell_exe", _shell_binaries())
def test_setup_fam_dry_run_flags_and_no_side_effects(shell_label: str, shell_exe: str) -> None:
    local_cfg = REPO_ROOT / "forth-agent.local.json"
    existed_before = local_cfg.exists()

    proc, data = _run_dry_run(
        shell_exe,
        [
            "-MockVramGb",
            "12",
            "-MockRamGb",
            "32",
            "-MockFreeDiskGb",
            "50",
            "-Models",
            "qwen7b,qwen14b",
            "-CustomTag",
            "qwen2.5-coder:7b-custom",
            "-InstallPython",
            "-InstallOllama",
        ],
    )
    assert proc.returncode == 0, f"{shell_label} failed: {proc.stderr}"
    assert [m["id"] for m in data["selected_models"]] == ["qwen7b", "qwen14b", "custom"]
    assert "ollama pull qwen2.5-coder:7b-custom" in data["planned_actions"]
    assert local_cfg.exists() is existed_before

    proc_skip, data_skip = _run_dry_run(
        shell_exe,
        [
            "-MockVramGb",
            "0",
            "-MockRamGb",
            "16",
            "-MockFreeDiskGb",
            "2",
            "-SkipModel",
        ],
    )
    assert proc_skip.returncode == 0
    assert data_skip["selected_models"] == []
    assert data_skip["disk_ok"] is True
