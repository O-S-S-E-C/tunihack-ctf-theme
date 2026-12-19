"""
instances: per-team challenge instances on a remote Docker host, for ANY challenge.

Admins attach an instance to a challenge in  Admin > Instances  by pasting a
compose-like YAML spec (see spec.py). Players then get a "Launch instance"
panel in that challenge's window (assets/instances.js / instances.css).

Nothing challenge-specific lives in this code:
  - per-challenge spec      -> CTFd database (table instance_configs)
  - global settings         -> CTFd config (instances_* keys), editable in the admin page
  - the flag                -> the challenge's static flag in CTFd ({{flag}} in the spec)
  - Docker connection       -> DOCKER_HOST / DOCKER_TLS_VERIFY / DOCKER_CERT_PATH env
                               (set by infra-ctfd cloud-init)

This repo is public: never put a flag or a secret in these files.
"""
import os
import threading
import time
from urllib.parse import urlparse

import docker
from flask import Blueprint, abort, jsonify, redirect, render_template_string, request, url_for

from CTFd.models import Challenges, Flags, db
from CTFd.plugins import (register_admin_plugin_menu_bar, register_plugin_assets_directory,
                          register_plugin_script, register_plugin_stylesheet)
from CTFd.utils import get_config, set_config
from CTFd.utils.decorators import admins_only, authed_only, ratelimit
from CTFd.utils.modes import TEAMS_MODE, get_model
from CTFd.utils.user import get_current_team, get_current_user, is_admin

from . import docker_ops as ops
from . import spec as specmod
from .models import InstanceConfig

HERE = os.path.dirname(os.path.abspath(__file__))
NO_TEAM = "Join or create a team first."
REAPER_SECONDS = 60
_lock = threading.Lock()   # one start/stop at a time (CTFd runs WORKERS=1)
bp = Blueprint("instances", __name__)


# ---------------------------------------------------------------- settings
DEFAULTS = {"port_lo": 31000, "port_hi": 31199, "max": 4, "ttl_minutes": 60}


def settings():
    """Global settings from CTFd config, with defaults. Edited in Admin > Instances."""
    def num(key):
        try:
            return int(get_config(f"instances_{key}") or DEFAULTS[key])
        except (TypeError, ValueError):
            return DEFAULTS[key]
    host = (get_config("instances_public_host")
            or urlparse(os.getenv("DOCKER_HOST", "")).hostname or "localhost")
    return {"host": host, "port_lo": num("port_lo"), "port_hi": num("port_hi"),
            "max": num("max"), "ttl_minutes": num("ttl_minutes")}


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


def challenge_config(chal_id):
    """(challenge, parsed spec) if players may start an instance for it, else (None, None)."""
    cfg = InstanceConfig.query.filter_by(challenge_id=chal_id, enabled=True).first()
    if cfg is None:
        return None, None
    chal = Challenges.query.filter_by(id=chal_id).first()
    if chal is None or (chal.state != "visible" and not is_admin()):
        return None, None
    return chal, specmod.parse(cfg.spec)   # SpecError if someone broke the stored spec


def ttl_seconds(spec):
    return 60 * (spec.get("ttl_minutes") or settings()["ttl_minutes"])


def challenge_flag(chal_id):
    flag = Flags.query.filter_by(challenge_id=chal_id, type="static").first()
    return flag.content if flag else None


def error(msg, code):
    return jsonify(ok=False, error=msg), code


# ---------------------------------------------------------------- player API
@bp.route("/plugins/instances/<int:chal_id>", methods=["GET"])
@authed_only
def status(chal_id):
    try:
        chal, spec = challenge_config(chal_id)
    except specmod.SpecError:
        return error("This instance is misconfigured, tell an admin.", 500)
    if chal is None:
        return jsonify(ok=True, enabled=False)   # no panel for this challenge
    account_id = current_account_id()
    if account_id is None:
        return jsonify(ok=True, enabled=True, state="noteam", error=NO_TEAM)
    try:
        client = docker_client()
        ops.reap_expired(client)
        info = ops.describe(client, chal_id, account_id, settings()["host"])
        return jsonify(ok=True, enabled=True, ttl=ttl_seconds(spec), **info)
    except docker.errors.DockerException:
        return error("Instance service unavailable, tell an admin.", 503)


@bp.route("/plugins/instances/<int:chal_id>", methods=["POST"])
@authed_only
@ratelimit(method="POST", limit=10, interval=60)
def start(chal_id):
    try:
        chal, spec = challenge_config(chal_id)
    except specmod.SpecError:
        return error("This instance is misconfigured, tell an admin.", 500)
    if chal is None:
        return error("This challenge has no instance.", 404)
    account_id = current_account_id()
    if account_id is None:
        return error(NO_TEAM, 403)
    flag = challenge_flag(chal_id)
    if flag is None and specmod.uses_flag(spec):
        return error("Challenge has no static flag configured, tell an admin.", 500)

    conf = settings()
    with _lock:
        try:
            client = docker_client()
            ops.reap_expired(client)
            if not ops.instance_containers(client, chal_id, account_id):
                if len(ops.all_instances(client)) >= conf["max"]:
                    return error("All instance slots are in use, try again in a few minutes.", 429)
                ops.spawn(client, chal_id, account_id, spec, flag=flag, host=conf["host"],
                          port_lo=conf["port_lo"], port_hi=conf["port_hi"],
                          ttl_seconds=ttl_seconds(spec))
            info = ops.describe(client, chal_id, account_id, conf["host"])
            return jsonify(ok=True, enabled=True, ttl=ttl_seconds(spec), **info)
        except docker.errors.ImageNotFound:
            return error("A challenge image is missing on the instance host, tell an admin.", 503)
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
            ops.destroy(docker_client(), chal_id, account_id)
        except docker.errors.DockerException:
            return error("Instance service unavailable, tell an admin.", 503)
    return jsonify(ok=True, enabled=True, state="none")


# ---------------------------------------------------------------- admin
def _template(name):
    with open(os.path.join(HERE, "templates", name), encoding="utf-8") as f:
        return f.read()


def _docker_overview():
    """(ok, version_or_error, images, instances) for the admin page."""
    try:
        client = docker_client()
        version = client.version().get("Version")
        images = sorted(t for i in client.images.list() for t in i.tags)
        return True, version, images, ops.all_instances(client)
    except Exception as e:
        return False, f"{type(e).__name__}: {e}", [], {}


def _account_name(account_id):
    acc = get_model().query.filter_by(id=account_id).first()
    return acc.name if acc else f"#{account_id}"


def admin_redirect(msg):
    return redirect(url_for("instances.admin_index", msg=msg))


@bp.route("/admin/instances", methods=["GET"])
@admins_only
def admin_index():
    ok, version, images, running = _docker_overview()
    configs = {c.challenge_id: c for c in InstanceConfig.query.all()}
    challenges = Challenges.query.order_by(Challenges.category, Challenges.name).all()
    names = {c.id: c.name for c in challenges}
    now = int(time.time())
    rows = []
    for (chal_id, account_id), containers in sorted(running.items()):
        exp = min(int(c.labels.get("ctfi.exp", 0)) for c in containers)
        rows.append({
            "chal_id": chal_id, "account_id": account_id,
            "challenge": names.get(chal_id, f"#{chal_id}"), "account": _account_name(account_id),
            "services": sorted(f"{c.labels.get('ctfi.service')} ({c.status})" for c in containers),
            "minutes_left": max(0, (exp - now) // 60),
        })
    return render_template_string(
        _template("admin.html"), ok=ok, version=version, images=images,
        challenges=challenges, configs=configs, running=rows, conf=settings(),
        docker_host=os.getenv("DOCKER_HOST", "(not set)"), message=request.args.get("msg"))


@bp.route("/admin/instances/settings", methods=["POST"])
@admins_only
def admin_settings():
    try:
        port_lo, port_hi = int(request.form["port_lo"]), int(request.form["port_hi"])
        mx, ttl = int(request.form["max"]), int(request.form["ttl_minutes"])
    except (KeyError, ValueError):
        abort(400)
    if not (1024 <= port_lo <= port_hi <= 65535 and 1 <= mx <= 500 and 1 <= ttl <= 1440):
        abort(400)
    set_config("instances_public_host", request.form.get("public_host", "").strip())
    set_config("instances_port_lo", port_lo)
    set_config("instances_port_hi", port_hi)
    set_config("instances_max", mx)
    set_config("instances_ttl_minutes", ttl)
    return admin_redirect("Settings saved.")


@bp.route("/admin/instances/stop/<int:chal_id>/<int:account_id>", methods=["POST"])
@admins_only
def admin_stop(chal_id, account_id):
    with _lock:
        ops.destroy(docker_client(), chal_id, account_id)
    return admin_redirect("Instance stopped.")


@bp.route("/admin/instances/<int:chal_id>", methods=["GET", "POST"])
@admins_only
def admin_edit(chal_id):
    chal = Challenges.query.filter_by(id=chal_id).first_or_404()
    cfg = InstanceConfig.query.filter_by(challenge_id=chal_id).first()
    text = cfg.spec if cfg else specmod.EXAMPLE
    errors, warnings, saved = [], [], None

    if request.method == "POST":
        action = request.form.get("action")
        if action == "delete" and cfg:
            db.session.delete(cfg)
            db.session.commit()
            return admin_redirect(f"Instance removed from '{chal.name}'.")
        if action in ("enable", "disable") and cfg:
            cfg.enabled = action == "enable"
            db.session.commit()
            return admin_redirect(f"Instance {action}d for '{chal.name}'.")
        if action == "save":
            text = request.form.get("spec", "")
            try:
                spec = specmod.parse(text)
            except specmod.SpecError as e:
                errors.append(str(e))
            else:
                if cfg is None:
                    cfg = InstanceConfig(challenge_id=chal_id, spec=text, enabled=True)
                    db.session.add(cfg)
                else:
                    cfg.spec = text
                db.session.commit()
                saved = ("Saved. Players can now launch this instance." if cfg.enabled
                         else "Saved (instance is disabled).")
                warnings += _spec_warnings(chal_id, spec)

    return render_template_string(
        _template("edit.html"), chal=chal, cfg=cfg, text=text, errors=errors,
        warnings=warnings, saved=saved, conf=settings())


def _spec_warnings(chal_id, spec):
    out = []
    if specmod.uses_flag(spec) and challenge_flag(chal_id) is None:
        out.append("The spec uses {{flag}} but this challenge has no static flag yet.")
    try:
        client = docker_client()
        for name, s in spec["services"].items():
            try:
                client.images.get(s["image"])
            except docker.errors.ImageNotFound:
                out.append(f"Image '{s['image']}' (service '{name}') is not on the instance host: "
                           f"build or pull it there before players launch.")
    except docker.errors.DockerException:
        out.append("Could not reach the instance host to check the images.")
    return out


# ---------------------------------------------------------------- cleanup
def _reaper():
    """Delete expired instances every minute, even if nobody opens a challenge."""
    while True:
        time.sleep(REAPER_SECONDS)
        try:
            ops.reap_expired(docker_client())
        except Exception:
            pass   # host down: try again next minute


def load(app):
    with app.app_context():
        # create only this plugin's table, if missing
        InstanceConfig.__table__.create(bind=db.engine, checkfirst=True)
    app.register_blueprint(bp)
    register_admin_plugin_menu_bar(title="Instances", route="/admin/instances")
    # player panel, loaded on every user page via {{ Plugins.scripts/styles }}
    register_plugin_assets_directory(app, base_path="/plugins/instances/assets/")
    register_plugin_script("/plugins/instances/assets/instances.js")
    register_plugin_stylesheet("/plugins/instances/assets/instances.css")
    if not app.config.get("TESTING"):
        threading.Thread(target=_reaper, name="instances-reaper", daemon=True).start()
