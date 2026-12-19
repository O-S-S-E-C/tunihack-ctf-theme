"""
instances: per-team challenge instances on a remote Docker host.

Step 3c: start / status / stop for the current team + the panel in the
challenge window (assets/instances.js, assets/instances.css).

The Docker connection comes entirely from the CTFd container's environment
(set by infra-ctfd cloud-init):
    DOCKER_HOST=tcp://<challenge vm>:2376
    DOCKER_TLS_VERIFY=1
    DOCKER_CERT_PATH=/opt/docker-client   (ca.pem, cert.pem, key.pem)

State lives only in Docker labels on the containers (no CTFd table):
    ctfi.account  team id (teams mode) or user id (users mode)
    ctfi.chal     CTFd challenge id
    ctfi.role     web | db
    ctfi.webport / ctfi.dbport / ctfi.exp (unix time)

This repo is public: never put a flag or a secret in this file. The flag is
read from the challenge's static flag in CTFd's database.
"""
import os
import random
import secrets
import threading
import time
from urllib.parse import urlparse

import docker
from flask import Blueprint, jsonify

from CTFd.models import Challenges, Flags
from CTFd.plugins import (register_plugin_assets_directory, register_plugin_script,
                          register_plugin_stylesheet)
from CTFd.utils.decorators import admins_only, authed_only, ratelimit
from CTFd.utils.modes import TEAMS_MODE
from CTFd.utils import get_config
from CTFd.utils.user import get_current_team, get_current_user, is_admin

# ---------------------------------------------------------------- settings
# Hostname players use = the Docker host from DOCKER_HOST.
PUBLIC_HOST = urlparse(os.getenv("DOCKER_HOST", "tcp://localhost:2376")).hostname
PORT_LO, PORT_HI = 31000, 31199   # must match the challenge VM's NSG rule
MAX_INSTANCES = 4                 # whole VM; ~700 MB RAM per instance
TTL_SECONDS = 60 * 60

# One hard-coded challenge for now (step 3b). Same settings as spawner/app.py.
# Only CTFd challenges with this exact name (case-insensitive) can start it.
CHALLENGE_NAME = "mlowel ll lekher"
WEB_IMAGE = "wil-chall:latest"
DB_IMAGE = "mariadb:10.11"

LABEL = "ctfi"
_lock = threading.Lock()   # one start/stop at a time (CTFd runs WORKERS=1)
bp = Blueprint("instances", __name__)


def docker_client():
    # Created per call, never at import: if the challenge VM is down, CTFd must
    # still start; only this plugin's routes report the error.
    return docker.from_env(timeout=30)


# ---------------------------------------------------------------- helpers
def current_account_id():
    """Team id in teams mode, user id in users mode; None = user has no team yet."""
    if get_config("user_mode") == TEAMS_MODE:
        team = get_current_team()
        return team.id if team else None
    return get_current_user().id


def instance_challenge(chal_id):
    """The challenge if it may start an instance, else None."""
    chal = Challenges.query.filter_by(id=chal_id).first()
    if chal is None or (chal.state != "visible" and not is_admin()):
        return None
    if chal.name.strip().lower() != CHALLENGE_NAME:
        return None
    return chal


def instance_name(chal_id, account_id):
    return f"ctfi-c{chal_id}-a{account_id}"


def web_containers(client, **filters):
    labels = [f"{LABEL}.role=web"] + [f"{LABEL}.{k}={v}" for k, v in filters.items()]
    return client.containers.list(all=True, filters={"label": labels})


def destroy(client, chal_id, account_id):
    """Remove one instance's containers + network. Safe to call twice.
    Matches on labels (exact), never on names: docker name filters are partial,
    so "ctfi-c1-a1" would also match team 10's "ctfi-c1-a10"."""
    labels = [f"{LABEL}.chal={chal_id}", f"{LABEL}.account={account_id}"]
    for c in client.containers.list(all=True, filters={"label": labels}):
        try:
            c.remove(force=True, v=True)
        except docker.errors.NotFound:
            pass
    for n in client.networks.list(filters={"label": labels}):
        try:
            n.remove()
        except docker.errors.NotFound:
            pass


def reap_expired(client):
    now = time.time()
    for c in web_containers(client):
        if int(c.labels.get(f"{LABEL}.exp", 0)) < now:
            destroy(client, c.labels[f"{LABEL}.chal"], c.labels[f"{LABEL}.account"])


def used_ports(client):
    used = set()
    for c in web_containers(client):
        used.add(int(c.labels[f"{LABEL}.webport"]))
        used.add(int(c.labels[f"{LABEL}.dbport"]))
    return used


def challenge_flag(chal_id):
    flag = Flags.query.filter_by(challenge_id=chal_id, type="static").first()
    return flag.content if flag else None


def describe(client, chal_id, account_id):
    found = web_containers(client, chal=chal_id, account=account_id)
    if not found:
        return {"state": "none", "ttl": TTL_SECONDS}
    web = found[0]
    labels = web.labels
    try:
        ready = b"starting apache" in web.logs(tail=50)
    except docker.errors.APIError:
        ready = False
    return {
        "state": "ready" if ready else "starting",
        "web": f"http://{PUBLIC_HOST}:{labels[f'{LABEL}.webport']}",
        "db": f"{PUBLIC_HOST}:{labels[f'{LABEL}.dbport']}",
        "seconds_left": max(0, int(labels[f"{LABEL}.exp"]) - int(time.time())),
        "ttl": TTL_SECONDS,
    }


def spawn(client, chal_id, account_id, flag):
    name = instance_name(chal_id, account_id)
    db_pass = secrets.token_hex(12)
    exp = int(time.time()) + TTL_SECONDS
    free = [p for p in range(PORT_LO, PORT_HI + 1) if p not in used_ports(client)]
    if len(free) < 2:
        raise RuntimeError("no free ports")
    webport, dbport = random.sample(free, 2)
    base = {f"{LABEL}.chal": str(chal_id), f"{LABEL}.account": str(account_id)}

    try:
        client.networks.create(name, driver="bridge", labels=base)
        client.containers.run(
            DB_IMAGE,
            name=f"{name}-db",
            command=["--innodb_buffer_pool_size=32M", "--performance_schema=OFF",
                     "--max_connections=30"],
            environment={"MYSQL_RANDOM_ROOT_PASSWORD": "yes", "MYSQL_DATABASE": "wordpress",
                         "MYSQL_USER": "wp_user", "MYSQL_PASSWORD": db_pass},
            ports={"3306/tcp": dbport},
            network=name,
            labels={**base, f"{LABEL}.role": "db"},
            mem_limit="256m", memswap_limit="256m", nano_cpus=int(0.5e9), pids_limit=256,
            detach=True,
        )
        client.containers.run(
            WEB_IMAGE,
            name=f"{name}-web",
            # the web container reaches the db by its container name (docker DNS)
            environment={"WORDPRESS_DB_HOST": f"{name}-db", "WORDPRESS_DB_NAME": "wordpress",
                         "WORDPRESS_DB_USER": "wp_user", "WORDPRESS_DB_PASSWORD": db_pass,
                         "SITE_URL": f"http://{PUBLIC_HOST}:{webport}", "FLAG": flag},
            ports={"80/tcp": webport},
            network=name,
            labels={**base, f"{LABEL}.role": "web", f"{LABEL}.webport": str(webport),
                    f"{LABEL}.dbport": str(dbport), f"{LABEL}.exp": str(exp)},
            mem_limit="448m", memswap_limit="448m", nano_cpus=int(0.75e9), pids_limit=256,
            detach=True,
        )
    except Exception:
        destroy(client, chal_id, account_id)   # never leave half an instance behind
        raise


def error(msg, code):
    return jsonify(ok=False, error=msg), code


# ---------------------------------------------------------------- routes
@bp.route("/plugins/instances/ping")
@admins_only
def ping():
    """Admin-only: prove CTFd can reach and control the challenge VM's Docker."""
    try:
        client = docker_client()
        version = client.version()
        images = sorted(tag for image in client.images.list() for tag in image.tags)
        running = [c.name for c in web_containers(client)]
        return jsonify(ok=True, docker_host=os.getenv("DOCKER_HOST"),
                       docker_version=version.get("Version"), images=images,
                       instances=running)
    except Exception as e:  # shown to admins only
        return jsonify(ok=False, docker_host=os.getenv("DOCKER_HOST"),
                       error=f"{type(e).__name__}: {e}"), 502


NO_TEAM = "Join or create a team first."


@bp.route("/plugins/instances/<int:chal_id>", methods=["GET"])
@authed_only
def status(chal_id):
    # enabled=false: this challenge has no instance, the panel stays hidden
    if instance_challenge(chal_id) is None:
        return jsonify(ok=True, enabled=False)
    account_id = current_account_id()
    if account_id is None:
        return jsonify(ok=True, enabled=True, state="noteam", error=NO_TEAM)
    try:
        client = docker_client()
        reap_expired(client)
        return jsonify(ok=True, enabled=True, **describe(client, chal_id, account_id))
    except docker.errors.DockerException:
        return error("Instance service unavailable, tell an admin.", 503)


@bp.route("/plugins/instances/<int:chal_id>", methods=["POST"])
@authed_only
@ratelimit(method="POST", limit=10, interval=60)
def start(chal_id):
    if instance_challenge(chal_id) is None:
        return error("This challenge has no instance.", 404)
    flag = challenge_flag(chal_id)
    if flag is None:
        return error("Challenge has no static flag configured, tell an admin.", 500)
    account_id = current_account_id()
    if account_id is None:
        return error(NO_TEAM, 403)

    with _lock:
        try:
            client = docker_client()
            reap_expired(client)
            if web_containers(client, chal=chal_id, account=account_id):
                return jsonify(ok=True, **describe(client, chal_id, account_id))
            if len(web_containers(client)) >= MAX_INSTANCES:
                return error("All instance slots are in use, try again in a few minutes.", 429)
            spawn(client, chal_id, account_id, flag)
            return jsonify(ok=True, **describe(client, chal_id, account_id))
        except docker.errors.DockerException:
            return error("Could not start the instance, tell an admin.", 503)
        except RuntimeError as e:
            return error(f"Could not start the instance: {e}.", 503)


@bp.route("/plugins/instances/<int:chal_id>", methods=["DELETE"])
@authed_only
def stop(chal_id):
    account_id = current_account_id()
    if account_id is None:
        return error(NO_TEAM, 403)
    with _lock:
        try:
            destroy(docker_client(), chal_id, account_id)
        except docker.errors.DockerException:
            return error("Instance service unavailable, tell an admin.", 503)
    return jsonify(ok=True, state="none")


def load(app):
    app.register_blueprint(bp)
    # panel in the challenge window (loaded on every user page via {{ Plugins.* }})
    register_plugin_assets_directory(app, base_path="/plugins/instances/assets/")
    register_plugin_script("/plugins/instances/assets/instances.js")
    register_plugin_stylesheet("/plugins/instances/assets/instances.css")
