"""
instances: per-team challenge instances on a remote Docker host.

Step 3a: skeleton + connectivity check only.

The Docker connection comes entirely from the CTFd container's environment
(set by infra-ctfd cloud-init):
    DOCKER_HOST=tcp://<challenge vm>:2376
    DOCKER_TLS_VERIFY=1
    DOCKER_CERT_PATH=/opt/docker-client   (ca.pem, cert.pem, key.pem)
"""
import os

import docker
from flask import Blueprint, jsonify

from CTFd.utils.decorators import admins_only

bp = Blueprint("instances", __name__)


def docker_client():
    # Created per call, never at import: if the challenge VM is down, CTFd must
    # still start; only this plugin's routes report the error.
    return docker.from_env(timeout=15)


@bp.route("/plugins/instances/ping")
@admins_only
def ping():
    """Admin-only: prove CTFd can reach and control the challenge VM's Docker."""
    try:
        client = docker_client()
        version = client.version()
        images = sorted(tag for image in client.images.list() for tag in image.tags)
        return jsonify(
            ok=True,
            docker_host=os.getenv("DOCKER_HOST"),
            docker_version=version.get("Version"),
            images=images,
        )
    except Exception as e:  # shown to admins only
        return jsonify(
            ok=False,
            docker_host=os.getenv("DOCKER_HOST"),
            error=f"{type(e).__name__}: {e}",
        ), 502


def load(app):
    app.register_blueprint(bp)
