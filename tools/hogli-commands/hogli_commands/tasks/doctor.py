from __future__ import annotations

import os
import sys
import json
import contextlib
import subprocess
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import click
from hogli.manifest import REPO_ROOT, get_manifest

from hogli_commands import env_file
from hogli_commands.devbox import coder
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
Check = Callable[[], "Result"]
NamedCheck = tuple[str, Check]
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
PRODUCTS_FIX = f"hogli tasks:setup --products '*' (or add {GATEWAY_PRODUCT} to your list)"
FUNNEL_FIX = "hogli tasks:funnel up"
RESTART_FIX = f"re-activate flox, then run `{_shared.RESTART_COMMAND}`"
REACTIVATE_FIX = "re-activate flox"
MODAL_FIX = f"{SETUP_FIX} (or copy 'Modal Development Token' from the General vault in 1Password)"
ORG_PLAN_FIX = "add posthog_code_usage to the org's available_product_features, or pick a free-tier model"
DEVBOX_SSH_FIX = "hogli devbox:setup"

HTTP_TIMEOUT_SECONDS = (2.0, 3.0)
TOKEN_CHECK_TIMEOUT_SECONDS = 3.0
TAILSCALE_TIMEOUT_SECONDS = 3.0
MODAL_TIMEOUT_SECONDS = 8.0
SSH_TIMEOUT_SECONDS = 15.0
SSH_CONNECT_TIMEOUT_SECONDS = 10
PS_TIMEOUT_SECONDS = 3.0
DB_CONNECT_TIMEOUT_SECONDS = 3
BUDGET_WARN_USD = 2.0
WORKER_MARKERS = ("start_temporal_worker", "development-task-queue")
ORG_LIMIT = 50
DATABASE_URL_DEFAULT = "postgres://posthog:posthog@127.0.0.1:5432/posthog"
BOX_FILE_MARKER = "### hogli-tasks-doctor "
MODAL_REJECTED_EXIT_CODE = 3
MODAL_MISSING_EXIT_CODE = 4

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

STYLES: Mapping[Status, tuple[str, str | None]] = {
    "pass": ("✓", "green"),
    "warn": ("!", "yellow"),
    "fail": ("✗", "red"),
    "skip": ("-", None),
}


@dataclass(frozen=True)
class Result:
    name: str
    status: Status
    reason: str
    fix: str | None = None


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
        return _shared.effective(self.files, key)

    def source(self, key: str) -> str | None:
        value = self.get(key)
        if value is None:
            return None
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


@click.command(name="tasks:doctor", help="Check your local Tasks-on-Modal setup and print the fix for each problem.")
@click.option("--json", "as_json", is_flag=True, help="Print the results as JSON, for agents.")
@click.option(
    "--devbox",
    "devbox_name",
    help="Check the stack on this devbox from your laptop: its env, and the port forward to it.",
)
def tasks_doctor(as_json: bool, devbox_name: str | None) -> None:
    secrets = get_manifest().secrets_config
    secret_marker = secrets["marker"] if secrets is not None else None
    if devbox_name is not None:
        devbox_name = _resolve_devbox(devbox_name)
    results = run_checks(Path(REPO_ROOT), os.environ, devbox_name, secret_marker)
    if as_json:
        _shared.echo(json.dumps(report(results), indent=2, ensure_ascii=False))
    else:
        _print(results)
    if any(result.status == "fail" for result in results):
        raise SystemExit(1)


def _resolve_devbox(target: str) -> str:
    try:
        with contextlib.redirect_stdout(sys.stderr):
            return _shared.resolve_devbox(target)
    except (OSError, click.ClickException, SystemExit):
        return target


def report(results: list[Result]) -> dict[str, object]:
    return {
        "ok": all(result.status != "fail" for result in results),
        "checks": [asdict(result) for result in results],
        "fixes": _fixes(results),
    }


def run_checks(
    root: Path, environ: Mapping[str, str], devbox_name: str | None, secret_marker: str | None
) -> list[Result]:
    if devbox_name is not None:
        return _devbox_checks(devbox_name, secret_marker)
    texts = _shared.read_env(root)
    env = Env.from_texts(texts, environ, secret_marker)
    on_box = environ.get("CODER_WORKSPACE_NAME")
    funnel_fix = f"on your laptop: {FUNNEL_FIX} --devbox {on_box}" if on_box else FUNNEL_FIX
    return _run_parallel(
        [
            *_env_checks(env, funnel_fix),
            ("funnel_public", lambda: check_funnel_public(env, _tailscale_dns(), funnel_fix)),
            ("shell", lambda: check_shell(env)),
            ("worker", lambda: check_worker(env)),
            ("devbox", lambda: check_on_box(env, on_box)),
            ("org_plan", lambda: check_org_plan(env)),
        ]
    )


def _devbox_checks(devbox_name: str, secret_marker: str | None) -> list[Result]:
    with ThreadPoolExecutor(max_workers=3) as pool:
        texts = pool.submit(_box_texts, devbox_name)
        forward = pool.submit(_port_forward, devbox_name)
        dns = pool.submit(_tailscale_dns)
        box_texts, forward_result, laptop_dns = texts.result(), forward.result(), dns.result()
    if box_texts is None:
        reason = f"could not read the env files on {devbox_name} over SSH"
        return [Result("devbox", "fail", reason, DEVBOX_SSH_FIX)]
    env = Env.from_texts(box_texts, {}, secret_marker)
    funnel_fix = f"{FUNNEL_FIX} --devbox {devbox_name}"
    skipped = [
        Result(name, "skip", f"runs on {devbox_name}: run `hogli tasks:doctor` there")
        for name in ("shell", "worker", "org_plan")
    ]
    checks: list[NamedCheck] = [
        *_env_checks(env, funnel_fix),
        ("funnel_public", lambda: check_funnel_public(env, laptop_dns, funnel_fix)),
        ("devbox", lambda: check_devbox(env, devbox_name, forward_result, laptop_dns)),
    ]
    return _run_parallel(checks) + skipped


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


def _run_parallel(checks: list[NamedCheck]) -> list[Result]:
    with ThreadPoolExecutor(max_workers=len(checks)) as pool:
        return list(pool.map(lambda named: _guarded(*named), checks))


def _guarded(name: str, check: Check) -> Result:
    try:
        return check()
    except Exception as error:
        return Result(name, "fail", f"the check crashed with {type(error).__name__}")


def check_provider(env: Env) -> Result:
    value = env.get("SANDBOX_PROVIDER")
    source = env.source("SANDBOX_PROVIDER")
    if value == PROVIDER:
        return Result("provider", "pass", f"{value} (from {source})")
    if value is None:
        return Result("provider", "fail", "SANDBOX_PROVIDER is unset, so runs do not use Modal", SETUP_FIX)
    return Result("provider", "fail", f"SANDBOX_PROVIDER is {value!r} in {source}, not {PROVIDER}", SETUP_FIX)


def check_shadowing(env: Env) -> Result:
    local = env.files[ENV_LOCAL]
    shadowed = [key for key in TRACKED_KEYS if key in env.files[ENV] and key in local and env.get(key) != local[key][0]]
    if not shadowed:
        return Result("shadowing", "pass", f"no {ENV} value hides a different {ENV_LOCAL} value")
    keys = ", ".join(shadowed)
    reason = f"{ENV} overrides {ENV_LOCAL} for {keys} (flox sources {ENV}, so it wins)"
    return Result("shadowing", "warn", reason, f"keep {keys} in one file only")


def check_shell(env: Env) -> Result:
    stale = [
        key
        for key in TRACKED_KEYS
        if key in env.shell
        and env.get(key) is not None
        and not env.is_reference(key)
        and env.shell[key] not in env.loaded(key) | env.local(key)
    ]
    if not stale:
        return Result("shell", "pass", "this shell matches the env files")
    return Result("shell", "warn", f"this shell still holds old values for {', '.join(stale)}", REACTIVATE_FIX)


def check_modal(env: Env) -> Result:
    token_id, secret = (env.get(key) for key in MODAL_KEYS)
    if not token_id or not secret:
        return Result("modal", "fail", "MODAL_TOKEN_ID or MODAL_TOKEN_SECRET is unset", MODAL_FIX)
    if any(env.is_reference(key) for key in MODAL_KEYS):
        return Result("modal", "skip", "the Modal token is a secret reference, resolved only when the stack starts")
    verdict = modal_verify(token_id, secret)
    masked = _shared.mask_secret(token_id)
    if verdict == "accepted":
        return Result("modal", "pass", f"Modal accepts token {masked}")
    if verdict == "rejected":
        return Result("modal", "fail", f"Modal rejects token {masked}", MODAL_FIX)
    if verdict == "missing":
        return Result(
            "modal", "warn", "the modal package is not installed in hogli's Python, so the token is unchecked"
        )
    return Result("modal", "warn", "could not reach Modal to check the token")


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


def check_gateway_url(env: Env) -> Result:
    value = env.get("SANDBOX_AI_GATEWAY_URL")
    if value == GATEWAY_URL:
        return Result("gateway_url", "pass", value)
    if value is None:
        return Result("gateway_url", "fail", "SANDBOX_AI_GATEWAY_URL is unset", SETUP_FIX)
    if urlsplit(value).hostname == LEGACY_GATEWAY_HOST:
        reason = f"{value} is the legacy gateway, which answers 404 for dev tokens"
        return Result("gateway_url", "fail", reason, SETUP_FIX)
    return Result("gateway_url", "fail", f"{value} is not {GATEWAY_URL}", SETUP_FIX)


def check_gateway_products(env: Env) -> Result:
    products = _shared.product_entries(env.get("SANDBOX_AI_GATEWAY_PRODUCTS"))
    if products == [_shared.ALL_PRODUCTS]:
        return Result("gateway_products", "pass", f"{_shared.ALL_PRODUCTS} (every product)")
    if GATEWAY_PRODUCT in products:
        return Result("gateway_products", "pass", ",".join(products))
    if not products:
        return Result("gateway_products", "fail", "SANDBOX_AI_GATEWAY_PRODUCTS is unset", SETUP_FIX)
    reason = f"SANDBOX_AI_GATEWAY_PRODUCTS is an explicit list without {GATEWAY_PRODUCT}"
    return Result("gateway_products", "fail", reason, PRODUCTS_FIX)


def check_dev_token(env: Env, now: datetime) -> Result:
    token = env.get(TOKEN_KEY)
    if not token:
        return Result("dev_token", "fail", f"{TOKEN_KEY} is unset", SETUP_FIX)
    if env.is_reference(TOKEN_KEY):
        return Result("dev_token", "skip", f"{TOKEN_KEY} is a secret reference, resolved only when the stack starts")
    masked = _shared.mask_secret(token)
    health = _shared.token_health(token, timeout_seconds=TOKEN_CHECK_TIMEOUT_SECONDS)
    problem = (health.problem or "").replace(token, masked)
    if health.state == "unchecked":
        return Result("dev_token", "warn", f"{masked}: {problem}")
    if health.state == "dead":
        return Result("dev_token", "fail", f"{masked}: {problem}", REFRESH_FIX)
    assert health.expires_at is not None
    budget = ""
    if health.remaining_usd is not None:
        cap = "" if health.cap_usd is None else f" of ${health.cap_usd:.2f}"
        budget = f", ${health.remaining_usd:.2f}{cap} left"
    detail = f"{masked} expires in {_duration(health.expires_at - now)}{budget}"
    if health.state == "expiring":
        return Result("dev_token", "warn", detail, REFRESH_FIX)
    if health.remaining_usd is not None and health.remaining_usd < BUDGET_WARN_USD:
        return Result("dev_token", "warn", f"{detail}: the budget is nearly spent", REFRESH_FIX)
    return Result("dev_token", "pass", detail)


def check_funnel(env: Env, name: FunnelCheck, fix: str) -> Result:
    spec = FUNNEL_PROBES[name]
    url = env.get(spec.key)
    problem = _public_url_problem(spec.key, url)
    if problem is not None:
        return Result(name, "fail", problem, SETUP_FIX)
    assert url is not None
    expected = spec.expected
    check = _shared.ProbeCheck(
        name=name, method=spec.method, url=f"{url.rstrip('/')}{spec.path}", authorized=False, expected=expected
    )
    code = _shared.probe(check, timeout_seconds=HTTP_TIMEOUT_SECONDS).status
    if code == expected:
        return Result(name, "pass", f"{url} answers {code} without a token, as expected")
    if code is None:
        return Result(name, "fail", f"{url} does not answer", fix)
    if code == 502:
        return Result(name, "fail", f"{url} answers 502: the Funnel is up, {spec.service} is down", RESTART_FIX)
    if code in spec.ungated:
        return Result(name, "warn", f"{url} answers {code} without a token: no token gate", fix)
    return Result(name, "fail", f"{url} answers {code}, expected {expected}", fix)


def check_worker(env: Env) -> Result:
    if sys.platform != "linux":
        return Result("worker", "skip", f"cannot read the worker's environment on {sys.platform}")
    pids = worker_pids()
    if not pids:
        return Result("worker", "skip", "the Temporal worker is not running")
    environs = [environ for environ in map(worker_environ, pids) if environ is not None]
    if not environs:
        return Result("worker", "skip", "cannot read the worker's environment")
    stale = sorted(
        {
            key
            for environ in environs
            for key in TRACKED_KEYS
            if not env.is_reference(key) and environ.get(key) not in env.loaded(key)
        }
    )
    if not stale:
        return Result("worker", "pass", "the running worker uses the env files")
    return Result("worker", "fail", f"restart needed: the worker has different {', '.join(stale)}", RESTART_FIX)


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


def check_on_box(env: Env, on_box: str | None) -> Result:
    if not on_box:
        return Result("devbox", "skip", "not on a devbox (pass --devbox NAME from your laptop to check one)")
    host = urlsplit(env.get("SANDBOX_API_URL") or "").hostname
    if host is None:
        return Result("devbox", "skip", f"on devbox {on_box}, but SANDBOX_API_URL is unset")
    return Result("devbox", "pass", f"on devbox {on_box}: the Funnel runs on {host}")


def check_devbox(env: Env, devbox_name: str, forward: Result, laptop_dns: str | None) -> Result:
    if forward.status != "pass":
        return forward
    if laptop_dns is None:
        return Result("devbox", "warn", "Tailscale is not connected, so the Funnel host is unknown", FUNNEL_FIX)
    wrong = [key for key, value in _shared.funnel_urls(laptop_dns).items() if env.get(key) != value]
    if wrong:
        reason = f"{', '.join(wrong)} on {devbox_name} do not point at this laptop ({laptop_dns})"
        return Result("devbox", "fail", reason, f"{FUNNEL_FIX} --devbox {devbox_name}")
    return Result("devbox", "pass", f"the port forward to {devbox_name} is up and its URLs point at {laptop_dns}")


def _port_forward(devbox_name: str) -> Result:
    closed = [str(port) for port in _shared.DEVBOX_FORWARD_PORTS if not _shared.port_open(port)]
    if not closed:
        return Result("devbox", "pass", f"the port forward to {devbox_name} is up")
    reason = f"nothing listens on {', '.join(closed)}: the port forward is down"
    return Result("devbox", "fail", reason, f"{FUNNEL_FIX} --devbox {devbox_name}")


def _box_texts(devbox_name: str) -> dict[str, str] | None:
    script = (
        f"cd {coder.REMOTE_REPO_PATH} || exit 1; "
        f"for f in {ENV} {ENV_LOCAL}; do echo '{BOX_FILE_MARKER}'$f; cat $f 2>/dev/null; echo; done"
    )
    completed = _run(
        [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            f"ConnectTimeout={SSH_CONNECT_TIMEOUT_SECONDS}",
            coder._ssh_host_alias(devbox_name),
            script,
        ],
        timeout_seconds=SSH_TIMEOUT_SECONDS,
    )
    if completed is None or completed.returncode != 0:
        return None
    return parse_box_texts(completed.stdout)


def parse_box_texts(output: str) -> dict[str, str]:
    texts: dict[str, list[str]] = {ENV: [], ENV_LOCAL: []}
    current: list[str] | None = None
    for line in output.splitlines():
        if line.startswith(BOX_FILE_MARKER):
            current = texts.get(line[len(BOX_FILE_MARKER) :])
        elif current is not None:
            current.append(line)
    return {name: "\n".join(lines) for name, lines in texts.items()}


def check_funnel_public(env: Env, local_dns: str | None, fix: str) -> Result:
    api_url, mcp_url = (env.get(key) or "" for key in FUNNEL_KEYS)
    host = urlsplit(api_url).hostname
    if host is None:
        return Result("funnel_public", "skip", "SANDBOX_API_URL is unset")
    if local_dns is None:
        return Result("funnel_public", "skip", "Tailscale is not connected here, so the Funnel config is unknown")
    if host != local_dns:
        reason = f"the Funnel runs on {host}: run `hogli tasks:doctor` there to check that it is public"
        return Result("funnel_public", "skip", reason)
    allowed = funnel_allowed()
    if allowed is None:
        return Result("funnel_public", "warn", "could not read `tailscale funnel status`", fix)
    ports = sorted(
        {urlsplit(url).port or _shared.FUNNEL_API_PORT for url in (api_url, mcp_url) if urlsplit(url).hostname == host}
    )
    private = [str(port) for port in ports if f"{host}:{port}" not in allowed]
    if private:
        reason = f"port {', '.join(private)} is served on the tailnet only, so Modal cannot reach it"
        return Result("funnel_public", "fail", reason, fix)
    return Result("funnel_public", "pass", f"Funnel is public on port {', '.join(map(str, ports))}")


def funnel_allowed() -> set[str] | None:
    cli = coder.tailscale_cli()
    if cli is None:
        return None
    path, tailscale_env = cli
    completed = _run([path, "funnel", "status", "--json"], timeout_seconds=TAILSCALE_TIMEOUT_SECONDS, env=tailscale_env)
    if completed is None or completed.returncode != 0:
        return None
    try:
        status = json.loads(completed.stdout or "{}")
    except json.JSONDecodeError:
        return None
    if not isinstance(status, dict):
        return set()
    configs = [status, *(status.get("Foreground") or {}).values()]
    return {host_port for config in configs for host_port, on in (config.get("AllowFunnel") or {}).items() if on}


def _tailscale_dns() -> str | None:
    return coder.tailscale_self_dns(timeout_seconds=TAILSCALE_TIMEOUT_SECONDS)


def check_org_plan(env: Env) -> Result:
    orgs = org_plans(env.get("DATABASE_URL") or env.shell.get("DATABASE_URL") or DATABASE_URL_DEFAULT)
    if orgs is None:
        return Result("org_plan", "skip", "local Postgres is not reachable")
    if not orgs:
        return Result("org_plan", "skip", "there are no local orgs yet")
    free = [name for name, paid in orgs if not paid]
    if not free:
        return Result("org_plan", "pass", "every local org has the PostHog Code paid plan")
    names = ", ".join(free[:3]) + (f" and {len(free) - 3} more" if len(free) > 3 else "")
    total = f"the first {ORG_LIMIT}" if len(orgs) == ORG_LIMIT else str(len(orgs))
    reason = f"{len(free)} of {total} local orgs are on the free PostHog Code plan, which refuses Claude: {names}"
    return Result("org_plan", "warn", reason, ORG_PLAN_FIX)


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


def check_legacy_keys(env: Env) -> Result:
    found = [
        f"{key} in {name}"
        for name in (ENV, ENV_LOCAL)
        for key in LEGACY_KEYS
        if any(_shared.disable_reason(key, value) is not None for value in env.files[name].get(key, []))
    ]
    if not found:
        return Result("legacy_keys", "pass", "no legacy gateway keys")
    return Result("legacy_keys", "warn", f"leftover gateway config: {', '.join(found)}", SETUP_FIX)


def check_ngrok(env: Env) -> Result:
    found = [
        (key, name)
        for name in (ENV, ENV_LOCAL)
        for key, values in env.files[name].items()
        if any(NGROK_MARKER in value for value in values)
    ]
    if not found:
        return Result("ngrok", "pass", "no ngrok URLs")
    listed = ", ".join(f"{key} in {name}" for key, name in found)
    manual = sorted({key for key, _ in found if key not in FUNNEL_KEYS})
    fix = f"comment out or replace {', '.join(manual)}" if manual else SETUP_FIX
    return Result("ngrok", "warn", f"ngrok URLs left over: {listed}", fix)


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


def _fixes(results: list[Result]) -> list[str]:
    fixes: list[str] = []
    for result in results:
        if result.status in ("warn", "fail") and result.fix is not None and result.fix not in fixes:
            fixes.append(result.fix)
    return fixes


def _print(results: list[Result]) -> None:
    _shared.echo(click.style("Local Tasks on Modal", bold=True))
    width = max(len(result.name) for result in results)
    for result in results:
        mark, color = STYLES[result.status]
        name = click.style(f"{result.name:<{width}}", bold=True)
        _shared.echo(f"  {click.style(mark, fg=color)} {name}  {result.reason}")
    _shared.print_remaining({fix: fix for fix in _fixes(results)})
