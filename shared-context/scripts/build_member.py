from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import zipfile


def verify_previous_distribution(directory: Path, configuration: dict) -> None:
    manifest = json.loads((directory / "release-manifest.json").read_text(encoding="utf-8"))
    archive = directory / "runtime-and-services-win-x64.zip"
    with archive.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != manifest["sha256"]:
            raise ValueError("previous_distribution_digest_mismatch")
    with zipfile.ZipFile(archive) as package:
        previous = json.loads(package.read("shared-context-client/shared-context.config.json"))
    if previous != configuration or not configuration["central"]["token"]:
        raise ValueError("offline_member_configuration_changed")


def build(
    output: Path, config: Path, broker_state_home: Path | None = None,
    offline_distribution: Path | None = None,
) -> Path:
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root / "src"))
    os.environ["SHARED_CONTEXT_AUTOLOAD_ENV_FILES"] = "0"
    from shared_context.contracts.config import DEFAULT_CONFIG, merge_config
    from shared_context.member_install import database_signatures
    from shared_context.plugin.sidecar import LocalSidecar
    from shared_context.contracts.sidecar_runtime import sidecar_build_contract_payload
    from shared_context.contracts.http_client import get_json
    from shared_context.version import __version__

    configuration = merge_config(DEFAULT_CONFIG, json.loads(config.read_text(encoding="utf-8-sig")))
    if not configuration["central"]["url"]:
        raise ValueError("member_central_url_required")
    history_path = root / "member-connection-history.json"
    history = json.loads(history_path.read_text(encoding="utf-8")) if history_path.exists() else {}
    retired_urls = history.get("retired_urls", [])
    if (
        history and history.get("schema") != "shared_context_connection_history.v1"
        or not isinstance(retired_urls, list)
        or any(not isinstance(value, str) or not value.strip() for value in retired_urls)
        or len(retired_urls) > 32
    ):
        raise ValueError("member_connection_history_invalid")
    retired_token_digests = []
    if broker_state_home is not None:
        previous_token = configuration["central"]["token"]
        private_config = json.loads(
            (broker_state_home.resolve() / "config.json").read_text(encoding="utf-8-sig")
        )
        service_token = private_config.get("central", {}).get("token")
        if not isinstance(service_token, str) or not service_token.strip():
            raise ValueError("member_broker_service_token_required")
        if previous_token and previous_token != service_token:
            retired_token_digests.append(hashlib.sha256(previous_token.encode("utf-8")).hexdigest())
        configuration["central"]["token"] = service_token
    if offline_distribution is not None:
        verify_previous_distribution(offline_distribution, configuration)
        print("Offline build using unchanged distribution configuration. Broker health not checked.")
    else:
        try:
            health = get_json(
                configuration["central"]["url"].rstrip("/") + "/health",
                token=configuration["central"]["token"], timeout=3.0,
            )
        except Exception as error:
            raise RuntimeError(
                "member_central_connection_check_failed:" + type(error).__name__
            ) from None
        if health.get("status") != "ok" or health.get("service") != "shared-context-broker":
            raise ValueError("member_central_connection_not_broker")
    with tempfile.TemporaryDirectory(prefix="shared-context-member-build-") as temporary:
        temporary = Path(temporary)
        LocalSidecar(temporary / "probe", temporary / "probe-team")
        signatures = database_signatures(temporary / "probe")
        subprocess.run(
            [
                sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onedir",
                "--name", "shared-context-client", "--paths", str(root / "src"),
                "--distpath", str(output), "--workpath", str(temporary / "work"),
                "--specpath", str(temporary / "spec"),
                "--collect-submodules", "mcp.server.mcpserver",
                "--collect-data", "mcp", "--hidden-import", "orjson",
                "--hidden-import", "tkinter",
                "--hidden-import", "tkinter.ttk",
                "--hidden-import", "tkinter.font",
                "--hidden-import", "shared_context.plugin.desktop_notifier",
                "--hidden-import", "shared_context.plugin.collaboration_runtime",
                "--hidden-import", "shared_context.plugin.collaboration_state",
                "--hidden-import", "shared_context.plugin.agent_launcher",
                "--hidden-import", "shared_context.plugin.conflict_coordinator",
                "--hidden-import", "shared_context.plugin.git_wip_scanner",
                "--hidden-import", "shared_context.contracts.conflict_review",
                "--hidden-import", "shared_context.plugin.change_bundle",
                "--hidden-import", "shared_context.contracts.change_bundle",
                "--hidden-import", "shared_context.plugin.desktop_api",
                "--hidden-import", "shared_context.plugin.desktop_projections",
                "--hidden-import", "shared_context.plugin.client_auto_updater",
                "--hidden-import", "shared_context.contracts.playbooks",
                "--hidden-import", "shared_context.plugin.playbooks",
                "--hidden-import", "shared_context.plugin.playbooks.engine",
                "--hidden-import", "shared_context.plugin.playbooks.llm",
                "--hidden-import", "shared_context.plugin.playbooks.trace_extractor",
                "--hidden-import", "shared_context.plugin.playbooks.anchor_health",
                "--collect-data", "jsonschema_specifications",
                "--copy-metadata", "mcp", "--copy-metadata", "mcp-types",
                "--exclude-module", "shared_context.central",
                "--exclude-module", "pytest",
                str(root / "scripts" / "build_member_entry.py"),
            ],
            cwd=root, check=True,
        )
    target = output / "shared-context-client"
    (target / "shared-context.config.json").write_text(
        json.dumps(configuration, ensure_ascii=False, indent=2), encoding="utf-8",
    )
    files = {
        path.relative_to(target).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(target.rglob("*")) if path.is_file()
    }
    manifest = {
        "schema": "shared_context_member_release.v1", "version": __version__,
        "build_number": time.time_ns(),
        "platform": "win-x64", "executable": "shared-context-client.exe",
        "runtime_contract": sidecar_build_contract_payload(),
        "agent_registration_version": 1,
        "database_signatures": signatures, "files": files,
        "managed_connection": {
            "schema": "shared_context_managed_connection.v1",
            "central_url": configuration["central"]["url"],
            "retired_urls": retired_urls,
            "retired_token_digests": retired_token_digests,
        },
    }
    manifest["release_id"] = hashlib.sha256(
        json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    (target / "client-release.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8",
    )
    for path in target.rglob("*"):
        if path.is_file() and (path.suffix in {".py", ".pyc", ".env"} or path.name in {"identity.json", "auth.json"}):
            raise ValueError("unexpected_member_payload:" + path.name)
    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=Path(__file__).resolve().parents[1] / "dist")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--broker-state-home", type=Path)
    parser.add_argument("--offline-distribution", type=Path, help="Verify unchanged configuration against a previous Unity Distribution directory instead of checking live broker health")
    args = parser.parse_args()
    print(build(args.output.resolve(), args.config.resolve(), args.broker_state_home, args.offline_distribution))
