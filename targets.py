"""Deploy targets, derived from deploy-scripts config (stdlib only: also imported by deploy_guard.py).

A target is service+host: `<ssh host alias>:<compose service(s)>` for deploy-scripts components
(e.g. `dev-host:owner`), or `frontend-<edition>:<port>` for the local `next dev` servers.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

DEPLOY_DIR = Path("~/code/deploy-scripts").expanduser()
HOSTS_JSON = DEPLOY_DIR / "config" / "hosts.json"
COMPONENTS_JSON = DEPLOY_DIR / "config" / "components.json"
API_TESTING_JSON = DEPLOY_DIR / "config" / "api-testing.json"

# Environments deploy-scripts knows about that are DEV. `freetier` is the free-scans PROD host: never.
DEV_ENVS = ("dev-env", "org-env")
# Per memory feedback_api_org_deploy_scope: on org-env only `owner` (the shared `backend`, and shared
# workers such as httpx, are off-limits). Other dev envs: every configured component except `backend`.
ENV_COMPONENT_ONLY = {"org-env": {"owner"}}
NEVER_COMPONENTS = {"backend"}   # deploy.sh hard-blocks these too
FRONTENDS = {"frontend-community": 3000, "frontend-org": 3001}
FRONTEND_ALIASES = {"frontend-enterprise": "frontend-org", "frontend-community": "frontend-community",
                    "frontend-org": "frontend-org"}
PORT_EDITION = {3000: "community", 3001: "org"}

_cache: dict[str, tuple[float, dict]] = {}


def _load(p: Path) -> dict:
    try:
        m = p.stat().st_mtime
    except OSError:
        return {}
    hit = _cache.get(str(p))
    if hit and hit[0] == m:
        return hit[1]
    try:
        d = json.loads(p.read_text())
    except Exception:
        d = {}
    _cache[str(p)] = (m, d)
    return d


def hosts() -> dict:
    return _load(HOSTS_JSON)


def components() -> dict:
    return _load(COMPONENTS_JSON)


def dev_api_hosts() -> set[str]:
    """Hostnames of the dev APIs from api-testing.json (user / org envs)."""
    out = set()
    for v in _load(API_TESTING_JSON).values():
        if isinstance(v, dict) and v.get("base_url"):
            m = re.match(r"https?://([^/:]+)", v["base_url"])
            if m:
                out.add(m.group(1).lower())
    return out


def dev_ssh_aliases() -> set[str]:
    h = hosts()
    return {h[e]["ssh_alias"] for e in DEV_ENVS if e in h and h[e].get("ssh_alias")}


def component_allowed(env: str, comp: str) -> bool:
    """May this deploy-scripts env/component be auto-allowed (dev, configured, never backend)?"""
    if env not in DEV_ENVS or comp in NEVER_COMPONENTS:
        return False
    entry = components().get(env, {}).get(comp)
    if not isinstance(entry, dict):
        return False
    names = set(entry.get("compose_services") or []) | set(entry.get("container_names") or [])
    if names & NEVER_COMPONENTS:
        return False
    only = ENV_COMPONENT_ONLY.get(env)
    return only is None or comp in only


def canonical_target(env: str, comp: str) -> str | None:
    """deploy-scripts env+component -> `<ssh alias>:<compose services>`; None if not configured."""
    if env not in DEV_ENVS or comp in NEVER_COMPONENTS:
        return None
    entry = components().get(env, {}).get(comp)
    host = hosts().get(env, {}).get("ssh_alias")
    if not isinstance(entry, dict) or not host:
        return None
    svcs = entry.get("compose_services") or [comp]
    return f"{host}:{'+'.join(svcs)}"


def normalize_target(raw: str) -> tuple[str | None, str]:
    """Accepts `<env>:<component>`, `<env>/<component>`, an already-canonical `<alias>:<services>`,
    or `frontend-community|frontend-org[:port]`. Returns (canonical or None, error/explanation)."""
    t = (raw or "").strip()
    if not t:
        return None, "empty target"
    m = re.match(r"^(frontend-[a-z]+)(?::(\d+))?$", t)
    if m:
        ed = FRONTEND_ALIASES.get(m.group(1))
        if not ed:
            return None, "unknown frontend edition (use frontend-community or frontend-org)"
        port = FRONTENDS[ed]
        if m.group(2) and int(m.group(2)) != port:
            return None, f"{ed} always uses port {port}"
        return f"{ed}:{port}", ""
    parts = re.split(r"[:/]", t, maxsplit=1)
    env, comp = (parts + [""])[:2]
    if not comp:
        return None, "use `<env>:<component>` (e.g. dev-env:owner) or frontend-community / frontend-org"
    if env in DEV_ENVS:
        if comp in NEVER_COMPONENTS:
            return None, f"'{comp}' is never deployed by workbot"
        c = canonical_target(env, comp)
        if c:
            return c, ""
    # already canonical: <alias>:<services>
    for e in DEV_ENVS:
        alias = hosts().get(e, {}).get("ssh_alias")
        if alias == env:
            for name, entry in components().get(e, {}).items():
                if isinstance(entry, dict) and name not in NEVER_COMPONENTS and \
                        "+".join(entry.get("compose_services") or [name]) == comp:
                    return f"{alias}:{comp}", ""
    if env in DEV_ENVS:
        return None, f"{env}:{comp} is not in deploy-scripts config"
    return None, f"unknown target '{t}'"


def target_to_component(target: str) -> tuple[str, str] | None:
    """Canonical `<alias>:<services>` -> (deploy-scripts env, component) for an allowed dev component; None for frontends,
    unknown targets and anything component_allowed() refuses."""
    for env in DEV_ENVS:
        for comp in components().get(env, {}):
            if comp != "_comment" and canonical_target(env, comp) == target and component_allowed(env, comp):
                return env, comp
    return None


def predict_targets(repos) -> set[str]:
    """Deploy targets a task working in these repos would claim (config-derived), for scheduling conflicts."""
    out: set[str] = set()
    for r in repos:
        if r == "acme-frontend":
            out |= {f"{ed}:{port}" for ed, port in FRONTENDS.items()}
        for env in DEV_ENVS:
            for comp, entry in components().get(env, {}).items():
                if isinstance(entry, dict) and (entry.get("repo_path") or "").rstrip("/").split("/")[-1] == r \
                        and component_allowed(env, comp):
                    c = canonical_target(env, comp)
                    if c:
                        out.add(c)
    return out
