"""Tests for single-connector sidecar filtering in stovo-connector host CLI."""

from __future__ import annotations

from click.testing import CliRunner

from stovo_connector_sdk import cli as sdk_cli


def test_host_filters_to_single_connector_kind(monkeypatch) -> None:
    captured = {}

    def fake_uvicorn_run(app, **kwargs):
        captured["app"] = app
        captured["kwargs"] = kwargs

    monkeypatch.setattr(sdk_cli.uvicorn, "run", fake_uvicorn_run)

    runner = CliRunner()
    result = runner.invoke(
        sdk_cli.cli,
        ["host", "--dir", "./connectors", "--connector", "gmail", "--token", "tok-1"],
    )
    assert result.exit_code == 0, result.output
    assert "Discovered 1 connector(s): gmail" in result.output


def test_host_rejects_unknown_connector_kind() -> None:
    runner = CliRunner()
    result = runner.invoke(
        sdk_cli.cli,
        ["host", "--dir", "./connectors", "--connector", "nonexistent", "--token", "tok-1"],
    )
    assert result.exit_code != 0
    assert "not found" in result.output
