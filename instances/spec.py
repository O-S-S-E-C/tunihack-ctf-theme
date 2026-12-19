"""
Instance spec: a small, compose-like YAML that an admin attaches to a challenge.

    ttl_minutes: 60            # optional, overrides the global lifetime
    services:
      db:
        image: mariadb:10.11   # must already exist on the challenge VM
        command: ["--max_connections=30"]
        environment:
          MYSQL_PASSWORD: "{{secret}}"
        expose: ["3306/tcp"]   # published to players on a random port
        mem: 256m
        cpus: 0.5
      web:
        image: wil-chall:latest
        environment:
          WORDPRESS_DB_HOST: db             # services reach each other by name
          WORDPRESS_DB_PASSWORD: "{{secret}}"
          SITE_URL: "http://{{host}}:{{port:web:80}}"
          FLAG: "{{flag}}"
        expose: ["80/http"]
        ready_log: "starting apache"        # optional readiness marker in logs

Placeholders (in environment values and command items):
    {{flag}}               the challenge's static flag in CTFd
    {{secret}}             random hex, the same for every service of one instance
    {{host}}               hostname players use
    {{port:SERVICE:PORT}}  public port given to SERVICE's exposed PORT

Only the keys below are accepted: no volumes, privileged, host network, etc.
"""
import re

import yaml

SERVICE_KEYS = {"image", "command", "environment", "expose", "mem", "cpus", "pids", "ready_log"}
TOP_KEYS = {"services", "ttl_minutes"}
NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,30}$")
EXPOSE_RE = re.compile(r"^(\d{1,5})/(http|tcp)$")
MEM_RE = re.compile(r"^\d+[kmg]$")
PLACEHOLDER_RE = re.compile(r"\{\{\s*([^}]*?)\s*\}\}")
PORT_REF_RE = re.compile(r"^port:([a-z][a-z0-9-]{0,30}):(\d{1,5})$")

DEFAULT_MEM = "256m"
DEFAULT_CPUS = 0.5
DEFAULT_PIDS = 256
MAX_SERVICES = 6


class SpecError(ValueError):
    pass


def parse(text):
    """YAML text -> validated spec dict. Raises SpecError with a readable message."""
    try:
        raw = yaml.safe_load(text or "")
    except yaml.YAMLError as e:
        raise SpecError(f"Invalid YAML: {e}")
    if not isinstance(raw, dict):
        raise SpecError("The spec must be a mapping with a 'services' key.")
    unknown = set(raw) - TOP_KEYS
    if unknown:
        raise SpecError(f"Unknown top-level key(s): {', '.join(sorted(unknown))}.")

    ttl = raw.get("ttl_minutes")
    if ttl is not None and (not isinstance(ttl, int) or not 1 <= ttl <= 24 * 60):
        raise SpecError("ttl_minutes must be a whole number between 1 and 1440.")

    services = raw.get("services")
    if not isinstance(services, dict) or not services:
        raise SpecError("'services' must list at least one service.")
    if len(services) > MAX_SERVICES:
        raise SpecError(f"At most {MAX_SERVICES} services per instance.")

    out = {"ttl_minutes": ttl, "services": {}}
    for name, svc in services.items():
        out["services"][name] = _service(name, svc)

    if not any(s["expose"] for s in out["services"].values()):
        raise SpecError("At least one service must expose a port, or players cannot reach it.")

    # every {{port:svc:N}} must point to an exposed port
    exposed = {(n, p) for n, s in out["services"].items() for p, _ in s["expose"]}
    for name, s in out["services"].items():
        for value in list(s["environment"].values()) + s["command"]:
            for ph in PLACEHOLDER_RE.findall(value):
                m = PORT_REF_RE.match(ph)
                if m and (m.group(1), int(m.group(2))) not in exposed:
                    raise SpecError(f"{name}: {{{{{ph}}}}} refers to a port that is not exposed.")
    return out


def _service(name, svc):
    where = f"service '{name}'"
    if not isinstance(name, str) or not NAME_RE.match(name):
        raise SpecError(f"{where}: names are lowercase letters, digits and '-', starting with a letter.")
    if not isinstance(svc, dict):
        raise SpecError(f"{where}: must be a mapping.")
    unknown = set(svc) - SERVICE_KEYS
    if unknown:
        raise SpecError(f"{where}: unsupported key(s) {', '.join(sorted(unknown))}. "
                        f"Allowed: {', '.join(sorted(SERVICE_KEYS))}.")

    image = svc.get("image")
    if not isinstance(image, str) or not image.strip():
        raise SpecError(f"{where}: 'image' is required.")

    command = svc.get("command", [])
    if isinstance(command, str):
        command = command.split()
    if not isinstance(command, list) or not all(isinstance(c, (str, int, float)) for c in command):
        raise SpecError(f"{where}: 'command' must be a list of strings.")
    command = [str(c) for c in command]

    env = svc.get("environment", {}) or {}
    if isinstance(env, list):   # compose also allows ["KEY=value", ...]
        try:
            env = dict(item.split("=", 1) for item in env)
        except (ValueError, AttributeError):
            raise SpecError(f"{where}: environment list items must look like KEY=value.")
    if not isinstance(env, dict):
        raise SpecError(f"{where}: 'environment' must be a mapping.")
    env = {str(k): "" if v is None else str(v).lower() if isinstance(v, bool) else str(v)
           for k, v in env.items()}

    expose = []
    for item in svc.get("expose", []) or []:
        item = str(item).strip().lower()
        if item.isdigit():
            item += "/tcp"
        m = EXPOSE_RE.match(item)
        if not m or not 1 <= int(m.group(1)) <= 65535:
            raise SpecError(f"{where}: expose entries look like '80/http' or '3306/tcp', got '{item}'.")
        expose.append((int(m.group(1)), m.group(2)))

    mem = str(svc.get("mem", DEFAULT_MEM)).lower()
    if not MEM_RE.match(mem):
        raise SpecError(f"{where}: 'mem' looks like 256m or 1g.")
    try:
        cpus = float(svc.get("cpus", DEFAULT_CPUS))
        pids = int(svc.get("pids", DEFAULT_PIDS))
    except (TypeError, ValueError):
        raise SpecError(f"{where}: 'cpus' must be a number and 'pids' a whole number.")
    if not 0.05 <= cpus <= 8 or not 16 <= pids <= 4096:
        raise SpecError(f"{where}: cpus must be 0.05-8 and pids 16-4096.")

    ready = svc.get("ready_log")
    if ready is not None and not isinstance(ready, str):
        raise SpecError(f"{where}: 'ready_log' must be text.")

    for value in list(env.values()) + command:
        for ph in PLACEHOLDER_RE.findall(value):
            if ph not in ("flag", "secret", "host") and not PORT_REF_RE.match(ph):
                raise SpecError(f"{where}: unknown placeholder {{{{{ph}}}}}.")

    return {"image": image.strip(), "command": command, "environment": env, "expose": expose,
            "mem": mem, "cpus": cpus, "pids": pids, "ready_log": ready}


def uses_flag(spec):
    return any(ph == "flag"
               for s in spec["services"].values()
               for v in list(s["environment"].values()) + s["command"]
               for ph in PLACEHOLDER_RE.findall(v))


def render(value, *, flag, secret, host, ports):
    """Fill placeholders. ports: {(service, container_port): public_port}."""
    def sub(m):
        ph = m.group(1)
        if ph == "flag":
            return flag or ""
        if ph == "secret":
            return secret
        if ph == "host":
            return host
        p = PORT_REF_RE.match(ph)
        return str(ports[(p.group(1), int(p.group(2)))])
    return PLACEHOLDER_RE.sub(sub, value)


EXAMPLE = """\
# Containers for ONE team's instance. Images must exist on the challenge VM.
# Placeholders: {{flag}} {{secret}} {{host}} {{port:SERVICE:PORT}}
services:
  db:
    image: mariadb:10.11
    command: ["--innodb_buffer_pool_size=32M", "--performance_schema=OFF", "--max_connections=30"]
    environment:
      MYSQL_RANDOM_ROOT_PASSWORD: "yes"
      MYSQL_DATABASE: wordpress
      MYSQL_USER: wp_user
      MYSQL_PASSWORD: "{{secret}}"
    expose: ["3306/tcp"]
    mem: 256m
    cpus: 0.5
  web:
    image: wil-chall:latest
    environment:
      WORDPRESS_DB_HOST: db
      WORDPRESS_DB_NAME: wordpress
      WORDPRESS_DB_USER: wp_user
      WORDPRESS_DB_PASSWORD: "{{secret}}"
      SITE_URL: "http://{{host}}:{{port:web:80}}"
      FLAG: "{{flag}}"
    expose: ["80/http"]
    mem: 448m
    cpus: 0.75
    ready_log: "starting apache"
"""
