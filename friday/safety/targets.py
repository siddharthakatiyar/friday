"""Deploy targets, derived from the deploy-scripts config plus the dev policy (stdlib only: also imported by deploy_guard.py).

A target is service+host: `<ssh host alias>:<compose service(s)>` for deploy-scripts components
(e.g. `dev1-host:api`), or `<frontend name>:<port>` for the local `next dev` servers.

Where things come from (nothing here is hard-coded to one company):
  * WORKBOT_DEPLOY_DIR (default <WORKBOT_CWD>/deploy-scripts): a checkout with deploy.sh / list.sh / login.sh and
    config/hosts.json ({env: {ssh_alias}}), config/components.json ({env: {component: {compose_services, container_names,
    repo_path}}}) and config/api-testing.json ({profile: {base_url}}).
  * WORKBOT_DEV_POLICY: an optional JSON file saying which of those envs are DEV and what may be touched there. Without it
    no env is dev, so nothing is auto-allowed, every deploy target is refused and api-testing.json is ignored (no dev API
    host may be curled). A policy that is set but missing, not JSON or not matching the schema below makes the import of
    this module raise config.DevPolicyError (the bot refuses to start, deploy_guard.py denies). Keys (all optional):
      dev_envs            ["dev1", ...]            envs that are dev (anything else, e.g. prod, is never auto-allowed)
      never_components    ["backend", ...]         shared services that are never deployed or restarted
      env_component_only  {"dev2": ["api"]}        on these envs only the listed components
      owner_component     "api"                    your own service: ssh docker restart/up/build must name it
      ssh_deny            ["staging|billing"]      extra regexes refused in remote ssh commands ("prod" always is)
      login_profiles      ["user", "org"]          allowed `login.sh <profile>` arguments
      frontend_repo       "web"                    the repo whose local `next dev` servers are the frontends below
      frontends           {"frontend-a": {"port": 3000, "edition": "a", "aliases": [], "api_host": "api.dev.example.com",
                                          "env": {"NEXT_PUBLIC_FLAG": "false"}}}
      frontend_base_url_env  "NEXT_PUBLIC_BASE_URL" env var that must point at the frontend's api_host when set
      pr_base_hint        free text added to the ship prompt about choosing a PR base branch
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from friday import config

DEPLOY_DIR = config.DEPLOY_DIR
HOSTS_JSON = DEPLOY_DIR / "config" / "hosts.json"
COMPONENTS_JSON = DEPLOY_DIR / "config" / "components.json"
API_TESTING_JSON = DEPLOY_DIR / "config" / "api-testing.json"

POLICY = config.load_dev_policy()
DEV_ENVS: tuple[str, ...] = tuple(POLICY.get("dev_envs") or ())
ENV_COMPONENT_ONLY: dict[str, set[str]] = {k: set(v) for k, v in (POLICY.get("env_component_only") or {}).items()}
NEVER_COMPONENTS: set[str] = set(POLICY.get("never_components") or ())   # deploy.sh should hard-block these too
OWNER_COMPONENT: str = POLICY.get("owner_component") or ""
SSH_DENY_EXTRA: tuple[str, ...] = tuple(POLICY.get("ssh_deny") or ())
LOGIN_PROFILES: tuple[str, ...] = tuple(POLICY.get("login_profiles") or ())
FRONTEND_REPO: str = POLICY.get("frontend_repo") or ""
FRONTEND_SPECS: dict[str, dict] = {k: dict(v) for k, v in (POLICY.get("frontends") or {}).items()}
FRONTEND_BASE_URL_ENV: str = POLICY.get("frontend_base_url_env") or "NEXT_PUBLIC_BASE_URL"
PR_BASE_HINT: str = POLICY.get("pr_base_hint") or ""
FRONTENDS: dict[str, int] = {k: int(v["port"]) for k, v in FRONTEND_SPECS.items()}
FRONTEND_ALIASES: dict[str, str] = {**{a: k for k, v in FRONTEND_SPECS.items() for a in v.get("aliases") or ()},
                                    **{k: k for k in FRONTEND_SPECS}}
PORT_EDITION: dict[int, str] = {int(v["port"]): v.get("edition") or k for k, v in FRONTEND_SPECS.items()}
PORT_FRONTEND: dict[int, str] = {int(v["port"]): k for k, v in FRONTEND_SPECS.items()}


def example_targets() -> list[str]:
    """A few `<env>:<component>` examples for prompts and tool descriptions."""
    if not DEV_ENVS:
        return []
    comp = OWNER_COMPONENT or "<component>"
    return [f"{e}:{comp}" for e in DEV_ENVS[:2]]


def frontend_names() -> str:
    return " / ".join(FRONTENDS) or "(no frontends configured)"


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
    """Hostnames of the dev APIs from api-testing.json (user / org envs). Empty without a dev policy: api-testing.json is
    only trusted as the list of dev hosts once WORKBOT_DEV_POLICY says which envs are dev."""
    out: set[str] = set()
    if not POLICY:
        return out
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
    """May this deploy-scripts env/component be auto-allowed (dev, configured, never a NEVER_COMPONENTS service)?"""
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
    or a configured frontend `<name>[:port]`. Returns (canonical or None, error/explanation)."""
    t = (raw or "").strip()
    if not t:
        return None, "empty target"
    m = re.match(r"^([\w.-]+)(?::(\d+))?$", t)
    if m and (m.group(1) in FRONTEND_ALIASES or m.group(1).startswith("frontend-")):
        ed = FRONTEND_ALIASES.get(m.group(1))
        if not ed:
            return None, f"unknown frontend (use {frontend_names()})"
        port = FRONTENDS[ed]
        if m.group(2) and int(m.group(2)) != port:
            return None, f"{ed} always uses port {port}"
        return f"{ed}:{port}", ""
    parts = re.split(r"[:/]", t, maxsplit=1)
    env, comp = (parts + [""])[:2]
    if not comp:
        ex = ", ".join(example_targets()) or "<env>:<component>"
        return None, f"use `<env>:<component>` (e.g. {ex}) or {frontend_names()}"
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
        if FRONTEND_REPO and r == FRONTEND_REPO:
            out |= {f"{ed}:{port}" for ed, port in FRONTENDS.items()}
        for env in DEV_ENVS:
            for comp, entry in components().get(env, {}).items():
                if isinstance(entry, dict) and (entry.get("repo_path") or "").rstrip("/").split("/")[-1] == r \
                        and component_allowed(env, comp):
                    c = canonical_target(env, comp)
                    if c:
                        out.add(c)
    return out
