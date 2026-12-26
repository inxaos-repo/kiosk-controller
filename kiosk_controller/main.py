"""
kiosk_controller/main.py — HTTP daemon for HA-driven kiosk wake/reload.

Listens on 0.0.0.0:18080 by default.
Reads kiosk definitions from /etc/kiosk-controller/kiosks.yaml.

Endpoints:
  POST /kiosk-reload/<name>                  — reload current page (Ctrl+R via DevTools)
  POST /kiosk-reset/<name>                   — navigate to the kiosk's canonical kiosk_url
  POST /kiosk-show/<name>?url=<url>          — navigate to an arbitrary URL (admin)
  POST /kiosk-show-alias/<name>/<alias>      — navigate to a named dashboard alias
  POST /kiosk-sleep/<name>                   — turn screen OFF via wlr-randr (Wayland DPMS)
  POST /kiosk-wake/<name>                    — turn screen ON via wlr-randr (Wayland DPMS)
  GET  /kiosk-status/<name>                  — current tab URL + last-active timestamp
  GET  /healthz                              — daemon health

Authentication: Bearer token via KIOSK_CONTROLLER_TOKEN env var.

Per-request flow for /kiosk-reload/<name>:
  1. Look up kiosk config (IP, ssh_user, devtools_port)
  2. SSH to kiosk using asyncssh (password from env var)
  3. Via SSH: GET http://127.0.0.1:<devtools_port>/json/list  → WS debugger URL
  4. Open WebSocket, send Page.reload
  5. Close WS + SSH, return result

Dependencies: aiohttp, asyncssh, pyyaml
"""

import asyncio
import json
import logging
import os
import re
import time
from typing import Any

import aiohttp
import asyncssh
import yaml
from aiohttp import web

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)
log = logging.getLogger("kiosk-controller")

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
CONFIG_PATH = os.environ.get("KIOSK_CONFIG_PATH", "/etc/kiosk-controller/kiosks.yaml")
TOKEN = os.environ.get("KIOSK_CONTROLLER_TOKEN", "")
PORT = int(os.environ.get("KIOSK_CONTROLLER_PORT", "18080"))
HOST = os.environ.get("KIOSK_CONTROLLER_HOST", "0.0.0.0")

# Default cooldown (seconds) between successive /kiosk-wake or /kiosk-sleep
# requests for the same kiosk. Prevents HA motion-wake automation runaway
# loops from DDoSing the kiosk's sshd. Per-kiosk override available via
# `wake_cooldown_seconds` in kiosks.yaml. Set to 0 to disable globally.
WAKE_COOLDOWN_SECONDS = float(os.environ.get("KIOSK_WAKE_COOLDOWN_SECONDS", "30"))


def load_kiosks() -> dict[str, Any]:
    """Load kiosks.yaml and return the kiosks dict. Re-read each request so
    the operator can update without restarting the daemon."""
    try:
        with open(CONFIG_PATH) as f:
            data = yaml.safe_load(f)
        return data.get("kiosks", {}) if data else {}
    except FileNotFoundError:
        log.warning("Config file not found: %s", CONFIG_PATH)
        return {}
    except yaml.YAMLError as e:
        log.error("YAML parse error in %s: %s", CONFIG_PATH, e)
        return {}


def get_kiosk(name: str) -> dict[str, Any] | None:
    kiosks = load_kiosks()
    return kiosks.get(name)


# ---------------------------------------------------------------------------
# Wake/sleep rate-limit state
# ---------------------------------------------------------------------------
# Maps kiosk_name -> monotonic timestamp of the last wake or sleep attempt
# (successful OR failed). Failed attempts still count, so a wedged kiosk
# doesn't get hammered with retry traffic from HA motion sensors. State is
# in-memory and resets on daemon restart — acceptable because the daemon
# itself is stateless and a restart implies operator intent.
_last_dpms_attempt: dict[str, float] = {}


def _cooldown_for(kiosk: dict[str, Any]) -> float:
    """Return the cooldown window (seconds) for this kiosk.

    Per-kiosk `wake_cooldown_seconds` in kiosks.yaml overrides the global
    KIOSK_WAKE_COOLDOWN_SECONDS env var. A value of 0 disables the guard.
    """
    override = kiosk.get("wake_cooldown_seconds")
    if override is None:
        return WAKE_COOLDOWN_SECONDS
    try:
        return float(override)
    except (TypeError, ValueError):
        log.warning(
            "Invalid wake_cooldown_seconds=%r for kiosk; falling back to default %ss",
            override, WAKE_COOLDOWN_SECONDS,
        )
        return WAKE_COOLDOWN_SECONDS


def _check_dpms_cooldown(name: str, kiosk: dict[str, Any]) -> web.Response | None:
    """Return a 429 response if `name` is inside its cooldown window, else None.

    Records the attempt timestamp as a side-effect when allowing through, so
    the next call within `cooldown` seconds is throttled. Failed-but-attempted
    requests still consume the window — see module-level note on why.
    """
    cooldown = _cooldown_for(kiosk)
    if cooldown <= 0:
        return None

    now = time.monotonic()
    last = _last_dpms_attempt.get(name)
    if last is not None:
        elapsed = now - last
        if elapsed < cooldown:
            remaining = round(cooldown - elapsed, 1)
            log.info(
                "throttled kiosk=%s remaining=%.1fs cooldown=%.1fs",
                name, remaining, cooldown,
            )
            return web.json_response(
                {
                    "throttled": True,
                    "kiosk": name,
                    "remaining_seconds": remaining,
                    "cooldown_seconds": cooldown,
                    "message": (
                        f"kiosk={name} is in cooldown; wait {remaining}s before retrying"
                    ),
                },
                status=429,
                headers={"Retry-After": str(int(remaining) + 1)},
            )

    _last_dpms_attempt[name] = now
    return None


def _reset_dpms_cooldown_state() -> None:
    """Test helper: wipe the in-memory cooldown state."""
    _last_dpms_attempt.clear()


# ---------------------------------------------------------------------------
# Auth middleware
# ---------------------------------------------------------------------------
@web.middleware
async def auth_middleware(request: web.Request, handler):
    if request.path in ("/healthz",):
        return await handler(request)
    if not TOKEN:
        log.warning("No KIOSK_CONTROLLER_TOKEN set — accepting all requests (insecure)")
        return await handler(request)
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer ") or auth[len("Bearer "):] != TOKEN:
        return web.json_response({"error": "unauthorized"}, status=401)
    return await handler(request)


# ---------------------------------------------------------------------------
# SSH + DevTools helpers
# ---------------------------------------------------------------------------
async def _ssh_get(kiosk: dict[str, Any], path: str) -> bytes:
    """Run `curl -s http://127.0.0.1:<port><path>` over SSH and return output."""
    ip = kiosk["ip"]
    user = kiosk.get("ssh_user", "damon")
    port_devtools = kiosk.get("devtools_port", 9222)
    connect_kwargs = _connect_kwargs(ip, user, kiosk)

    async with asyncssh.connect(**connect_kwargs) as conn:
        result = await conn.run(
            f"curl -s --max-time 5 http://127.0.0.1:{port_devtools}{path}",
            check=False,
        )
        if result.exit_status != 0:
            raise RuntimeError(
                f"Remote curl failed (exit {result.exit_status}): {result.stderr}"
            )
        return result.stdout.encode() if isinstance(result.stdout, str) else result.stdout


# ---------------------------------------------------------------------------
# Sleep/wake commands (wlr-randr based)
# ---------------------------------------------------------------------------
# Cage 0.2.0 (Trixie's packaged version) implements wlr-output-management-v1 but
# NOT wlr-output-power-management-v1, so we use wlr-randr (which uses the former
# protocol) instead of wlopm (which uses the latter).
#
# wlr-randr doesn't have wlopm's '*' wildcard for "all outputs," so we iterate:
# for sleep, list every enabled output and turn it off; for wake, turn on every
# output that isn't already on. `--on` is NOT a no-op on an output that is on: it
# sets the mode again and the monitor can blink, and Home Assistant repeats the wake
# every 5 minutes. An output without a readable "Enabled:" line is turned on anyway.
#
# For kiosks with multiple monitors where only ONE should be controlled, the
# future shape is a per-kiosk `wlr_output` field in kiosks.yaml. Not implemented
# in this version — single-monitor kiosks (the only kind we have today) are
# handled correctly by the iteration.
#
# The pipelines hide a failing first wlr-randr, and a compositor can refuse a change
# quietly. So each command ends by listing the outputs again, and _set_screen believes
# only that list.
_THEN_LIST = " && sleep 1 && wlr-randr"
SLEEP_COMMAND = (
    "wlr-randr | awk '/^[A-Z]/ {output=$1} /Enabled: yes/ {print output}' "
    "| xargs -r -I{} wlr-randr --output {} --off" + _THEN_LIST
)
WAKE_COMMAND = (
    "wlr-randr | awk '"
    "function flush() { if (output != \"\" && state != \"yes\") print output } "
    "/^[A-Z]/ {flush(); output=$1; state=\"\"} /^ *Enabled:/ {state=$2} END {flush()}' "
    # -t names each command it runs on stderr, so the log can say what was changed.
    "| xargs -r -t -I{} wlr-randr --output {} --on" + _THEN_LIST
)

# Below Home Assistant's own 10 s limit, so it gets our answer and not a timeout.
SCREEN_TIMEOUT_SECONDS = 8.0


async def _ssh_exec(kiosk: dict[str, Any], command: str) -> tuple[int, str, str]:
    """Run an arbitrary command over SSH and return (exit_status, stdout, stderr).

    Used by /kiosk-sleep + /kiosk-wake to invoke wlr-randr directly. wlr-randr
    needs the Wayland session env to find the compositor's socket; we set
    XDG_RUNTIME_DIR and WAYLAND_DISPLAY explicitly so the command works in a
    non-interactive SSH.
    """
    ip = kiosk["ip"]
    user = kiosk.get("ssh_user", "damon")
    connect_kwargs = _connect_kwargs(ip, user, kiosk)

    # Wrap the command so wlr-randr / wayland tools find the compositor.
    # `id -u` gives the user's UID, which is where systemd puts the runtime dir.
    wrapped = (
        "export XDG_RUNTIME_DIR=\"/run/user/$(id -u)\"; "
        "export WAYLAND_DISPLAY=\"${WAYLAND_DISPLAY:-wayland-0}\"; "
        f"{command}"
    )

    async with asyncssh.connect(**connect_kwargs) as conn:
        result = await conn.run(wrapped, check=False)
        stdout = result.stdout if isinstance(result.stdout, str) else result.stdout.decode()
        stderr = result.stderr if isinstance(result.stderr, str) else result.stderr.decode()
        return result.exit_status, stdout, stderr


async def _ssh_ws_send(kiosk: dict[str, Any], ws_url: str, message: dict) -> None:
    """Open a WebSocket (proxied through an SSH port-forward) and send one message.

    asyncssh supports local port forwarding; we use it to forward a random
    local port to 127.0.0.1:<devtools_port> on the kiosk, then connect to
    the forwarded port directly.
    """
    ip = kiosk["ip"]
    user = kiosk.get("ssh_user", "damon")
    port_devtools = kiosk.get("devtools_port", 9222)
    connect_kwargs = _connect_kwargs(ip, user, kiosk)

    # Extract the WS path from the full WS URL returned by DevTools.
    # ws_url looks like: ws://127.0.0.1:9222/devtools/page/<id>
    ws_path = ws_url.split(f"127.0.0.1:{port_devtools}", 1)[-1]

    async with asyncssh.connect(**connect_kwargs) as conn:
        async with conn.forward_local_port("127.0.0.1", 0, "127.0.0.1", port_devtools) as fwd:
            local_port = fwd.get_port()
            local_ws_url = f"ws://127.0.0.1:{local_port}{ws_path}"
            timeout = aiohttp.ClientTimeout(total=10)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.ws_connect(local_ws_url) as ws:
                    await ws.send_str(json.dumps(message))
                    # Wait briefly for a response (DevTools usually sends one)
                    try:
                        await asyncio.wait_for(ws.receive(), timeout=3.0)
                    except asyncio.TimeoutError:
                        pass  # Timeout is fine — command was sent


def _connect_kwargs(ip: str, user: str, kiosk: dict[str, Any]) -> dict[str, Any]:
    """asyncssh options for a kiosk: its SSH key if it has one, else its password."""
    kwargs: dict[str, Any] = {
        "host": ip,
        "username": user,
        "known_hosts": None,  # Skip host key check — homelab internal trust
    }
    if key_env := kiosk.get("ssh_key_env"):
        key = os.environ.get(key_env, "")
        if not key:
            raise RuntimeError(f"environment variable {key_env} holds no SSH key")
        kwargs["client_keys"] = [asyncssh.import_private_key(key)]
        kwargs["preferred_auth"] = "publickey"
    elif password := _resolve_password(kiosk):
        kwargs["password"] = password
        kwargs["preferred_auth"] = "password"
    return kwargs


def _resolve_password(kiosk: dict[str, Any]) -> str | None:
    """Resolve SSH password from env var reference in kiosk config."""
    env_var = kiosk.get("ssh_password_env")
    if env_var:
        return os.environ.get(env_var, "")
    # Fallback: direct password field (not recommended)
    return kiosk.get("ssh_password")


# ---------------------------------------------------------------------------
# Request handlers
# ---------------------------------------------------------------------------
async def handle_healthz(request: web.Request) -> web.Response:
    return web.json_response({"ok": True, "status": "live", "ts": int(time.time())})


async def handle_reload(request: web.Request) -> web.Response:
    name = request.match_info["name"]
    kiosk = get_kiosk(name)
    if not kiosk:
        return web.json_response({"error": f"unknown kiosk: {name}"}, status=404)

    log.info("reload request for kiosk=%s ip=%s", name, kiosk.get("ip"))
    try:
        tabs_raw = await _ssh_get(kiosk, "/json/list")
        tabs = json.loads(tabs_raw)
        if not tabs:
            return web.json_response(
                {"error": "no tabs found via DevTools"}, status=503
            )
        # Pick the first page-type tab (skip devtools protocol pages)
        tab = next(
            (t for t in tabs if t.get("type") == "page"),
            tabs[0],
        )
        ws_url = tab.get("webSocketDebuggerUrl", "")
        tab_url = tab.get("url", "unknown")

        if not ws_url:
            return web.json_response(
                {"error": "tab has no webSocketDebuggerUrl (already attached?)"}, status=503
            )

        await _ssh_ws_send(
            kiosk,
            ws_url,
            {"id": 1, "method": "Page.reload", "params": {"ignoreCache": True}},
        )
        log.info("reloaded kiosk=%s tab_url=%s", name, tab_url)
        return web.json_response({"reloaded": True, "tab_url": tab_url, "kiosk": name})

    except asyncssh.DisconnectError as e:
        log.error("SSH disconnect for kiosk=%s: %s", name, e)
        return web.json_response({"error": f"SSH error: {e}"}, status=503)
    except (ConnectionRefusedError, OSError) as e:
        log.error("SSH connection failed for kiosk=%s: %s", name, e)
        return web.json_response({"error": f"SSH connection failed: {e}"}, status=503)
    except Exception as e:  # pylint: disable=broad-except
        log.exception("Unexpected error for kiosk=%s", name)
        return web.json_response({"error": str(e)}, status=500)


def resolve_alias(kiosk: dict[str, Any], alias: str) -> tuple[str | None, list[str]]:
    """Look up an alias in the kiosk's dashboards map.

    Returns (url, available_aliases). url is None if the alias is missing.
    available_aliases is always populated (may be empty list).

    Pure function — no I/O, easy to unit test.
    """
    dashboards = kiosk.get("dashboards") or {}
    available = sorted(dashboards.keys())
    return dashboards.get(alias), available


async def _navigate_kiosk(kiosk: dict[str, Any], name: str, target_url: str) -> web.Response:
    """Shared navigation plumbing: DevTools list -> WS -> Page.navigate.

    Used by /kiosk-show, /kiosk-reset, and /kiosk-show-alias to avoid duplication.
    Returns the final JSON response (success or error). Callers add their own
    response fields by wrapping this in their handler.
    """
    try:
        tabs_raw = await _ssh_get(kiosk, "/json/list")
        tabs = json.loads(tabs_raw)
        if not tabs:
            return web.json_response({"error": "no tabs found via DevTools"}, status=503)

        tab = next((t for t in tabs if t.get("type") == "page"), tabs[0])
        ws_url = tab.get("webSocketDebuggerUrl", "")
        if not ws_url:
            return web.json_response(
                {"error": "tab has no webSocketDebuggerUrl"}, status=503
            )

        await _ssh_ws_send(
            kiosk,
            ws_url,
            {"id": 1, "method": "Page.navigate", "params": {"url": target_url}},
        )
        log.info("navigated kiosk=%s to %s", name, target_url)
        return web.json_response({"navigated": True, "url": target_url, "kiosk": name})

    except asyncssh.DisconnectError as e:
        log.error("SSH disconnect for kiosk=%s: %s", name, e)
        return web.json_response({"error": f"SSH error: {e}"}, status=503)
    except (ConnectionRefusedError, OSError) as e:
        log.error("SSH connection failed for kiosk=%s: %s", name, e)
        return web.json_response({"error": f"SSH connection failed: {e}"}, status=503)
    except Exception as e:  # pylint: disable=broad-except
        log.exception("Unexpected error for kiosk=%s", name)
        return web.json_response({"error": str(e)}, status=500)


async def handle_show(request: web.Request) -> web.Response:
    name = request.match_info["name"]
    target_url = request.rel_url.query.get("url", "")
    if not target_url:
        return web.json_response({"error": "?url= parameter required"}, status=400)

    kiosk = get_kiosk(name)
    if not kiosk:
        return web.json_response({"error": f"unknown kiosk: {name}"}, status=404)

    log.info("show request for kiosk=%s url=%s", name, target_url)
    return await _navigate_kiosk(kiosk, name, target_url)


async def handle_reset(request: web.Request) -> web.Response:
    """Navigate to the kiosk's canonical kiosk_url (the 'home' state).

    Intended to be called by HA's motion-wake automation after a sleep
    period — supports the 'sticky-until-sleep' UX where a user-chosen
    dashboard persists until the kiosk goes idle and wakes.
    """
    name = request.match_info["name"]
    kiosk = get_kiosk(name)
    if not kiosk:
        return web.json_response({"error": f"unknown kiosk: {name}"}, status=404)

    target_url = kiosk.get("kiosk_url")
    if not target_url:
        return web.json_response(
            {"error": f"kiosk has no kiosk_url configured", "kiosk": name},
            status=400,
        )

    log.info("reset request for kiosk=%s canonical_url=%s", name, target_url)
    resp = await _navigate_kiosk(kiosk, name, target_url)
    # If the navigation succeeded, augment the response with reset=True
    if resp.status == 200:
        body = json.loads(resp.body)
        body["reset"] = True
        return web.json_response(body)
    return resp


async def handle_show_alias(request: web.Request) -> web.Response:
    """Navigate to a named dashboard alias.

    Aliases are defined per-kiosk in the dashboards: block of kiosks.yaml.
    Returns 404 (with the list of available aliases) if the alias is missing,
    400 if the kiosk has no dashboards: block at all.
    """
    name = request.match_info["name"]
    alias = request.match_info["alias"]

    kiosk = get_kiosk(name)
    if not kiosk:
        return web.json_response({"error": f"unknown kiosk: {name}"}, status=404)

    dashboards = kiosk.get("dashboards")
    if not dashboards:
        return web.json_response(
            {"error": "kiosk has no dashboards configured", "kiosk": name},
            status=400,
        )

    target_url, available = resolve_alias(kiosk, alias)
    if target_url is None:
        return web.json_response(
            {
                "error": "unknown alias",
                "alias": alias,
                "kiosk": name,
                "available": available,
            },
            status=404,
        )

    log.info("show-alias request for kiosk=%s alias=%s url=%s", name, alias, target_url)
    resp = await _navigate_kiosk(kiosk, name, target_url)
    # If the navigation succeeded, augment the response with the alias name
    if resp.status == 200:
        body = json.loads(resp.body)
        body["alias"] = alias
        return web.json_response(body)
    return resp


async def _set_screen(name: str, kiosk: dict[str, Any], on: bool) -> web.Response:
    """Turn the screen on or off and answer 200 only if the outputs really are."""
    verb, flag = ("wake", "--on") if on else ("sleep", "--off")
    log.info("%s request for kiosk=%s", verb, name)

    def failed(error: str, status: int = 503, **extra: Any) -> web.Response:
        log.error("%s failed for kiosk=%s: %s %s", verb, name, error, extra.get("stderr", ""))
        return web.json_response({"error": error, "kiosk": name, **extra}, status=status)

    try:
        exit_status, stdout, stderr = await asyncio.wait_for(
            _ssh_exec(kiosk, WAKE_COMMAND if on else SLEEP_COMMAND), SCREEN_TIMEOUT_SECONDS
        )
    except asyncssh.Error as e:
        return failed(f"SSH error: {e}")
    except (asyncio.TimeoutError, TimeoutError):
        return failed(f"no answer from the kiosk within {SCREEN_TIMEOUT_SECONDS:g} s")
    except OSError as e:
        return failed(f"SSH connection failed: {e}")
    except Exception as e:  # pylint: disable=broad-except
        log.exception("Unexpected error for kiosk=%s", name)
        return failed(str(e), status=500)

    if exit_status != 0:
        return failed(f"wlr-randr {flag} failed (exit {exit_status})", stderr=stderr.strip())
    states = re.findall(r"^\s*Enabled: (yes|no)\s*$", stdout, re.MULTILINE)
    if not states:
        return failed("the kiosk lists no screen output")
    if any((state == "yes") != on for state in states):
        return failed(f"the screen is still {'off' if on else 'on'}")

    if on:
        changed = re.findall(r"^wlr-randr --output (\S+) --on\s*$", stderr, re.MULTILINE)
        log.info("woke kiosk=%s turned_on=%s", name, ",".join(changed) or "none (already on)")
    else:
        log.info("slept kiosk=%s", name)
    return web.json_response({"woken" if on else "slept": True, "kiosk": name})


async def handle_sleep(request: web.Request) -> web.Response:
    """Turn the kiosk's screen OFF via `wlr-randr ... --off`.

    Intended to be called by HA's loft-idle automation after >=15 min of no
    motion. Pairs with /kiosk-wake (called by the motion-wake automation).
    Idempotent — running on an already-off screen is a no-op.
    """
    name = request.match_info["name"]
    kiosk = get_kiosk(name)
    if not kiosk:
        return web.json_response({"error": f"unknown kiosk: {name}"}, status=404)

    throttled = _check_dpms_cooldown(name, kiosk)
    if throttled is not None:
        return throttled

    return await _set_screen(name, kiosk, on=False)


async def handle_wake(request: web.Request) -> web.Response:
    """Turn the kiosk's screen ON via `wlr-randr ... --on`.

    Intended to be called by HA's motion-wake automation. Preserves whatever
    dashboard was showing before the kiosk slept — does NOT reset to canonical.
    Idempotent — outputs that are already on are left alone, so they don't blink.
    """
    name = request.match_info["name"]
    kiosk = get_kiosk(name)
    if not kiosk:
        return web.json_response({"error": f"unknown kiosk: {name}"}, status=404)

    throttled = _check_dpms_cooldown(name, kiosk)
    if throttled is not None:
        return throttled

    return await _set_screen(name, kiosk, on=True)


async def handle_status(request: web.Request) -> web.Response:
    name = request.match_info["name"]
    kiosk = get_kiosk(name)
    if not kiosk:
        return web.json_response({"error": f"unknown kiosk: {name}"}, status=404)

    try:
        tabs_raw = await _ssh_get(kiosk, "/json/list")
        tabs = json.loads(tabs_raw)
        tab = next((t for t in tabs if t.get("type") == "page"), tabs[0] if tabs else {})
        return web.json_response(
            {
                "kiosk": name,
                "ip": kiosk.get("ip"),
                "tab_url": tab.get("url", "unknown"),
                "tab_title": tab.get("title", ""),
                "tab_id": tab.get("id", ""),
                "ts": int(time.time()),
            }
        )
    except asyncssh.DisconnectError as e:
        return web.json_response({"error": f"SSH error: {e}", "kiosk": name}, status=503)
    except (ConnectionRefusedError, OSError) as e:
        return web.json_response(
            {"error": f"SSH connection failed: {e}", "kiosk": name}, status=503
        )
    except Exception as e:  # pylint: disable=broad-except
        log.exception("Status check failed for kiosk=%s", name)
        return web.json_response({"error": str(e), "kiosk": name}, status=500)


# ---------------------------------------------------------------------------
# Prometheus metrics (minimal)
# ---------------------------------------------------------------------------
_request_counts: dict[str, int] = {}


async def handle_metrics(request: web.Request) -> web.Response:
    lines = ["# HELP kiosk_controller_requests_total Total requests by endpoint"]
    lines.append("# TYPE kiosk_controller_requests_total counter")
    for key, count in _request_counts.items():
        lines.append(f'kiosk_controller_requests_total{{endpoint="{key}"}} {count}')
    return web.Response(text="\n".join(lines) + "\n", content_type="text/plain")


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------
def create_app() -> web.Application:
    app = web.Application(middlewares=[auth_middleware])
    app.router.add_get("/healthz", handle_healthz)
    app.router.add_post("/kiosk-reload/{name}", handle_reload)
    app.router.add_post("/kiosk-reset/{name}", handle_reset)
    app.router.add_post("/kiosk-show/{name}", handle_show)
    app.router.add_post("/kiosk-show-alias/{name}/{alias}", handle_show_alias)
    app.router.add_post("/kiosk-sleep/{name}", handle_sleep)
    app.router.add_post("/kiosk-wake/{name}", handle_wake)
    app.router.add_get("/kiosk-status/{name}", handle_status)
    app.router.add_get("/metrics", handle_metrics)
    return app


if __name__ == "__main__":
    app = create_app()
    log.info("kiosk-controller starting on %s:%d", HOST, PORT)
    log.info("Config: %s", CONFIG_PATH)
    web.run_app(app, host=HOST, port=PORT, access_log=log)
