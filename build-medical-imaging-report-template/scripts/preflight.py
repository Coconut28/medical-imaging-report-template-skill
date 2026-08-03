#!/usr/bin/env python3
"""Read-only environment preflight with permission-gated install suggestions."""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import importlib.util
import json
import os
import platform
import re
import shlex
import shutil
import ssl
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple


SKILL_ROOT = Path(__file__).resolve().parent.parent
REQUIREMENTS = SKILL_ROOT / "requirements.txt"
MINIMUM_PYTHON = (3, 9)
RECOMMENDED_PYTHON = "3.11"
ENVIRONMENT_NAME = "medical-imaging-report-template"
PACKAGES: Sequence[Tuple[str, str, str, str]] = (
    ("yaml", "PyYAML", "6.0", "7"),
    ("jsonschema", "jsonschema", "4.20", "5"),
    ("requests", "requests", "2.31", "3"),
)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def executable(name: str) -> Optional[str]:
    value = shutil.which(name)
    return str(Path(value).resolve()) if value else None


def active_environment() -> Dict[str, Any]:
    conda_prefix = os.getenv("CONDA_PREFIX")
    virtual_env = os.getenv("VIRTUAL_ENV")
    if conda_prefix:
        kind, path = "conda", conda_prefix
    elif virtual_env:
        kind, path = "venv", virtual_env
    elif sys.prefix != getattr(sys, "base_prefix", sys.prefix):
        kind, path = "virtual_environment", sys.prefix
    else:
        kind, path = "system_or_base", sys.prefix
    return {
        "kind": kind,
        "path": str(Path(path).resolve()),
        "name": os.getenv("CONDA_DEFAULT_ENV") or Path(path).name,
        "isolated": kind != "system_or_base",
    }


def discover_conda_environments(managers: Dict[str, Any]) -> Dict[str, Any]:
    command = next(
        (managers.get(name) for name in ("conda", "mamba", "micromamba") if managers.get(name)),
        None,
    )
    result: Dict[str, Any] = {"manager": command, "environments": [], "error": None}
    if not command:
        return result
    try:
        completed = subprocess.run(
            [command, "env", "list", "--json"],
            check=False,
            capture_output=True,
            text=True,
            timeout=20,
        )
        if completed.returncode:
            result["error"] = (completed.stderr or completed.stdout).strip() or "environment listing failed"
            return result
        data = json.loads(completed.stdout)
        root_prefix = data.get("root_prefix")
        for path_value in data.get("envs", []):
            path = Path(path_value).resolve()
            result["environments"].append(
                {
                    "name": "base" if root_prefix and path == Path(root_prefix).resolve() else path.name,
                    "path": str(path),
                    "active": str(path) == active_environment()["path"],
                }
            )
    except (OSError, subprocess.SubprocessError, ValueError, json.JSONDecodeError) as exc:
        result["error"] = str(exc)
    return result


def numeric_version(value: str) -> Tuple[int, ...]:
    parts = re.findall(r"\d+", value.split("+", 1)[0])
    return tuple(int(part) for part in parts[:4])


def version_compatible(version: Optional[str], minimum: str, maximum: str) -> bool:
    if not version:
        return False
    parsed = numeric_version(version)
    if not parsed:
        return False
    return parsed >= numeric_version(minimum) and parsed < numeric_version(maximum)


def package_status(
    import_name: str,
    distribution: str,
    minimum: str,
    maximum: str,
) -> Dict[str, Any]:
    installed = importlib.util.find_spec(import_name) is not None
    version: Optional[str] = None
    import_ok = False
    import_error: Optional[str] = None
    import_warning: Optional[str] = None
    if installed:
        try:
            version = importlib.metadata.version(distribution)
        except importlib.metadata.PackageNotFoundError:
            version = None
        completed = subprocess.run(
            [sys.executable, "-c", f"import {import_name}"],
            check=False,
            capture_output=True,
            text=True,
        )
        import_ok = completed.returncode == 0
        if completed.returncode:
            import_error = (completed.stderr or completed.stdout).strip() or "import failed"
        elif completed.stderr.strip():
            import_warning = completed.stderr.strip()
    compatible = version_compatible(version, minimum, maximum)
    return {
        "import_name": import_name,
        "distribution": distribution,
        "requirement": f">={minimum},<{maximum}",
        "installed": installed,
        "import_ok": import_ok,
        "version": version,
        "version_compatible": compatible,
        "ready": installed and import_ok and compatible,
        "error": import_error,
        "warning": import_warning,
    }


def install_options(
    missing_packages: Sequence[str],
    missing_tools: Sequence[str],
    managers: Dict[str, Any],
    environment_parent: Path,
) -> List[Dict[str, Any]]:
    """Return commands for the Agent to propose, never commands to execute here."""

    options: List[Dict[str, Any]] = []
    requirements = shlex.quote(str(REQUIREMENTS))
    conda_command = (
        "mamba"
        if managers.get("mamba")
        else "conda"
        if managers.get("conda")
        else "micromamba"
        if managers.get("micromamba")
        else None
    )
    if conda_command:
        commands = [
            f"{conda_command} create -n {ENVIRONMENT_NAME} python={RECOMMENDED_PYTHON} pip -y",
            f"{conda_command} run -n {ENVIRONMENT_NAME} python -m pip install -r {requirements}",
        ]
        if "pdftotext" in missing_tools:
            commands.append(
                f"{conda_command} install -n {ENVIRONMENT_NAME} -c conda-forge poppler -y"
            )
        options.append(
            {
                "id": "new_conda_environment",
                "recommended": True,
                "description": "Create an isolated Conda/Mamba environment and leave system Python unchanged.",
                "commands": commands,
            }
        )

    if managers.get("venv"):
        env_path = environment_parent.resolve() / ".venv-medical-imaging-report-template"
        env_python = env_path / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        commands = [
            f"{shlex.quote(sys.executable)} -m venv {shlex.quote(str(env_path))}",
            f"{shlex.quote(str(env_python))} -m pip install -r {requirements}",
        ]
        notes: List[str] = []
        if "pdftotext" in missing_tools:
            if managers.get("brew"):
                commands.append("brew install poppler")
            else:
                notes.append("Install Poppler/pdftotext with the operating system package manager.")
        options.append(
            {
                "id": "new_venv_environment",
                "recommended": conda_command is None,
                "description": "Create a project-local virtual environment and leave system Python unchanged.",
                "commands": commands,
                "notes": notes,
            }
        )

    if missing_packages:
        options.append(
            {
                "id": "existing_environment",
                "recommended": False,
                "description": "Install into the currently selected environment only if the user explicitly chooses it.",
                "commands": [
                    f"{shlex.quote(sys.executable)} -m pip install -r {requirements}"
                ],
            }
        )
    return options


def assess(require_pdf: bool = True, environment_parent: Optional[Path] = None) -> Dict[str, Any]:
    environment_parent = (environment_parent or Path.cwd()).resolve()
    version = tuple(sys.version_info[:3])
    python_ok = version[:2] >= MINIMUM_PYTHON
    packages = [
        package_status(import_name, distribution, minimum, maximum)
        for import_name, distribution, minimum, maximum in PACKAGES
    ]
    missing_packages = [item["distribution"] for item in packages if not item["ready"]]
    managers: Dict[str, Any] = {
        name: executable(name) for name in ("conda", "mamba", "micromamba", "uv", "brew")
    }
    managers["venv"] = importlib.util.find_spec("venv") is not None
    conda_environments = discover_conda_environments(managers)
    pdftotext = executable("pdftotext")
    missing_tools = ["pdftotext"] if require_pdf and not pdftotext else []
    blockers: List[Dict[str, str]] = []
    if not python_ok:
        blockers.append(
            {
                "kind": "python",
                "item": ".".join(str(part) for part in version),
                "reason": f"Python {MINIMUM_PYTHON[0]}.{MINIMUM_PYTHON[1]} or newer is required.",
            }
        )
    blockers.extend(
        {
            "kind": "python_package",
            "item": item["distribution"],
            "reason": (
                "Required package is missing or cannot be imported."
                if not item["import_ok"]
                else f"Installed version {item['version']} does not satisfy {item['requirement']}."
            ),
        }
        for item in packages
        if not item["ready"]
    )
    blockers.extend(
        {"kind": "external_tool", "item": name, "reason": "Required for PDF ingestion."}
        for name in missing_tools
    )
    warnings = [
        f"{item['distribution']} import warning: {item['warning']}"
        for item in packages
        if item.get("warning")
    ]
    try:
        urllib3_version = importlib.metadata.version("urllib3")
        urllib3_major = int(urllib3_version.split(".", 1)[0])
    except (importlib.metadata.PackageNotFoundError, ValueError):
        urllib3_version, urllib3_major = None, 0
    if "LibreSSL" in ssl.OPENSSL_VERSION and urllib3_major >= 2:
        warnings.append(
            f"This Python uses {ssl.OPENSSL_VERSION} with urllib3 {urllib3_version}; "
            "provider HTTPS calls may emit compatibility warnings. Prefer an isolated Python 3.11 environment."
        )
    environment = active_environment()
    if not environment["isolated"]:
        warnings.append("The current interpreter is a system/base environment; do not install into it without explicit user approval.")

    return {
        "preflight_version": "1.0",
        "ready": not blockers,
        "installation_performed": False,
        "authorization_required_before_install": True,
        "skill_root": str(SKILL_ROOT),
        "requirements": {
            "path": str(REQUIREMENTS),
            "sha256": sha256(REQUIREMENTS),
        },
        "python": {
            "executable": str(Path(sys.executable).resolve()),
            "version": ".".join(str(part) for part in version),
            "minimum": ".".join(str(part) for part in MINIMUM_PYTHON),
            "compatible": python_ok,
            "implementation": platform.python_implementation(),
            "ssl": ssl.OPENSSL_VERSION,
        },
        "active_environment": environment,
        "suggested_environment_parent": str(environment_parent),
        "packages": packages,
        "external_tools": {
            "pdftotext": {
                "path": pdftotext,
                "required": require_pdf,
                "available": bool(pdftotext),
            }
        },
        "search_backends": {
            "pubmed": {"available": True, "credential_required": False, "optional_api_key_configured": bool(os.getenv("NCBI_API_KEY"))},
            "europe_pmc": {"available": True, "credential_required": False},
            "crossref": {"available": True, "credential_required": False, "contact_email_configured": bool(os.getenv("SEARCH_CONTACT_EMAIL"))},
            "openalex": {"available": bool(os.getenv("OPENALEX_API_KEY")), "credential_required": True, "api_key_configured": bool(os.getenv("OPENALEX_API_KEY"))},
            "official_web": {"available": None, "credential_required": None, "note": "Uses the host Agent's web/search connector or an institutionally approved search service."},
        },
        "environment_managers": managers,
        "conda_environments": conda_environments,
        "blockers": blockers,
        "warnings": warnings,
        "install_options": (
            install_options(missing_packages, missing_tools, managers, environment_parent)
            if blockers
            else []
        ),
    }


def print_human(report: Dict[str, Any]) -> None:
    print("PREFLIGHT " + ("READY" if report["ready"] else "BLOCKED"))
    python = report["python"]
    print(f"Python: {python['version']} ({python['executable']})")
    environment = report["active_environment"]
    print(f"Environment: {environment['kind']} ({environment['path']})")
    print("Python packages:")
    for item in report["packages"]:
        state = "OK" if item["ready"] else "MISSING/INCOMPATIBLE"
        suffix = f" {item['version']}" if item.get("version") else ""
        print(f"  [{state}] {item['distribution']}{suffix} ({item['requirement']})")
    tool = report["external_tools"]["pdftotext"]
    required = "required" if tool["required"] else "optional"
    print(f"  [{'OK' if tool['available'] else 'MISSING'}] pdftotext ({required})")
    search = report["search_backends"]
    defaults = [name for name in ("pubmed", "europe_pmc", "crossref") if search[name]["available"]]
    openalex = "configured" if search["openalex"]["available"] else "optional key not configured"
    print(f"Search backends: {', '.join(defaults)}; openalex ({openalex}); official-web via Agent/connector")
    available_managers = [name for name, value in report["environment_managers"].items() if value]
    print("Environment managers: " + (", ".join(available_managers) if available_managers else "none detected"))
    conda_environments = report["conda_environments"]
    if conda_environments["environments"]:
        print("Detected Conda-compatible environments (not yet dependency-checked):")
        for item in conda_environments["environments"]:
            marker = " active" if item["active"] else ""
            print(f"  - {item['name']}: {item['path']}{marker}")
    if conda_environments.get("error"):
        print(f"WARNING: Could not list Conda-compatible environments: {conda_environments['error']}")
    for warning in report["warnings"]:
        print(f"WARNING: {warning}")
    for blocker in report["blockers"]:
        print(f"ERROR: {blocker['kind']} {blocker['item']}: {blocker['reason']}")
    if report["install_options"]:
        print("Installation options (suggestions only; explicit user authorization is required):")
        for option in report["install_options"]:
            marker = "recommended" if option.get("recommended") else "alternative"
            print(f"  - {option['id']} ({marker}): {option['description']}")
            for command in option["commands"]:
                print(f"      {command}")
            for note in option.get("notes", []):
                print(f"      NOTE: {note}")
    print("No installation or environment mutation was performed.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    pdf_group = parser.add_mutually_exclusive_group()
    pdf_group.add_argument("--require-pdf", dest="require_pdf", action="store_true", default=True)
    pdf_group.add_argument("--no-require-pdf", dest="require_pdf", action="store_false")
    parser.add_argument("--output", type=Path, help="Write the complete JSON report to this path.")
    parser.add_argument(
        "--environment-parent",
        type=Path,
        help="Parent directory to use only when proposing a project-local venv.",
    )
    parser.add_argument("--json", action="store_true", help="Print JSON instead of the human summary.")
    args = parser.parse_args()

    environment_parent = args.environment_parent
    if environment_parent is None and args.output is not None:
        environment_parent = args.output.resolve().parent
    report = assess(require_pdf=args.require_pdf, environment_parent=environment_parent)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print_human(report)
    return 0 if report["ready"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
