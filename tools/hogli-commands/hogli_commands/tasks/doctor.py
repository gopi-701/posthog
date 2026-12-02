from __future__ import annotations

import os
import sys
import json
import tomllib
import contextlib
import subprocess
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import click
from hogli.manifest import REPO_ROOT, get_manifest

from hogli_commands import (
    doctor as hogli_doctor,
    env_file,
)
from hogli_commands.devbox import coder, secrets_lend
from hogli_commands.devbox.cli import _skip_startup_wait
from hogli_commands.doctor import CheckResult, CheckStatus
from hogli_commands.tasks import _shared
from hogli_commands.tasks._shared import (
    ENV,
    ENV_LOCAL,
    GATEWAY_PRODUCT,
    GATEWAY_URL,
    LEGACY_KEYS,
    LOCAL_HOSTS,
    MODAL_KEYS,
    PROVIDER,
    TOKEN_KEY,
)

Status = Literal["pass", "warn", "fail", "skip"]
ModalVerdict = Literal["accepted", "rejected", "unreachable", "missing"]
NamedCheck = tuple[str, Callable[[], CheckResult]]
EnvFiles = Mapping[str, Mapping[str, list[str]]]

TRACKED_KEYS = (
    "SANDBOX_PROVIDER",
    *MODAL_KEYS,
    "SANDBOX_AI_GATEWAY_URL",
    "SANDBOX_AI_GATEWAY_PRODUCTS",
    TOKEN_KEY,
    "SANDBOX_API_URL",
    "SANDBOX_MCP_URL",
)
FUNNEL_KEYS = ("SANDBOX_API_URL", "SANDBOX_MCP_URL")
LEGACY_GATEWAY_HOST = "gateway.us.posthog.com"
NGROK_MARKER = "ngrok"

SETUP_FIX = "hogli tasks:setup"
REFRESH_FIX = "hogli tasks:setup --refresh-token"
PRODUCTS_FIX = "hogli tasks:setup --products '*'"
FUNNEL_FIX = "hogli tasks:funnel up"
RESTART_FIX = f"re-activate flox, then {_shared.RESTART_COMMAND}"
REACTIVATE_FIX = "re-activate flox"
MODAL_FIX = SETUP_FIX
ORG_PLAN_FIX = "add posthog_code_usage to the org's product features"
DEVBOX_SSH_FIX = "hogli devbox:setup"

HTTP_TIMEOUT_SECONDS = (2.0, 3.0)
TOKEN_CHECK_TIMEOUT_SECONDS = 3.0
TAILSCALE_TIMEOUT_SECONDS = 3.0
MODAL_TIMEOUT_SECONDS = 8.0
REMOTE_TIMEOUT_SECONDS = 90
PS_TIMEOUT_SECONDS = 3.0
DB_CONNECT_TIMEOUT_SECONDS = 3
BUDGET_WARN_USD = 2.0
WORKER_MARKERS = ("start_temporal_worker", "development-task-queue")
ORG_LIMIT = 50
DATABASE_URL_DEFAULT = "postgres://posthog:posthog@127.0.0.1:5432/posthog"
MODAL_REJECTED_EXIT_CODE = 3
MODAL_MISSING_EXIT_CODE = 4
MODAL_TOML_PATH = Path.home() / ".modal.toml"

MODAL_VERIFY_SCRIPT = f"""
import os, sys
try:
    from modal.client import Client
    from modal.config import config
    from modal.exception import AuthError
except ImportError:
    sys.exit({MODAL_MISSING_EXIT_CODE})
try:
    Client.verify(config["server_url"], (os.environ["MODAL_TOKEN_ID"], os.environ["MODAL_TOKEN_SECRET"]))
except AuthError:
    sys.exit({MODAL_REJECTED_EXIT_CODE})
"""
ORG_PLAN_SQL = """
SELECT name,
       is_active IS NOT FALSE AND EXISTS (
           SELECT 1 FROM unnest(coalesce(available_product_features, '{}')) AS feature
           WHERE feature->>'key' = 'posthog_code_usage'
       )
FROM posthog_organization
ORDER BY created_at
LIMIT %s
"""

STATUS_NAMES: Mapping[CheckStatus, Status] = {
    CheckStatus.OK: "pass",
    CheckStatus.WARNING: "warn",
    CheckStatus.ERROR: "fail",
    CheckStatus.SKIP: "skip",
}
STATUSES: Mapping[str, CheckStatus] = {name: status for status, name in STATUS_NAMES.items()}
STYLES: Mapping[CheckStatus, tuple[str, str | None]] = {
    CheckStatus.OK: ("✓", "green"),
    CheckStatus.WARNING: ("!", "yellow"),
    CheckStatus.ERROR: ("✗", "red"),
    CheckStatus.SKIP: ("-", None),
}


@dataclass(frozen=True)
class FunnelProbe:
    key: str
    service: str
    method: str
    path: str
    expected: int
    ungated: tuple[int, ...]


FunnelCheck = Literal["funnel_api", "funnel_mcp"]
FUNNEL_PROBES: Mapping[FunnelCheck, FunnelProbe] = {
    "funnel_api": FunnelProbe("SANDBOX_API_URL", "the local API", "GET", "/api/users/@me/", 404, (200, 401, 403)),
    "funnel_mcp": FunnelProbe("SANDBOX_MCP_URL", "the MCP server", "POST", "", 401, ()),
}


@dataclass(frozen=True)
class Env:
    files: EnvFiles
    raw: EnvFiles
    shell: Mapping[str, str]
    secret_marker: str | None

    @classmethod
    def from_texts(cls, texts: Mapping[str, str], shell: Mapping[str, str], secret_marker: str | None) -> Env:
        texts = {name: texts.get(name, "") for name in (ENV, ENV_LOCAL)}
        raw = {name: env_file.values(text, unquote=False) for name, text in texts.items()}
        return cls(files=_shared.parsed_env(texts), raw=raw, shell=shell, secret_marker=secret_marker)

    def get(self, key: str) -> str | None:
        return _shared.effective(self.files, key) or _shared.lent_secrets(self.shell).get(key)

    def source(self, key: str) -> str | None:
        value = self.get(key)
        if value is None:
            return None
        if _shared.effective(self.files, key) is None:
            return "lent"
        return ENV if self.files[ENV].get(key, [""])[-1] == value else ENV_LOCAL

    def is_reference(self, key: str) -> bool:
        value = self.get(key)
        if not self.secret_marker or value is None:
            return False
        return self.secret_marker in value

    def loaded(self, key: str) -> set[str | None]:
        return {self.get(key), _shared.effective(self.raw, key)}

    def local(self, key: str) -> set[str]:
        return {values[0] for files in (self.files, self.raw) if (values := files[ENV_LOCAL].get(key))}


@click.command(name="tasks:doctor", help="Check local setup.")
@click.option("--json", "as_json", is_flag=True, help="JSON output.")
@click.option(
    "--devbox",
    "devbox_name",
    help="Check this devbox from the laptop.",
)
@click.option("--funnel-host", hidden=True)
def tasks_doctor(as_json: bool, devbox_name: str | None, funnel_host: str | None) -> None:
    secrets = get_manifest().secrets_config
    secret_marker = secrets["marker"] if secrets is not None else None
    if devbox_name is not None:
        devbox_name = _resolve_devbox(devbox_name)
    results = run_checks(Path(REPO_ROOT), os.environ, devbox_name, secret_marker, funnel_host)
    if as_json:
        _shared.echo(json.dumps(report(results), indent=2, ensure_ascii=False))
    else:
        _print(results)
    if any(result.status == CheckStatus.ERROR for result in results):
        raise SystemExit(1)


def _resolve_devbox(target: str) -> str:
    try:
        with contextlib.redirect_stdout(sys.stderr):
            return _shared.resolve_devbox(target)
    except (OSError, click.ClickException, SystemExit):
        return target


def report(results: list[CheckResult]) -> dict[str, object]:
    return {
        "ok": all(result.status != CheckStatus.ERROR for result in results),
        "checks": [
            {
                "name": result.name,
                "status": STATUS_NAMES[result.status],
                "reason": result.summary,
                "fix": result.remediation,
            }
            for result in results
        ],
        "fixes": _fixes(results),
    }


def run_checks(
    root: Path,
    environ: Mapping[str, str],
    devbox_name: str | None,
    secret_marker: str | None,
    funnel_host: str | None = None,
) -> list[CheckResult]:
    if devbox_name is not None:
        return _devbox_checks(devbox_name)
    texts = _shared.read_env(root)
    env = Env.from_texts(texts, environ, secret_marker)
    on_box = environ.get("CODER_WORKSPACE_NAME")
    funnel_fix = f"on the laptop: {FUNNEL_FIX} --devbox {on_box}" if on_box else FUNNEL_FIX
    return hogli_doctor.run_checks(
        [
            *_env_checks(env, funnel_fix),
            ("funnel_public", lambda: check_funnel_public(env, _tailscale_dns(), funnel_fix)),
            ("shell", lambda: check_shell(env)),
            ("worker", lambda: check_worker(env)),
            ("devbox", lambda: check_on_box(env, on_box, funnel_host)),
            ("org_plan", lambda: check_org_plan(env)),
        ]
    )


def _devbox_checks(devbox_name: str) -> list[CheckResult]:
    laptop_dns = _tailscale_dns()
    with ThreadPoolExecutor(max_workers=2) as pool:
        remote = pool.submit(_box_results, devbox_name, laptop_dns)
        forward = pool.submit(_port_forward, devbox_name)
        box_results, forward_result = remote.result(), forward.result()
    if box_results is None:
        return [CheckResult("devbox", CheckStatus.ERROR, f"no ssh to {devbox_name}", DEVBOX_SSH_FIX), forward_result]
    urls = _shared.funnel_urls(laptop_dns) if laptop_dns else {}
    laptop = Env.from_texts({ENV: "".join(f"{key}={value}\n" for key, value in urls.items())}, {}, None)
    funnel_fix = f"{FUNNEL_FIX} --devbox {devbox_name}"
    (public,) = hogli_doctor.run_checks(
        [("funnel_public", lambda: check_funnel_public(laptop, laptop_dns, funnel_fix))]
    )
    return [*(result for result in box_results if result.name != "funnel_public"), public, forward_result]


def _box_results(devbox_name: str, laptop_dns: str | None) -> list[CheckResult] | None:
    args = ["tasks:doctor", "--json", *(["--funnel-host", laptop_dns] if laptop_dns else [])]
    try:
        with contextlib.redirect_stdout(sys.stderr):
            secrets_lend.install_box_script(devbox_name)
        _skip_startup_wait()
        completed = coder.run_in_workspace(
            devbox_name,
            [*secrets_lend.OPTIONAL_LENT_RUNNER, "./bin/hogli", *args],
            timeout=REMOTE_TIMEOUT_SECONDS,
            in_flox=True,
        )
    except (OSError, SystemExit, subprocess.TimeoutExpired):
        return None
    report = coder.remote_json(completed.stdout)
    checks = report.get("checks") if report is not None else None
    if not isinstance(checks, list):
        return None
    return [CheckResult(check["name"], STATUSES[check["status"]], check["reason"], check["fix"]) for check in checks]


def _env_checks(env: Env, funnel_fix: str) -> list[NamedCheck]:
    return [
        ("provider", lambda: check_provider(env)),
        ("shadowing", lambda: check_shadowing(env)),
        ("modal", lambda: check_modal(env)),
        ("gateway_url", lambda: check_gateway_url(env)),
        ("gateway_products", lambda: check_gateway_products(env)),
        ("dev_token", lambda: check_dev_token(env, datetime.now(UTC))),
        ("funnel_api", lambda: check_funnel(env, "funnel_api", funnel_fix)),
        ("funnel_mcp", lambda: check_funnel(env, "funnel_mcp", funnel_fix)),
        ("legacy_keys", lambda: check_legacy_keys(env)),
        ("ngrok", lambda: check_ngrok(env)),
    ]


def check_provider(env: Env) -> CheckResult:
    value = env.get("SANDBOX_PROVIDER")
    source = env.source("SANDBOX_PROVIDER")
    if value == PROVIDER:
        return CheckResult("provider", CheckStatus.OK, f"{value} (from {source})")
    if value is None:
        return CheckResult("provider", CheckStatus.ERROR, "unset", SETUP_FIX)
    return CheckResult("provider", CheckStatus.ERROR, f"{value!r} in {source}", SETUP_FIX)


def check_shadowing(env: Env) -> CheckResult:
    local = env.files[ENV_LOCAL]
    shadowed = [key for key in TRACKED_KEYS if key in env.files[ENV] and key in local and env.get(key) != local[key][0]]
    if not shadowed:
        return CheckResult("shadowing", CheckStatus.OK, "none")
    keys = ", ".join(shadowed)
    reason = f"{ENV} hides {ENV_LOCAL}: {keys}"
    return CheckResult("shadowing", CheckStatus.WARNING, reason, f"keep {keys} in one file")


def check_shell(env: Env) -> CheckResult:
    stale = [
        key
        for key in TRACKED_KEYS
        if key in env.shell
        and env.get(key) is not None
        and not env.is_reference(key)
        and env.shell[key] not in env.loaded(key) | env.local(key)
    ]
    if not stale:
        return CheckResult("shell", CheckStatus.OK, "matches env files")
    return CheckResult("shell", CheckStatus.WARNING, f"stale: {', '.join(stale)}", REACTIVATE_FIX)


def check_modal(env: Env) -> CheckResult:
    token_id, secret = (env.get(key) for key in MODAL_KEYS)
    source = ""
    if not token_id or not secret:
        toml_token = modal_toml_token(MODAL_TOML_PATH)
        if toml_token is None:
            return CheckResult("modal", CheckStatus.ERROR, "unset", MODAL_FIX)
        (token_id, secret), source = toml_token, f", {MODAL_TOML_PATH.name}"
    elif any(env.is_reference(key) for key in MODAL_KEYS):
        return CheckResult("modal", CheckStatus.SKIP, "1Password ref")
    verdict = modal_verify(token_id, secret)
    masked = _shared.mask_secret(token_id)
    if verdict == "accepted":
        return CheckResult("modal", CheckStatus.OK, f"accepted ({masked}{source})")
    if verdict == "rejected":
        return CheckResult("modal", CheckStatus.ERROR, f"rejected ({masked})", MODAL_FIX)
    if verdict == "missing":
        return CheckResult("modal", CheckStatus.WARNING, "modal package missing, unchecked")
    return CheckResult("modal", CheckStatus.WARNING, "Modal unreachable, unchecked")


def modal_toml_token(path: Path) -> tuple[str, str] | None:
    try:
        profiles = tomllib.loads(path.read_text())
    except (OSError, tomllib.TOMLDecodeError):
        return None
    candidates = [profile for profile in profiles.values() if isinstance(profile, dict)]
    active = [profile for profile in candidates if profile.get("active")]
    chosen = active[0] if active else candidates[0] if len(candidates) == 1 else None
    if chosen is None or not chosen.get("token_id") or not chosen.get("token_secret"):
        return None
    return str(chosen["token_id"]), str(chosen["token_secret"])


def modal_verify(token_id: str, secret: str) -> ModalVerdict:
    completed = _run(
        [sys.executable, "-P", "-c", MODAL_VERIFY_SCRIPT],
        timeout_seconds=MODAL_TIMEOUT_SECONDS,
        env={**os.environ, "MODAL_TOKEN_ID": token_id, "MODAL_TOKEN_SECRET": secret},
    )
    if completed is None:
        return "unreachable"
    if completed.returncode == 0:
        return "accepted"
    if completed.returncode == MODAL_REJECTED_EXIT_CODE:
        return "rejected"
    if completed.returncode == MODAL_MISSING_EXIT_CODE:
        return "missing"
    return "unreachable"


def check_gateway_url(env: Env) -> CheckResult:
    value = env.get("SANDBOX_AI_GATEWAY_URL")
    if value == GATEWAY_URL:
        return CheckResult("gateway_url", CheckStatus.OK, value)
    if value is None:
        return CheckResult("gateway_url", CheckStatus.ERROR, "unset", SETUP_FIX)
    if urlsplit(value).hostname == LEGACY_GATEWAY_HOST:
        reason = f"{value} is the legacy gateway"
        return CheckResult("gateway_url", CheckStatus.ERROR, reason, SETUP_FIX)
    return CheckResult("gateway_url", CheckStatus.ERROR, f"{value}, expected {GATEWAY_URL}", SETUP_FIX)


def check_gateway_products(env: Env) -> CheckResult:
    products = _shared.product_entries(env.get("SANDBOX_AI_GATEWAY_PRODUCTS"))
    if products == [_shared.ALL_PRODUCTS]:
        return CheckResult("gateway_products", CheckStatus.OK, f"{_shared.ALL_PRODUCTS} (all)")
    if GATEWAY_PRODUCT in products:
        return CheckResult("gateway_products", CheckStatus.OK, ",".join(products))
    if not products:
        return CheckResult("gateway_products", CheckStatus.ERROR, "unset", SETUP_FIX)
    reason = f"list lacks {GATEWAY_PRODUCT}"
    return CheckResult("gateway_products", CheckStatus.ERROR, reason, PRODUCTS_FIX)


def check_dev_token(env: Env, now: datetime) -> CheckResult:
    token = env.get(TOKEN_KEY)
    if not token:
        return CheckResult("dev_token", CheckStatus.ERROR, "unset", SETUP_FIX)
    if env.is_reference(TOKEN_KEY):
        return CheckResult("dev_token", CheckStatus.SKIP, "1Password ref")
    masked = _shared.mask_secret(token)
    health = _shared.token_health(token, timeout_seconds=TOKEN_CHECK_TIMEOUT_SECONDS)
    problem = (health.problem or "").replace(token, masked)
    if health.state == "unchecked":
        return CheckResult("dev_token", CheckStatus.WARNING, f"{masked}: {problem}")
    if health.state == "dead":
        return CheckResult("dev_token", CheckStatus.ERROR, f"{masked}: {problem}", REFRESH_FIX)
    assert health.expires_at is not None
    budget = ""
    if health.remaining_usd is not None:
        cap = "" if health.cap_usd is None else f" of ${health.cap_usd:.2f}"
        budget = f", ${health.remaining_usd:.2f}{cap} left"
    detail = f"{masked} expires in {_duration(health.expires_at - now)}{budget}"
    if health.state == "expiring":
        return CheckResult("dev_token", CheckStatus.WARNING, detail, REFRESH_FIX)
    if health.remaining_usd is not None and health.remaining_usd < BUDGET_WARN_USD:
        return CheckResult("dev_token", CheckStatus.WARNING, f"{detail}, budget low", REFRESH_FIX)
    return CheckResult("dev_token", CheckStatus.OK, detail)


def check_funnel(env: Env, name: FunnelCheck, fix: str) -> CheckResult:
    spec = FUNNEL_PROBES[name]
    url = env.get(spec.key)
    problem = _public_url_problem(spec.key, url)
    if problem is not None:
        return CheckResult(name, CheckStatus.ERROR, problem, SETUP_FIX)
    assert url is not None
    expected = spec.expected
    check = _shared.ProbeCheck(
        name=name, method=spec.method, url=f"{url.rstrip('/')}{spec.path}", authorized=False, expected=expected
    )
    code = _shared.probe(check, timeout_seconds=HTTP_TIMEOUT_SECONDS).status
    if code == expected:
        return CheckResult(name, CheckStatus.OK, f"{url} gated ({code})")
    if code is None:
        return CheckResult(name, CheckStatus.ERROR, f"{url} not answering", fix)
    if code == 502:
        return CheckResult(name, CheckStatus.ERROR, f"{url} 502: {spec.service} down", RESTART_FIX)
    if code in spec.ungated:
        return CheckResult(name, CheckStatus.WARNING, f"{url} {code} without a token: ungated", fix)
    return CheckResult(name, CheckStatus.ERROR, f"{url} {code}, expected {expected}", fix)


def check_worker(env: Env) -> CheckResult:
    if sys.platform != "linux":
        return CheckResult("worker", CheckStatus.SKIP, f"unreadable on {sys.platform}")
    pids = worker_pids()
    if not pids:
        return CheckResult("worker", CheckStatus.SKIP, "not running")
    environs = [environ for environ in map(worker_environ, pids) if environ is not None]
    if not environs:
        return CheckResult("worker", CheckStatus.SKIP, "unreadable")
    stale = sorted(
        {
            key
            for environ in environs
            for key in TRACKED_KEYS
            if not env.is_reference(key) and environ.get(key) not in env.loaded(key)
        }
    )
    if not stale:
        return CheckResult("worker", CheckStatus.OK, "matches env files")
    return CheckResult("worker", CheckStatus.ERROR, f"stale: {', '.join(stale)}", RESTART_FIX)


def worker_pids() -> list[int]:
    completed = _run(["ps", "-eo", "pid=,args="], timeout_seconds=PS_TIMEOUT_SECONDS)
    if completed is None:
        return []
    pids: list[int] = []
    for line in completed.stdout.splitlines():
        pid, _, args = line.strip().partition(" ")
        executable = Path(args.split(" ", 1)[0]).name
        if executable.startswith("python") and all(marker in args for marker in WORKER_MARKERS):
            pids.append(int(pid))
    return pids


def worker_environ(pid: int) -> dict[str, str] | None:
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return None
    entries = (entry.decode("utf-8", "replace").partition("=") for entry in raw.split(b"\0") if entry)
    return {key: value for key, _, value in entries}


def check_on_box(env: Env, on_box: str | None, funnel_host: str | None) -> CheckResult:
    if not on_box:
        return CheckResult("devbox", CheckStatus.SKIP, "not on a devbox")
    if funnel_host is not None:
        wrong = [key for key, value in _shared.funnel_urls(funnel_host).items() if env.get(key) != value]
        if wrong:
            return CheckResult(
                "devbox",
                CheckStatus.ERROR,
                f"{', '.join(wrong)} not at {funnel_host}",
                f"on the laptop: {FUNNEL_FIX} --devbox {on_box}",
            )
        return CheckResult("devbox", CheckStatus.OK, f"{on_box}: URLs at {funnel_host}")
    host = urlsplit(env.get("SANDBOX_API_URL") or "").hostname
    if host is None:
        return CheckResult("devbox", CheckStatus.SKIP, f"{on_box}: SANDBOX_API_URL unset")
    return CheckResult("devbox", CheckStatus.OK, f"{on_box}: Funnel on {host}")


def _port_forward(devbox_name: str) -> CheckResult:
    closed = [str(port) for port in _shared.DEVBOX_FORWARD_PORTS if not _shared.port_open(port)]
    if not closed:
        return CheckResult("forward", CheckStatus.OK, f"port forward to {devbox_name} up")
    reason = f"port forward down ({', '.join(closed)})"
    return CheckResult("forward", CheckStatus.ERROR, reason, f"{FUNNEL_FIX} --devbox {devbox_name}")


def check_funnel_public(env: Env, local_dns: str | None, fix: str) -> CheckResult:
    api_url, mcp_url = (env.get(key) or "" for key in FUNNEL_KEYS)
    host = urlsplit(api_url).hostname
    if host is None:
        return CheckResult("funnel_public", CheckStatus.SKIP, "SANDBOX_API_URL is unset")
    if local_dns is None:
        return CheckResult("funnel_public", CheckStatus.SKIP, "Tailscale not connected")
    if host != local_dns:
        reason = f"Funnel on {host}: check there"
        return CheckResult("funnel_public", CheckStatus.SKIP, reason)
    allowed = funnel_allowed()
    if allowed is None:
        return CheckResult("funnel_public", CheckStatus.WARNING, "tailscale funnel status unreadable", fix)
    ports = sorted(
        {urlsplit(url).port or _shared.FUNNEL_API_PORT for url in (api_url, mcp_url) if urlsplit(url).hostname == host}
    )
    private = [str(port) for port in ports if f"{host}:{port}" not in allowed]
    if private:
        reason = f"port {', '.join(private)} tailnet-only"
        return CheckResult("funnel_public", CheckStatus.ERROR, reason, fix)
    return CheckResult("funnel_public", CheckStatus.OK, f"public on {', '.join(map(str, ports))}")


def funnel_allowed() -> set[str] | None:
    try:
        status = _shared.funnel_config(timeout_seconds=TAILSCALE_TIMEOUT_SECONDS)
    except click.ClickException:
        return None
    configs = [status, *(status.get("Foreground") or {}).values()]
    return {host_port for config in configs for host_port, on in (config.get("AllowFunnel") or {}).items() if on}


def _tailscale_dns() -> str | None:
    return coder.tailscale_self_dns(timeout_seconds=TAILSCALE_TIMEOUT_SECONDS)


def check_org_plan(env: Env) -> CheckResult:
    orgs = org_plans(env.get("DATABASE_URL") or env.shell.get("DATABASE_URL") or DATABASE_URL_DEFAULT)
    if orgs is None:
        return CheckResult("org_plan", CheckStatus.SKIP, "Postgres unreachable")
    if not orgs:
        return CheckResult("org_plan", CheckStatus.SKIP, "no orgs yet")
    free = [name for name, paid in orgs if not paid]
    if not free:
        return CheckResult("org_plan", CheckStatus.OK, "all paid")
    names = ", ".join(free[:3]) + (f" and {len(free) - 3} more" if len(free) > 3 else "")
    total = f"the first {ORG_LIMIT}" if len(orgs) == ORG_LIMIT else str(len(orgs))
    reason = f"{len(free)} of {total} orgs on the free plan: {names}"
    return CheckResult("org_plan", CheckStatus.WARNING, reason, ORG_PLAN_FIX)


def org_plans(dsn: str) -> list[tuple[str, bool]] | None:
    try:
        import psycopg
    except ImportError:
        return None
    try:
        with psycopg.connect(dsn, connect_timeout=DB_CONNECT_TIMEOUT_SECONDS, autocommit=False) as connection:
            connection.read_only = True
            rows = connection.execute(ORG_PLAN_SQL, (ORG_LIMIT,)).fetchall()
    except psycopg.Error:
        return None
    return [(str(name), bool(paid)) for name, paid in rows]


def check_legacy_keys(env: Env) -> CheckResult:
    found = [
        f"{key} in {name}"
        for name in (ENV, ENV_LOCAL)
        for key in LEGACY_KEYS
        if any(_shared.disable_reason(key, value) is not None for value in env.files[name].get(key, []))
    ]
    if not found:
        return CheckResult("legacy_keys", CheckStatus.OK, "none")
    return CheckResult("legacy_keys", CheckStatus.WARNING, f"{', '.join(found)}", SETUP_FIX)


def check_ngrok(env: Env) -> CheckResult:
    found = [
        (key, name)
        for name in (ENV, ENV_LOCAL)
        for key, values in env.files[name].items()
        if any(NGROK_MARKER in value for value in values)
    ]
    if not found:
        return CheckResult("ngrok", CheckStatus.OK, "none")
    listed = ", ".join(f"{key} in {name}" for key, name in found)
    manual = sorted({key for key, _ in found if key not in FUNNEL_KEYS})
    fix = f"replace {', '.join(manual)}" if manual else SETUP_FIX
    return CheckResult("ngrok", CheckStatus.WARNING, f"{listed}", fix)


def _run(
    command: list[str], *, timeout_seconds: float, env: Mapping[str, str] | None = None
) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            command,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _public_url_problem(key: str, url: str | None) -> str | None:
    if not url:
        return f"{key} is unset"
    host = urlsplit(url).hostname or ""
    if NGROK_MARKER in host:
        return f"{key} is an ngrok URL ({url}); local runs use Tailscale Funnel now"
    if host in LOCAL_HOSTS:
        return f"{key} is {url}, which Modal cannot reach"
    return None


def _duration(left: timedelta) -> str:
    if left <= timedelta(0):
        return "0m (expired)"
    hours, seconds = divmod(int(left.total_seconds()), 3600)
    days, hours = divmod(hours, 24)
    if days:
        return f"{days}d {hours}h"
    return f"{hours}h {seconds // 60}m"


def _fixes(results: list[CheckResult]) -> list[str]:
    fixes: list[str] = []
    for result in results:
        if (
            result.status in (CheckStatus.WARNING, CheckStatus.ERROR)
            and result.remediation
            and result.remediation not in fixes
        ):
            fixes.append(result.remediation)
    return fixes


def _print(results: list[CheckResult]) -> None:
    _shared.echo(click.style("Local Tasks on Modal", bold=True))
    width = max(len(result.name) for result in results)
    for result in results:
        mark, color = STYLES[result.status]
        name = click.style(f"{result.name:<{width}}", bold=True)
        _shared.echo(f"  {click.style(mark, fg=color)} {name}  {result.summary}")
    _shared.print_remaining({fix: fix for fix in _fixes(results)})
