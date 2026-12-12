"""Public CLI contract tests for the standalone Tiled runtime verifier."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from importlib.resources import files
from pathlib import Path

import pytest
from dcc_mcp_core.deployment import INSTALL_SOP_SCHEMA_VERSION, load_install_sop_schema
from jsonschema import Draft202012Validator

from dcc_mcp_tiled import install
from dcc_mcp_tiled.bridge import TiledCli, TiledTimeoutError

ROOT = Path(__file__).parents[1]
INSTALL_SOP_SCHEMA = load_install_sop_schema()
INSTALL_SOP_VALIDATOR = Draft202012Validator(INSTALL_SOP_SCHEMA)
Draft202012Validator.check_schema(INSTALL_SOP_SCHEMA)


def test_report_schema_version_is_not_the_schema_artifact_revision() -> None:
    """The report field and the schema artifact revision are separate things.

    Core publishes its Install SOP schema as an immutable `-vN` artifact and
    keeps the report document's own `schema_version` pinned at 1. Collapsing the
    two emitted `schema_version: 2` as soon as Core shipped artifact v2, which
    failed the schema's `const: 1` validation.
    """
    assert install.INSTALL_SOP_REPORT_SCHEMA_VERSION == 1
    assert INSTALL_SOP_SCHEMA["properties"]["schema_version"]["const"] == (
        install.INSTALL_SOP_REPORT_SCHEMA_VERSION
    )


def test_install_reports_consume_the_published_core_schema_resource() -> None:
    """Tiled validates against Core's published schema, never a vendored copy.

    The artifact revision and its byte digest belong to Core and change whenever
    Core ships a new schema revision, so they are derived from Core's own
    declaration instead of being pinned here. Pinning them made this suite fail
    on every Core revision bump without anything in Tiled having changed.
    """
    schema_name = f"adapter-install-sop-v{INSTALL_SOP_SCHEMA_VERSION}.schema.json"
    schema_resource = files("dcc_mcp_core").joinpath(f"schemas/{schema_name}")
    schema_bytes = schema_resource.read_bytes()

    assert not (ROOT / f"tests/fixtures/{schema_name}").exists()
    assert b"\r\n" not in schema_bytes
    assert load_install_sop_schema() == json.loads(schema_bytes)


@pytest.fixture(autouse=True)
def coherent_core_cli(monkeypatch) -> None:
    """Keep ordinary tests focused while the public mismatch cases override this probe."""

    monkeypatch.setattr(install, "core_version", install.MIN_CORE_VERSION)


def install_status_runner(monkeypatch, version: str, qt_version: str) -> None:
    """Emulate only the external Tiled response while exercising the real driver envelope."""

    def fake_run(self, args, _timeout_secs):
        Path(args[-1]).write_text(
            json.dumps(
                {
                    "ok": True,
                    "result": {
                        "version": version,
                        "qt_version": qt_version,
                        "platform": "windows",
                        "arch": "x86_64",
                        "map_formats": ["tmj", "tmx"],
                        "tileset_formats": ["tsj", "tsx"],
                        "cli_evaluate": True,
                        "arbitrary_script_input": False,
                    },
                }
            ),
            encoding="utf-8",
        )
        return {
            "returncode": 0,
            "duration_secs": 0.01,
            "stdout": "",
            "stderr": "",
            "stdout_truncated": False,
            "stderr_truncated": False,
        }

    monkeypatch.setattr(TiledCli, "_run", fake_run)


def test_doctor_reports_missing_tiled_as_preflight_json(tmp_path, capsys) -> None:
    missing = tmp_path / "missing-tiled"

    exit_code = install.main(["doctor", "--json", "--executable", str(missing)])

    report = json.loads(capsys.readouterr().out)
    INSTALL_SOP_VALIDATOR.validate(report)
    assert exit_code == 10
    assert report["schema_version"] == 1
    assert report["legacy_schema_version"] == "1.0"
    assert report["legacy_status"] == "not_ready"
    assert report["adapter"]["contract"] == "core_install_sop_v1_verify_only"
    assert report["operation"] == "doctor"
    assert report["directly_usable"] is False
    assert report["failure"] == {
        "stage": "executable_discovery",
        "reason": "tiled_not_found",
    }
    assert report["next_steps"] == []
    assert report["blocker"] == {
        "reason": "verified_tiled_acquisition_required",
        "instructions_url": install.INSTALL_GUIDE_URL,
        "minimum_version": install.MIN_TILED_VERSION,
    }


def test_doctor_driver_missing_uses_read_only_catalog_resolution(
    tmp_path, monkeypatch, capsys
) -> None:
    executable = tmp_path / "tiled"
    executable.write_text("placeholder", encoding="utf-8")
    monkeypatch.setattr(
        TiledCli,
        "_default_driver_path",
        staticmethod(lambda: tmp_path / "missing-driver.js"),
    )
    cli = tmp_path / "dcc-mcp-cli"
    cli.write_bytes(b"official cli fixture")
    monkeypatch.setattr(
        install,
        "_probe_core_cli",
        lambda: install.CoreCliProbe(
            install.VerifiedCoreCli(
                path=str(cli.resolve()),
                version=install.CORE_CLI_VERSION,
                sha256="a" * 64,
                manifest_sha256="b" * 64,
                manifest_bundle_sha256="c" * 64,
            ),
            None,
        ),
    )

    exit_code = install.main(["doctor", "--json", "--executable", str(executable)])

    report = json.loads(capsys.readouterr().out)
    INSTALL_SOP_VALIDATOR.validate(report)
    assert exit_code == 10
    assert report["failure"] == {
        "stage": "driver_preflight",
        "reason": "driver_missing",
    }
    remediation = report["next_steps"][0]
    assert remediation["command"] == [
        "dcc-mcp-tiled-doctor",
        "catalog-plan",
        "--json",
    ]
    assert report["next_steps"][1]["command"] == [
        "dcc-mcp-tiled-doctor",
        "doctor",
        "--json",
        "--executable",
        str(executable.resolve()),
    ]
    assert report["requirements"]["core_cli_path"] == str(cli.resolve())
    assert report["requirements"]["core_cli_sha256"] == "a" * 64

    monkeypatch.setattr(
        TiledCli,
        "_default_driver_path",
        staticmethod(lambda: ROOT / "bridge" / "tiled-cli" / "dcc_mcp_tiled_driver.js"),
    )
    install_status_runner(monkeypatch, "1.12.2", "6.8.3")
    retry_command = report["next_steps"][1]["command"]

    retry_exit = install.main(retry_command[1:])

    retry_report = json.loads(capsys.readouterr().out)
    INSTALL_SOP_VALIDATOR.validate(retry_report)
    assert retry_exit == 0
    assert retry_report["discovery"]["executable"] == str(executable.resolve())


def test_driver_missing_fails_closed_when_path_cli_is_not_the_attested_release(
    tmp_path, monkeypatch, capsys
) -> None:
    executable = tmp_path / "tiled"
    executable.write_text("placeholder", encoding="utf-8")
    monkeypatch.setattr(
        install,
        "_probe_core_cli",
        lambda: install.CoreCliProbe(
            install.VerifiedCoreCli(
                path=str((tmp_path / "dcc-mcp-cli").resolve()),
                version="0.23.3",
                sha256="a" * 64,
                manifest_sha256="b" * 64,
                manifest_bundle_sha256="c" * 64,
            ),
            None,
        ),
    )
    monkeypatch.setattr(
        TiledCli,
        "_default_driver_path",
        staticmethod(lambda: tmp_path / "missing-driver.js"),
    )

    exit_code = install.main(["doctor", "--json", "--executable", str(executable)])

    report = json.loads(capsys.readouterr().out)
    INSTALL_SOP_VALIDATOR.validate(report)
    assert exit_code == 10
    assert report["failure"] == {
        "stage": "core_cli_preflight",
        "reason": "core_cli_version_mismatch",
    }
    assert report["requirements"]["core_version"] == install.MIN_CORE_VERSION
    assert report["requirements"]["core_cli_version"] == "0.23.3"
    assert report["requirements"]["min_core_cli_version"] == install.CORE_CLI_VERSION
    assert report["next_steps"] == []
    assert report["blocker"]["reason"] == "verified_core_cli_required"
    assert report["blocker"]["probe_failure"] == "version_mismatch"


def test_fake_same_version_core_cli_fails_attestation_before_catalog_action(
    tmp_path, monkeypatch, capsys
) -> None:
    monkeypatch.delenv("DCC_MCP_TILED_CORE_CLI", raising=False)
    executable = tmp_path / "tiled"
    executable.write_text("placeholder", encoding="utf-8")
    fake_cli = tmp_path / "dcc-mcp-cli"
    fake_cli.write_bytes(b"fake same-version binary")
    monkeypatch.setattr(install.shutil, "which", lambda _name: str(fake_cli))
    monkeypatch.setattr(
        install.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args[0], 0, "dccmcp %s\n" % install.CORE_CLI_VERSION, ""
        ),
    )
    monkeypatch.setattr(
        TiledCli,
        "_default_driver_path",
        staticmethod(lambda: tmp_path / "missing-driver.js"),
    )

    exit_code = install.main(["doctor", "--json", "--executable", str(executable)])

    report = json.loads(capsys.readouterr().out)
    INSTALL_SOP_VALIDATOR.validate(report)
    assert exit_code == 10
    assert report["failure"] == {
        "stage": "core_cli_preflight",
        "reason": "core_cli_untrusted",
    }
    assert report["next_steps"] == []
    assert report["blocker"]["reason"] == "verified_core_cli_required"


def test_catalog_wrapper_detects_cli_replacement_before_action(monkeypatch, capsys) -> None:
    verified = install.VerifiedCoreCli(
        path=str((ROOT / "verified-dcc-mcp-cli").resolve()),
        version=install.CORE_CLI_VERSION,
        sha256="a" * 64,
        manifest_sha256="b" * 64,
        manifest_bundle_sha256="c" * 64,
    )
    probes = iter(
        [
            install.CoreCliProbe(verified, None),
            install.CoreCliProbe(None, "path_changed"),
        ]
    )
    monkeypatch.setattr(install, "_probe_core_cli", lambda: next(probes))

    exit_code = install.main(["catalog-plan", "--json"])

    report = json.loads(capsys.readouterr().out)
    INSTALL_SOP_VALIDATOR.validate(report)
    assert exit_code == 10
    assert report["failure"] == {
        "stage": "core_cli_preflight",
        "reason": "core_cli_replaced",
    }
    assert report["next_steps"] == []
    assert report["blocker"]["probe_failure"] == "replacement_detected"


def test_driver_missing_fails_closed_when_path_cli_is_unavailable(
    tmp_path, monkeypatch, capsys
) -> None:
    executable = tmp_path / "tiled"
    executable.write_text("placeholder", encoding="utf-8")
    monkeypatch.setattr(
        install,
        "_probe_core_cli",
        lambda: install.CoreCliProbe(None, "not_found"),
    )
    monkeypatch.setattr(
        TiledCli,
        "_default_driver_path",
        staticmethod(lambda: tmp_path / "missing-driver.js"),
    )

    exit_code = install.main(["doctor", "--json", "--executable", str(executable)])

    report = json.loads(capsys.readouterr().out)
    INSTALL_SOP_VALIDATOR.validate(report)
    assert exit_code == 10
    assert report["failure"] == {
        "stage": "core_cli_preflight",
        "reason": "core_cli_unavailable",
    }
    assert report["requirements"]["core_cli_version"] is None
    assert "core_cli_matches_python" not in report["requirements"]
    assert report["next_steps"] == []
    assert report["blocker"]["reason"] == "verified_core_cli_required"
    assert report["blocker"]["probe_failure"] == "not_found"
    assert report["blocker"]["minimum_version"] == install.CORE_CLI_VERSION
    assert report["blocker"]["release_url"] == (
        "https://github.com/dcc-mcp/dcc-mcp-cli/releases/tag/v%s" % install.CORE_CLI_VERSION
    )


def test_probe_does_not_depend_on_the_python_core_version(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(install, "core_version", "0.22.5")
    monkeypatch.setattr(
        install, "_core_cli_release", lambda: install._CORE_CLI_RELEASES["linux-x86_64"]
    )
    monkeypatch.setenv("DCC_MCP_TILED_CORE_CLI", str(tmp_path / "missing-dcc-mcp-cli"))

    probe = install._probe_core_cli()

    assert probe.verified is None
    assert probe.failure_reason == "path_unresolvable"


def test_catalog_plan_runs_the_attested_cli_offline(monkeypatch, capsys) -> None:
    verified = install.VerifiedCoreCli(
        path=str((ROOT / "verified-dcc-mcp-cli").resolve()),
        version=install.CORE_CLI_VERSION,
        sha256="a" * 64,
        manifest_sha256="b" * 64,
        manifest_bundle_sha256="c" * 64,
    )
    monkeypatch.setattr(install, "_probe_core_cli", lambda: install.CoreCliProbe(verified, None))
    calls = []

    def fake_run(argv, **_kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, json.dumps({"dcc_type": "tiled"}), "")

    monkeypatch.setattr(install.subprocess, "run", fake_run)

    exit_code = install.main(["catalog-plan", "--json"])

    assert exit_code == 0
    assert json.loads(capsys.readouterr().out) == {"dcc_type": "tiled"}
    assert calls == [
        [
            verified.path,
            "install",
            "--dcc-type",
            "tiled",
            "--output",
            "json",
            "--non-interactive",
            "--offline",
        ]
    ]


def test_attested_cli_executes_the_emitted_catalog_plan(monkeypatch, capsys) -> None:
    cli_text = os.environ.get("DCC_MCP_TILED_ATTESTED_CLI")
    if not cli_text:
        pytest.skip("set DCC_MCP_TILED_ATTESTED_CLI to the official attested binary")
    cli = Path(cli_text)

    version = subprocess.run(
        [str(cli), "--version"],
        check=False,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert version.returncode == 0
    assert version.stdout.strip() == "dccmcp %s" % install.CORE_CLI_VERSION

    monkeypatch.setenv("DCC_MCP_TILED_CORE_CLI", str(cli))
    exit_code = install.main(["catalog-plan", "--json"])

    assert exit_code == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["dcc_type"] == "tiled"
    assert plan["adapter"]["name"] == "dcc-mcp-tiled"
    assert [step["name"] for step in plan["steps"]] == ["install-pip", "register-dcc", "verify"]
    assert plan["next_steps"][0]["name"] == "read-install-instructions"
    assert plan["next_steps"][0]["url"].startswith(
        "https://raw.githubusercontent.com/dcc-mcp/dcc-mcp-tiled/"
    )
    assert plan["next_steps"][0]["url"].endswith("/install.md")


def test_attested_cli_matches_the_release_manifest() -> None:
    cli_text = os.environ.get("DCC_MCP_TILED_ATTESTED_CLI")
    manifest_text = os.environ.get("DCC_MCP_TILED_ATTESTED_CLI_MANIFEST")
    bundle_text = os.environ.get("DCC_MCP_TILED_ATTESTED_CLI_BUNDLE")
    if not cli_text or not manifest_text or not bundle_text:
        pytest.skip("set the official CLI, manifest, and attestation bundle paths")
    release = install._core_cli_release()
    assert release is not None
    cli = Path(cli_text)
    manifest_path = Path(manifest_text)
    bundle_path = Path(bundle_text)
    manifest_bytes = manifest_path.read_bytes()

    assert cli.stat().st_size == release.size
    assert hashlib.sha256(cli.read_bytes()).hexdigest() == release.sha256
    assert hashlib.sha256(manifest_bytes).hexdigest() == release.manifest_sha256
    assert hashlib.sha256(bundle_path.read_bytes()).hexdigest() == release.manifest_bundle_sha256
    manifest = json.loads(manifest_bytes)
    release_base = "https://github.com/dcc-mcp/dcc-mcp-cli/releases"
    assert manifest["dcc-mcp-cli"] == {
        "version": install.CORE_CLI_VERSION,
        "url": "%s/download/v%s/%s" % (release_base, install.CORE_CLI_VERSION, release.asset_name),
        "sha256": release.sha256,
        "release_notes": "%s/tag/v%s" % (release_base, install.CORE_CLI_VERSION),
    }


def test_driver_missing_binds_the_official_attested_cli(tmp_path, monkeypatch, capsys) -> None:
    cli_text = os.environ.get("DCC_MCP_TILED_ATTESTED_CLI")
    if not cli_text:
        pytest.skip("set DCC_MCP_TILED_ATTESTED_CLI to the official attested binary")
    executable = tmp_path / "tiled"
    executable.write_text("placeholder", encoding="utf-8")
    monkeypatch.setenv("DCC_MCP_TILED_CORE_CLI", cli_text)
    monkeypatch.setattr(
        TiledCli,
        "_default_driver_path",
        staticmethod(lambda: tmp_path / "missing-driver.js"),
    )

    exit_code = install.main(["doctor", "--json", "--executable", str(executable)])

    report = json.loads(capsys.readouterr().out)
    INSTALL_SOP_VALIDATOR.validate(report)
    assert exit_code == 10
    assert report["failure"] == {
        "stage": "driver_preflight",
        "reason": "driver_missing",
    }
    assert report["requirements"]["core_version"] == install.MIN_CORE_VERSION
    assert report["requirements"]["core_cli_version"] == install.CORE_CLI_VERSION
    assert report["next_steps"][0]["command"] == [
        "dcc-mcp-tiled-doctor",
        "catalog-plan",
        "--json",
    ]


def test_core_floor_and_attested_cli_are_projected_into_package_docs_and_ci() -> None:
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    install_guide = (ROOT / "install.md").read_text(encoding="utf-8")
    skill = (ROOT / "src" / "dcc_mcp_tiled" / "skills" / "tiled-maps" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    floor = install.MIN_CORE_VERSION
    cli = install.CORE_CLI_VERSION
    linux = install._CORE_CLI_RELEASES["linux-x86_64"]

    assert floor == "0.22.2"
    assert cli == "0.23.4"
    assert 'dependencies = ["dcc-mcp-core>=%s,<1.0.0"]' % floor in pyproject
    assert "DCC-MCP Core %s or newer" % floor in install_guide
    assert "`dcc-mcp-core>=%s,<1.0.0`" % floor in install_guide
    assert "DCC Buddy Core" not in install_guide
    assert "DCC Buddy for Tiled" in install_guide
    assert "`dcc-mcp-cli` %s" % cli in install_guide
    assert "dcc-mcp-core >=%s; dcc-mcp-cli %s" % (floor, cli) in skill
    assert 'CORE_VERSION: "%s"' % floor in workflow
    assert "dcc-mcp-core==${CORE_VERSION}" in workflow
    assert 'CLI_VERSION: "%s"' % cli in workflow
    assert 'CLI_SHA256: "%s"' % linux.sha256 in workflow
    assert 'CLI_MANIFEST_SHA256: "%s"' % linux.manifest_sha256 in workflow
    assert 'CLI_MANIFEST_BUNDLE_SHA256: "%s"' % linux.manifest_bundle_sha256 in workflow
    assert "gh attestation verify" in workflow
    assert "--repo %s" % install.CORE_CLI_REPOSITORY in workflow
    assert "test_attested_cli_executes_the_emitted_catalog_plan" in workflow


def test_verify_reports_runtime_versions_configuration_and_floors(
    tmp_path, monkeypatch, capsys
) -> None:
    executable = tmp_path / "tiled"
    executable.write_text("placeholder", encoding="utf-8")
    install_status_runner(monkeypatch, "1.12.2", "6.8.3")

    exit_code = install.main(["verify", "--json", "--executable", str(executable)])

    report = json.loads(capsys.readouterr().out)
    INSTALL_SOP_VALIDATOR.validate(report)
    assert exit_code == 0
    assert report["status"] == "ok"
    assert report["legacy_status"] == "ok"
    assert report["exit_code"] == 0
    assert report["operation"] == "verify"
    assert report["directly_usable"] is True
    assert report["failure"] is None
    assert report["requirements"]["min_core_version"] == "0.22.2"
    assert report["requirements"]["min_core_cli_version"] == "0.23.4"
    assert report["requirements"]["min_tiled_version"] == "1.10.0"
    assert report["runtime"]["version"] == "1.12.2"
    assert report["runtime"]["qt_version"] == "6.8.3"
    assert report["configuration"]["allowed_roots"]
    assert report["discovery"]["executable"] == str(executable.resolve())
    assert report["provisioning"] == {
        "auto_provision": False,
        "binary_source": "operating_system",
        "persistent_adapter_cache": None,
    }
    assert report["next_steps"] == []


def test_verify_rejects_tiled_below_the_supported_floor(tmp_path, monkeypatch, capsys) -> None:
    executable = tmp_path / "tiled"
    executable.write_text("placeholder", encoding="utf-8")
    install_status_runner(monkeypatch, "1.9.2", "5.15.2")

    exit_code = install.main(["verify", "--json", "--executable", str(executable)])

    report = json.loads(capsys.readouterr().out)
    INSTALL_SOP_VALIDATOR.validate(report)
    assert exit_code == 10
    assert report["directly_usable"] is False
    assert report["failure"] == {
        "stage": "version_preflight",
        "reason": "tiled_version_below_floor",
    }
    assert report["runtime"]["version"] == "1.9.2"
    assert report["next_steps"] == []
    assert report["blocker"]["reason"] == "verified_tiled_acquisition_required"


@pytest.mark.parametrize(
    "runtime_version",
    [
        pytest.param("1.12.2-rc1", id="prerelease"),
        pytest.param("Tiled 1.12.2", id="prefix"),
        pytest.param("1.12.2 build", id="suffix"),
        pytest.param(" 1.12.2 ", id="whitespace"),
        pytest.param("1.012.2", id="zero-padded"),
        pytest.param("1234567.12.2", id="component-too-long"),
        pytest.param("9" * 10_000 + ".12.2", id="bounded-before-int"),
    ],
)
def test_verify_rejects_non_final_tiled_version_as_runtime_failure(
    tmp_path, monkeypatch, capsys, runtime_version
) -> None:
    executable = tmp_path / "tiled"
    executable.write_text("placeholder", encoding="utf-8")
    install_status_runner(monkeypatch, runtime_version, "6.8.3")

    exit_code = install.main(["verify", "--json", "--executable", str(executable)])

    report = json.loads(capsys.readouterr().out)
    INSTALL_SOP_VALIDATOR.validate(report)
    assert exit_code == 40
    assert report["verify"] == {
        "directly_usable": False,
        "failure_stage": "version_verification",
        "failure_reason": "tiled_version_invalid",
    }
    if len(runtime_version) > 32:
        assert report["runtime"]["version"] == "invalid"


def test_doctor_rejects_core_below_the_supported_floor(tmp_path, monkeypatch, capsys) -> None:
    executable = tmp_path / "tiled"
    executable.write_text("placeholder", encoding="utf-8")
    monkeypatch.setattr(install, "core_version", "0.19.1")

    exit_code = install.main(["doctor", "--json", "--executable", str(executable)])

    report = json.loads(capsys.readouterr().out)
    INSTALL_SOP_VALIDATOR.validate(report)
    assert exit_code == 10
    assert report["directly_usable"] is False
    assert report["failure"] == {
        "stage": "core_preflight",
        "reason": "core_version_below_floor",
    }
    assert report["next_steps"][0]["id"] == "upgrade-core"
    assert report["next_steps"][0]["action"] == "upgrade_core"


@pytest.mark.parametrize(
    "runtime_version",
    [
        pytest.param("0.20.12rc1", id="prerelease"),
        pytest.param("dcc-mcp-core 0.20.12", id="prefix"),
        pytest.param("0.20.12+local", id="suffix"),
        pytest.param(" 0.20.12 ", id="whitespace"),
        pytest.param("0.020.12", id="zero-padded"),
        pytest.param("1234567.20.12", id="component-too-long"),
        pytest.param("9" * 10_000 + ".20.12", id="bounded-before-int"),
    ],
)
def test_doctor_rejects_non_final_core_version_before_launch(
    tmp_path, monkeypatch, capsys, runtime_version
) -> None:
    executable = tmp_path / "tiled"
    executable.write_text("placeholder", encoding="utf-8")
    monkeypatch.setattr(install, "core_version", runtime_version)

    exit_code = install.main(["doctor", "--json", "--executable", str(executable)])

    report = json.loads(capsys.readouterr().out)
    INSTALL_SOP_VALIDATOR.validate(report)
    assert exit_code == 10
    assert report["verify"]["failure_stage"] == "core_preflight"
    assert report["verify"]["failure_reason"] == "core_version_invalid"
    if len(runtime_version) > 32:
        assert report["core_version"] == "invalid"


def test_verify_maps_runtime_timeout_to_stable_exit_40(tmp_path, monkeypatch, capsys) -> None:
    executable = tmp_path / "tiled"
    executable.write_text("placeholder", encoding="utf-8")

    def fake_run(self, _args, _timeout_secs):
        raise TiledTimeoutError("Tiled exceeded the configured timeout")

    monkeypatch.setattr(TiledCli, "_run", fake_run)

    exit_code = install.main(["verify", "--json", "--executable", str(executable)])

    report = json.loads(capsys.readouterr().out)
    INSTALL_SOP_VALIDATOR.validate(report)
    assert exit_code == 40
    assert report["directly_usable"] is False
    assert report["failure"] == {
        "stage": "runtime_verification",
        "reason": "tiled_timeout",
    }
    assert report["next_steps"][0]["id"] == "retry-runtime-verification"
    assert report["next_steps"][0]["action"] == "rerun_verify"


@pytest.mark.parametrize(
    "launch_error",
    [
        pytest.param(PermissionError("sensitive launch detail"), id="permission"),
        pytest.param(OSError("sensitive launch detail"), id="os-error"),
    ],
)
def test_verify_maps_unlaunchable_executable_to_stable_json(
    tmp_path, monkeypatch, capsys, launch_error
) -> None:
    executable = tmp_path / "tiled.exe"
    executable.write_text("not an executable", encoding="utf-8")

    def fail_launch(*_args, **_kwargs):
        raise launch_error

    monkeypatch.setattr("dcc_mcp_tiled.bridge.subprocess.Popen", fail_launch)

    exit_code = install.main(["verify", "--json", "--executable", str(executable)])

    captured = capsys.readouterr()
    report = json.loads(captured.out)
    INSTALL_SOP_VALIDATOR.validate(report)
    assert exit_code == 40
    assert report["verify"] == {
        "directly_usable": False,
        "failure_stage": "runtime_verification",
        "failure_reason": "tiled_launch_failed",
    }
    assert "traceback" not in captured.err.lower()
    assert "sensitive launch detail" not in captured.out + captured.err


def test_public_cli_fails_closed_for_a_non_executable_tiled_file(tmp_path) -> None:
    executable = tmp_path / ("tiled.exe" if os.name == "nt" else "tiled")
    executable.write_text("not an executable", encoding="utf-8")
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(ROOT / "src")

    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "from dcc_mcp_tiled import install; "
                "install.core_version = install.MIN_CORE_VERSION; "
                "raise SystemExit(install.main())"
            ),
            "verify",
            "--json",
            "--executable",
            str(executable),
        ],
        cwd=ROOT,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
    )

    report = json.loads(completed.stdout)
    INSTALL_SOP_VALIDATOR.validate(report)
    assert completed.returncode == 40
    assert report["verify"]["failure_reason"] == "tiled_launch_failed"
    assert "traceback" not in completed.stderr.lower()


def test_install_alias_is_explicitly_deprecated_and_never_reports_a_write(
    tmp_path, monkeypatch, capsys
) -> None:
    monkeypatch.setattr(sys, "argv", ["dcc-mcp-tiled-install"])
    missing = tmp_path / "missing-tiled"

    exit_code = install.main(["--json", "--executable", str(missing)])

    captured = capsys.readouterr()
    report = json.loads(captured.out)
    INSTALL_SOP_VALIDATOR.validate(report)
    assert exit_code == 10
    assert report["compatibility"] == {
        "deprecated_install_alias": True,
        "mode": "verify_only",
        "writes_performed": False,
        "replacement_command": ["dcc-mcp-tiled-doctor", "doctor", "--json"],
    }
    assert "deprecated" in captured.err.lower()


def test_doctor_reports_invalid_environment_as_configuration_preflight(monkeypatch, capsys) -> None:
    monkeypatch.setenv("DCC_MCP_TILED_MAX_TIMEOUT_SECS", "not-a-number")

    exit_code = install.main(["doctor", "--json"])

    report = json.loads(capsys.readouterr().out)
    INSTALL_SOP_VALIDATOR.validate(report)
    assert exit_code == 10
    assert report["directly_usable"] is False
    assert report["failure"] == {
        "stage": "configuration_preflight",
        "reason": "invalid_environment",
    }
    assert report["next_steps"][0]["id"] == "fix-environment"
    assert report["next_steps"][0]["action"] == "fix_environment"
