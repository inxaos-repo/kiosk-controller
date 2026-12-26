"""Tests for /kiosk-sleep and /kiosk-wake routes (wlopm-based screen on/off)."""

import pytest


# -----------------------------------------------------------------------------
# /kiosk-sleep
# -----------------------------------------------------------------------------
async def test_sleep_success(client):
    resp = await client.post(
        "/kiosk-sleep/wallach",
        headers={"Authorization": "Bearer test-token"},
    )
    assert resp.status == 200
    body = await resp.json()
    assert body["slept"] is True
    assert body["kiosk"] == "wallach"


async def test_sleep_unknown_kiosk(client):
    resp = await client.post(
        "/kiosk-sleep/nonexistent",
        headers={"Authorization": "Bearer test-token"},
    )
    assert resp.status == 404
    body = await resp.json()
    assert "unknown kiosk" in body["error"]


async def test_sleep_requires_auth(client):
    resp = await client.post("/kiosk-sleep/wallach")
    assert resp.status == 401


async def test_sleep_wlr_randr_failure_returns_503(client, monkeypatch):
    """When wlr-randr exits non-zero, the route returns 503 with stderr."""
    from kiosk_controller import main as kc

    async def fake_ssh_exec_fail(kiosk, command):
        return (1, "", "wlr-randr: failed to connect to compositor")

    monkeypatch.setattr(kc, "_ssh_exec", fake_ssh_exec_fail)

    resp = await client.post(
        "/kiosk-sleep/wallach",
        headers={"Authorization": "Bearer test-token"},
    )
    assert resp.status == 503
    body = await resp.json()
    assert "wlr-randr --off failed" in body["error"]
    assert "compositor" in body["stderr"]
    assert body["kiosk"] == "wallach"


# -----------------------------------------------------------------------------
# /kiosk-wake
# -----------------------------------------------------------------------------
async def test_wake_success(client):
    resp = await client.post(
        "/kiosk-wake/wallach",
        headers={"Authorization": "Bearer test-token"},
    )
    assert resp.status == 200
    body = await resp.json()
    assert body["woken"] is True
    assert body["kiosk"] == "wallach"


async def test_wake_unknown_kiosk(client):
    resp = await client.post(
        "/kiosk-wake/nonexistent",
        headers={"Authorization": "Bearer test-token"},
    )
    assert resp.status == 404
    body = await resp.json()
    assert "unknown kiosk" in body["error"]


async def test_wake_requires_auth(client):
    resp = await client.post("/kiosk-wake/wallach")
    assert resp.status == 401


async def test_wake_wlr_randr_failure_returns_503(client, monkeypatch):
    from kiosk_controller import main as kc

    async def fake_ssh_exec_fail(kiosk, command):
        return (1, "", "wlr-randr: no outputs found")

    monkeypatch.setattr(kc, "_ssh_exec", fake_ssh_exec_fail)

    resp = await client.post(
        "/kiosk-wake/wallach",
        headers={"Authorization": "Bearer test-token"},
    )
    assert resp.status == 503
    body = await resp.json()
    assert "wlr-randr --on failed" in body["error"]
    assert "no outputs" in body["stderr"]


# -----------------------------------------------------------------------------
# Route registration
# -----------------------------------------------------------------------------
async def test_sleep_wake_routes_registered():
    """Both new routes appear in the app's router."""
    from kiosk_controller import main as kc

    app = kc.create_app()
    paths = {
        r.resource.canonical
        for r in app.router.routes()
        if hasattr(r.resource, "canonical")
    }
    routes_str = " ".join(paths)
    assert "/kiosk-sleep" in routes_str
    assert "/kiosk-wake" in routes_str
    # Sanity: existing routes still there too
    assert "/kiosk-reset" in routes_str
    assert "/kiosk-show-alias" in routes_str
    assert "/kiosk-reload" in routes_str


# -----------------------------------------------------------------------------
# Verify command shape passed to _ssh_exec (catches regressions if someone
# changes the wlopm invocation by mistake)
# -----------------------------------------------------------------------------
async def test_sleep_passes_wlr_randr_off_command(client, monkeypatch):
    from kiosk_controller import main as kc

    captured = {}

    async def fake_ssh_exec_capture(kiosk, command):
        captured["command"] = command
        captured["kiosk_ip"] = kiosk["ip"]
        return (0, "  Enabled: no\n", "")

    monkeypatch.setattr(kc, "_ssh_exec", fake_ssh_exec_capture)

    resp = await client.post(
        "/kiosk-sleep/wallach",
        headers={"Authorization": "Bearer test-token"},
    )
    assert resp.status == 200
    assert "wlr-randr" in captured["command"]
    assert "--off" in captured["command"]
    # No wlopm-style '*' wildcard in wlr-randr commands.
    assert "wlopm" not in captured["command"]
    assert captured["kiosk_ip"] == "192.168.3.91"


async def test_wake_passes_wlr_randr_on_command(client, monkeypatch):
    from kiosk_controller import main as kc

    captured = {}

    async def fake_ssh_exec_capture(kiosk, command):
        captured["command"] = command
        return (0, "  Enabled: yes\n", "")

    monkeypatch.setattr(kc, "_ssh_exec", fake_ssh_exec_capture)

    resp = await client.post(
        "/kiosk-wake/wallach",
        headers={"Authorization": "Bearer test-token"},
    )
    assert resp.status == 200
    assert "wlr-randr" in captured["command"]
    assert "--on" in captured["command"]
    assert "wlopm" not in captured["command"]


def test_sleep_wake_command_constants_are_defined():
    """SLEEP_COMMAND / WAKE_COMMAND are module-level so HA / Ansible debugging
    can introspect what's running without parsing handler source."""
    from kiosk_controller import main as kc

    assert hasattr(kc, "SLEEP_COMMAND")
    assert hasattr(kc, "WAKE_COMMAND")
    assert "wlr-randr" in kc.SLEEP_COMMAND
    assert "--off" in kc.SLEEP_COMMAND
    assert "wlr-randr" in kc.WAKE_COMMAND
    assert "--on" in kc.WAKE_COMMAND


# -----------------------------------------------------------------------------
# The answer follows the real output state, not the command's exit code
# -----------------------------------------------------------------------------
@pytest.mark.parametrize(
    "path, listing, status",
    [
        ("sleep", "HDMI-A-1\n  Enabled: no\n", 200),
        ("sleep", "HDMI-A-1\n  Enabled: yes\n", 503),
        ("sleep", "HDMI-A-1\n  Enabled: no\nHDMI-A-2\n  Enabled: yes\n", 503),
        ("sleep", "", 503),
        ("wake", "HDMI-A-1\n  Enabled: yes\n", 200),
        ("wake", "HDMI-A-1\n  Enabled: no\n", 503),
        ("wake", "", 503),
    ],
)
async def test_status_follows_the_real_output(client, monkeypatch, path, listing, status):
    from kiosk_controller import main as kc

    async def fake(kiosk, command):
        return (0, listing, "")

    monkeypatch.setattr(kc, "_ssh_exec", fake)
    resp = await client.post(f"/kiosk-{path}/wallach", headers={"Authorization": "Bearer test-token"})
    assert resp.status == status
    assert ("error" in await resp.json()) == (status != 200)


async def test_silent_kiosk_is_a_failure(client, monkeypatch):
    import asyncio

    from kiosk_controller import main as kc

    async def fake(kiosk, command):
        await asyncio.sleep(5)

    monkeypatch.setattr(kc, "_ssh_exec", fake)
    monkeypatch.setattr(kc, "SCREEN_TIMEOUT_SECONDS", 0.05)
    resp = await client.post("/kiosk-sleep/wallach", headers={"Authorization": "Bearer test-token"})
    assert resp.status == 503
    assert "no answer" in (await resp.json())["error"]


# -----------------------------------------------------------------------------
# WAKE_COMMAND in a real shell, against a fake wlr-randr that records its calls
# -----------------------------------------------------------------------------
FAKE_WLR_RANDR = """#!/bin/sh
cd "$(dirname "$0")"
if [ $# -eq 0 ]; then
  [ -e broken ] && { echo "failed to connect to display" >&2; exit 1; }
  for f in out.*; do
    [ -e "$f" ] || continue
    echo "${f#out.} \\"HP Inc. HP P241v (${f#out.})\\""
    echo "  Make: HP Inc."
    state=$(cat "$f")
    [ -n "$state" ] && echo "  Enabled: $state"
    echo "  Modes:"
    echo "    1920x1080 px, 60.000000 Hz (preferred, current)"
  done
  exit 0
fi
echo "$*" >> calls
echo yes > "out.$2"
"""


@pytest.mark.parametrize(
    "outputs, turned_on, status",
    [
        ({"HDMI-A-1": "yes"}, [], 200),
        ({"HDMI-A-1": "no"}, ["HDMI-A-1"], 200),
        ({"HDMI-A-1": "yes", "HDMI-A-2": "yes"}, [], 200),
        ({"HDMI-A-1": "yes", "HDMI-A-2": "no"}, ["HDMI-A-2"], 200),
        ({"HDMI-A-1": "no", "HDMI-A-2": "yes"}, ["HDMI-A-1"], 200),
        ({"HDMI-A-1": "no", "HDMI-A-2": "no"}, ["HDMI-A-1", "HDMI-A-2"], 200),
        # State missing or unknown: turned on, as before.
        ({"HDMI-A-1": ""}, ["HDMI-A-1"], 200),
        ({"HDMI-A-1": "", "HDMI-A-2": "yes"}, ["HDMI-A-1"], 200),
        ({"HDMI-A-1": "yes", "HDMI-A-2": ""}, ["HDMI-A-2"], 200),
        ({"HDMI-A-1": "maybe"}, ["HDMI-A-1"], 200),
        # Nothing listed, or wlr-randr itself fails: xargs gets no input.
        ({}, [], 503),
        (None, [], 503),
    ],
)
@pytest.mark.parametrize("kiosk", ["wallach", "ecaz"])
async def test_wake_turns_on_only_what_is_off(
    client, monkeypatch, tmp_path, caplog, kiosk, outputs, turned_on, status
):
    import os
    import subprocess

    from kiosk_controller import main as kc

    script = tmp_path / "wlr-randr"
    script.write_text(FAKE_WLR_RANDR)
    script.chmod(0o755)
    if outputs is None:
        (tmp_path / "broken").touch()
    for name, state in (outputs or {}).items():
        (tmp_path / f"out.{name}").write_text(state)

    async def real_shell(_kiosk, command):
        env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}
        r = subprocess.run(["sh", "-c", command], capture_output=True, text=True, env=env)
        return r.returncode, r.stdout, r.stderr

    monkeypatch.setattr(kc, "_ssh_exec", real_shell)
    monkeypatch.setattr(kc, "get_kiosk", lambda name: {"ip": "192.0.2.1"})
    with caplog.at_level("INFO", logger="kiosk-controller"):
        resp = await client.post(
            f"/kiosk-wake/{kiosk}", headers={"Authorization": "Bearer test-token"}
        )

    assert resp.status == status
    calls = tmp_path / "calls"
    ran = calls.read_text().splitlines() if calls.exists() else []
    assert ran == [f"--output {name} --on" for name in turned_on]
    if status == 200:
        assert f"turned_on={','.join(turned_on) or 'none (already on)'}" in caplog.text
