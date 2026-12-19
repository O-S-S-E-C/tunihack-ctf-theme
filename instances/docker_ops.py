"""
Docker side of the plugin: create / inspect / delete one team's instance on the
remote Docker host. No CTFd imports here, so it is easy to test on its own.

State lives only in labels on the containers and the network:
    ctfi.chal      CTFd challenge id
    ctfi.account   team id (teams mode) or user id (users mode)
    ctfi.service   service name from the spec
    ctfi.exp       unix time when the instance expires
    ctfi.ports     JSON [[container_port, "http"|"tcp", public_port], ...]
    ctfi.ready     optional log text that means "this service is ready"
Labels are matched exactly; names are never used to find things, because
docker name filters are partial ("c1-a1" would also match "c1-a10").
"""
import json
import random
import secrets
import time

import docker

from . import spec as specmod

LABEL = "ctfi"


def _labels(chal_id, account_id):
    return [f"{LABEL}.chal={chal_id}", f"{LABEL}.account={account_id}"]


def instance_containers(client, chal_id, account_id):
    return client.containers.list(all=True, filters={"label": _labels(chal_id, account_id)})


def all_instances(client):
    """{(chal_id, account_id): [containers]} for every running instance."""
    found = {}
    for c in client.containers.list(all=True, filters={"label": f"{LABEL}.chal"}):
        key = (int(c.labels[f"{LABEL}.chal"]), int(c.labels[f"{LABEL}.account"]))
        found.setdefault(key, []).append(c)
    return found


def used_ports(client):
    used = set()
    for c in client.containers.list(all=True, filters={"label": f"{LABEL}.chal"}):
        for _, _, public in json.loads(c.labels.get(f"{LABEL}.ports", "[]")):
            used.add(int(public))
    return used


def destroy(client, chal_id, account_id):
    """Remove one instance's containers + network. Safe to call twice."""
    for c in instance_containers(client, chal_id, account_id):
        try:
            c.remove(force=True, v=True)
        except docker.errors.NotFound:
            pass
    for n in client.networks.list(filters={"label": _labels(chal_id, account_id)}):
        try:
            n.remove()
        except docker.errors.NotFound:
            pass


def reap_expired(client):
    """Delete every expired instance. Returns how many were removed."""
    now = time.time()
    removed = 0
    for (chal_id, account_id), containers in all_instances(client).items():
        exp = min(int(c.labels.get(f"{LABEL}.exp", 0)) for c in containers)
        if exp < now:
            destroy(client, chal_id, account_id)
            removed += 1
    return removed


def spawn(client, chal_id, account_id, spec, *, flag, host, port_lo, port_hi, ttl_seconds):
    """Start every service of the spec on a private network. All or nothing."""
    name = f"ctfi-c{chal_id}-a{account_id}"
    base = {f"{LABEL}.chal": str(chal_id), f"{LABEL}.account": str(account_id)}
    exp = int(time.time()) + ttl_seconds
    secret = secrets.token_hex(12)

    wanted = [(svc, port) for svc, s in spec["services"].items() for port, _ in s["expose"]]
    free = [p for p in range(port_lo, port_hi + 1) if p not in used_ports(client)]
    if len(free) < len(wanted):
        raise RuntimeError("no free ports")
    ports = dict(zip(wanted, random.sample(free, len(wanted))))

    def fill(value):
        return specmod.render(value, flag=flag, secret=secret, host=host, ports=ports)

    try:
        client.networks.create(name, driver="bridge", labels=base)
        for svc, s in spec["services"].items():   # in spec order (e.g. db before web)
            mapping = [[cport, kind, ports[(svc, cport)]] for cport, kind in s["expose"]]
            labels = {**base, f"{LABEL}.service": svc, f"{LABEL}.exp": str(exp),
                      f"{LABEL}.ports": json.dumps(mapping)}
            if s["ready_log"]:
                labels[f"{LABEL}.ready"] = s["ready_log"]
            client.containers.run(
                s["image"],
                name=f"{name}-{svc}",
                command=[fill(c) for c in s["command"]] or None,
                environment={k: fill(v) for k, v in s["environment"].items()},
                ports={f"{cport}/tcp": public for cport, _, public in mapping},
                network=name,
                # other services reach this one by its service name, like compose
                networking_config={name: client.api.create_endpoint_config(aliases=[svc])},
                labels=labels,
                mem_limit=s["mem"], memswap_limit=s["mem"],
                nano_cpus=int(s["cpus"] * 1e9), pids_limit=s["pids"],
                detach=True,
            )
    except Exception:
        destroy(client, chal_id, account_id)   # never leave half an instance behind
        raise


def describe(client, chal_id, account_id, host):
    containers = instance_containers(client, chal_id, account_id)
    if not containers:
        return {"state": "none"}

    endpoints, ready, failed = [], True, False
    for c in containers:
        svc = c.labels.get(f"{LABEL}.service", "?")
        for cport, kind, public in json.loads(c.labels.get(f"{LABEL}.ports", "[]")):
            address = f"http://{host}:{public}" if kind == "http" else f"{host}:{public}"
            endpoints.append({"service": svc, "port": cport, "kind": kind, "address": address})
        if c.status in ("exited", "dead"):
            failed = True
        elif c.status != "running":
            ready = False
        elif c.labels.get(f"{LABEL}.ready"):
            try:
                if c.labels[f"{LABEL}.ready"].encode() not in c.logs(tail=200):
                    ready = False
            except docker.errors.APIError:
                ready = False

    endpoints.sort(key=lambda e: (e["kind"] != "http", e["service"], e["port"]))
    exp = min(int(c.labels.get(f"{LABEL}.exp", 0)) for c in containers)
    return {
        "state": "failed" if failed else "ready" if ready else "starting",
        "endpoints": endpoints,
        "seconds_left": max(0, exp - int(time.time())),
    }
