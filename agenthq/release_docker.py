"""Isolated rootless Docker adapter for the HQ-001 synthetic target only."""

from dataclasses import asdict
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import secrets
import subprocess
import tarfile
import threading
import time

from .release import Artifact, Check, Protection, ReleaseError, deploy, digest, encoded, save


ROOT = Path(__file__).resolve().parents[1]
SERVICE = "examples/release/"
SOURCES = ("agenthq/release.py", "agenthq/release_docker.py",
           SERVICE + "Dockerfile", SERVICE + "service.js")
DATA = {"schema": 1, "rows": [{"id": 1, "name": "synthetic"}]}
BASE = "node:22-alpine"


def checked(args, stage, *, payload=None, timeout=12):
    try:
        proc = subprocess.run(args, input=payload, capture_output=True,
                              timeout=timeout, check=True)
    except subprocess.CalledProcessError as error:
        category = next((key for key in ("cgroup", "CPU", "memory", "network", "alias",
                                          "permission", "platform", "not found", "conflict")
                         if key in error.stderr.decode(errors="ignore")), "unknown")
        raise ReleaseError(f"{stage} exited {error.returncode} ({category})") from error
    except subprocess.TimeoutExpired as error:
        raise ReleaseError(f"{stage} timeout") from error
    return proc.stdout


def docker(*args, **options):
    return checked(["docker", "--context", "rootless", *args],
                   "docker " + " ".join(args[:2]), **options).decode().strip()


def sources(commit, repository):
    """Verify the executed adapter and ship only two fixed, committed build inputs."""
    git = ["git", "--no-replace-objects", "-C", str(repository or ROOT), "cat-file"]
    if checked([*git, "-t", commit], "source type").strip() != b"commit":
        raise ReleaseError("expected git commit")
    archive = io.BytesIO()
    identities = {}
    with tarfile.open(mode="w", fileobj=archive) as tar:
        for path in SOURCES:
            content = checked([*git, "blob", f"{commit}:{path}"], "source read")
            if content != (ROOT / path).read_bytes():
                raise ReleaseError("local source diverges from pinned commit")
            if path.startswith(SERVICE):
                info = tarfile.TarInfo(path.removeprefix(SERVICE))
                info.size = len(content)
                tar.addfile(info, io.BytesIO(content))
                identities[path] = content.decode()
    return digest(identities), archive.getvalue()


def request(port, path, *, live=False):
    # No environment proxies, redirects, caller-supplied destinations or credentials.
    connection = HTTPConnection("127.0.0.1", port, timeout=2 if live else 3)
    try:
        connection.request("GET", path, headers={"X-HQ-Route": "live"} if live else {})
        response = connection.getresponse()
        body = json.loads(response.read(2048))
        if not isinstance(body, dict):
            return Check(502, {})
        return Check(response.status, body)
    except (OSError, HTTPException, ValueError):
        return Check(502, {})
    finally:
        connection.close()


class Proxy(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path not in ("/", "/ready"):
            self.send_error(404)
            return
        response = request(self.server.upstream, self.path, live=True)
        self.send_response(response.status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(encoded(response.body))

    def log_message(self, *args):
        pass


class DockerTarget:
    def __init__(self, log):
        self.log = log
        self.resources = {
            "name": "hq-001-" + secrets.token_hex(10),
            "containers": {}, "images": [], "network": None
        }
        self.name = self.resources["name"]
        self.labels = {"agenthq.task": "HQ-001", "agenthq.run": self.name}
        self.resources["labels"] = self.labels
        self.log.data.update(resources=self.resources, cleanup=False, data_restore=False)
        self.proxy = None
        self.pending = None

    def label_args(self, **extra):
        labels = {**self.labels, **extra}
        return [item for key, value in labels.items() for item in ("--label", f"{key}={value}")]

    def create(self):
        info = docker("info", "--format", "{{json .SecurityOptions}} {{.CPUCfsQuota}}")
        security, quota = info.rsplit(" ", 1)
        if "name=rootless" not in json.loads(security):
            raise ReleaseError("expected rootless daemon")
        self.resources["cpu_quota_supported"] = quota == "true"
        base = json.loads(docker("image", "inspect", BASE))[0]
        self.base_id = self.resources["base"] = base["Id"]
        self.base_layers = base["RootFS"]["Layers"]
        self.log.record("create_requested")
        self.pending = "network"
        network = docker("network", "create", *self.label_args(), self.name)
        self.resources["network"] = network
        self.pending = None
        network_info = json.loads(docker("network", "inspect", network))[0]
        if (network_info["Name"] != self.name or network_info["Driver"] != "bridge"
                or not self.labels.items() <= network_info["Labels"].items()):
            raise ReleaseError("network verification failed")
        self.log.record("network_created")

    def build(self, slot, source, context):
        commit = self.log.data["commit"]
        artifact_labels = {"agenthq.commit": commit, "agenthq.source": source,
                           "agenthq.slot": slot, "agenthq.base": self.base_id}
        iidfile = self.log.directory / (slot + ".iid")
        self.log.record("build", slot=slot, source=source)
        self.pending = "image " + slot
        docker("build", "--pull=false", "--network=none", "--iidfile", str(iidfile),
               "--build-arg", "BASE=" + BASE, "--build-arg", "SLOT=" + slot,
               *self.label_args(**artifact_labels), "-", payload=context, timeout=45)
        image = iidfile.read_text().strip()
        artifact = Artifact(commit, source, image)
        if not artifact.valid():
            raise ReleaseError("invalid build output")
        info = json.loads(docker("image", "inspect", image))[0]
        labels = info["Config"]["Labels"]
        if info["Id"] != image or not {**self.labels, **artifact_labels}.items() <= labels.items():
            raise ReleaseError("image labels mismatch")
        self.resources["images"].append(image)
        self.pending = None
        if (info["RootFS"]["Layers"][:-1] != self.base_layers
                or docker("image", "inspect", BASE, "--format", "{{.Id}}") != self.base_id):
            raise ReleaseError("base image changed")
        self.log.data[slot] = asdict(artifact)
        self.log.record("built", slot=slot, image=image)
        return artifact

    def start(self, name, artifact):
        db = name == "db"
        port = "8081" if name == "green" and self.log.data["scenario"] == "db-down" else "8080"
        fault = "1" if name == "green" and self.log.data["scenario"] == "http-500" else "0"
        role = "database" if db else "web"
        command = [
            "create", "--pull=never", "--name", self.name + "-" + name,
            "--network", self.resources["network"], "--network-alias", name,
            "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--pids-limit", "64", "--memory", "128m",
            *self.label_args(), "-e", "HQ_ROLE=" + role, "-e", "DB_PORT=" + port,
            "-e", "INJECT_500=" + fault,
        ]
        if self.resources["cpu_quota_supported"]:
            command += ["--cpus", "0.5"]
        if not db:
            command += ["--publish", "127.0.0.1::8080"]
        self.pending = "container " + name
        container = docker(*command, artifact.image)
        entry = {"id": container, "role": role, "db_port": port, "inject_500": fault}
        self.resources["containers"][name] = entry
        self.pending = None
        self.log.record("created", name=name)
        docker("start", container)
        if self.identify(name) != artifact:
            raise ReleaseError("container identity mismatch")
        self.log.record("started", name=name)
        if not db:
            deadline = time.monotonic() + 8
            for _ in range(30):
                check = self.probe(name, "/ready")
                if check.status == 200 or (port == "8081" and check.status == 503):
                    return
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.1)
            raise ReleaseError("container failed to start")

    def identify(self, slot):
        entry = self.resources["containers"][slot]
        info = json.loads(docker("container", "inspect", entry["id"]))[0]
        config, host = info["Config"], info["HostConfig"]
        labels = config["Labels"]
        networks = info["NetworkSettings"]["Networks"]
        if (not info["State"]["Running"] or info["Mounts"] or host["Privileged"]
                or config["Entrypoint"] != ["node", "/app/service.js"]
                or "HQ_ROLE=" + entry["role"] not in config["Env"]
                or not host["ReadonlyRootfs"] or host["CapDrop"] != ["ALL"]
                or config["User"] != "node" or not self.labels.items() <= labels.items()
                or list(networks) != [self.name]
                or networks[self.name]["NetworkID"] != self.resources["network"]):
            raise ReleaseError("container isolation or ownership check failed")
        ports = info["NetworkSettings"]["Ports"]
        if slot != "db":
            binding, = ports["8080/tcp"]
            if binding["HostIp"] != "127.0.0.1" or len(ports) != 1:
                raise ReleaseError("unexpected published address")
            entry["port"] = int(binding["HostPort"])
        elif ports:
            raise ReleaseError("database port exposed")
        entry.update(image=info["Image"], mounts=info["Mounts"], user=config["User"],
                     privileged=host["Privileged"], network=self.resources["network"],
                     read_only=host["ReadonlyRootfs"], ports=ports)
        return Artifact(labels["agenthq.commit"], labels["agenthq.source"], info["Image"])

    def route(self):
        self.proxy = ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
        self.switch("blue")
        self.resources["proxy"] = self.proxy.server_address
        self.thread = threading.Thread(target=self.proxy.serve_forever, args=(0.05,), daemon=True)
        self.thread.start()
        self.log.record("proxy_started")

    def switch(self, slot):
        self.proxy.upstream = self.resources["containers"][slot]["port"]

    def probe(self, slot, path):
        port = (self.proxy.server_port if slot == "live"
                else self.resources["containers"][slot]["port"])
        return request(port, path)

    def close(self):
        if self.proxy:
            if hasattr(self, "thread") and self.thread.is_alive():
                self.proxy.shutdown()
                self.thread.join(timeout=1)
            self.proxy.server_close()
        errors = []
        # Only immutable IDs obtained from successful creates in this invocation.
        for item in reversed(list(self.resources["containers"].values())):
            try:
                docker("container", "rm", "--force", item["id"])
            except ReleaseError:
                errors.append(item["id"])
        if self.resources["network"]:
            try:
                docker("network", "rm", self.resources["network"])
            except ReleaseError:
                errors.append(self.resources["network"])
        for image in self.resources["images"]:
            try:
                docker("image", "rm", "--no-prune", image)
            except ReleaseError:
                errors.append(image)
        for kind in ("container", "image", "network"):
            try:
                remaining = docker(kind, "ls", *([] if kind == "network" else ["-a"]),
                                   "--filter", "label=agenthq.run=" + self.name, "-q")
                if remaining:
                    errors.extend(remaining.splitlines())
            except ReleaseError:
                errors.append(kind + " list")
        self.log.data["cleanup"] = False if errors else (None if self.pending else True)
        self.log.record("cleanup", failed=errors, unknown=self.pending)
        if errors:
            raise ReleaseError("incomplete cleanup")


def drill(log, repository):
    source, context = sources(log.data["commit"], repository)
    target = DockerTarget(log)
    try:
        target.create()
        blue = target.build("blue", source, context)
        green = target.build("green", source, context)
        target.start("db", blue)
        target.start("blue", blue)
        target.route()
        # Capture every record from the read-only fixture as a logical backup.
        backup = target.probe("live", "/").body.get("data")
        if backup != DATA:
            raise ReleaseError("unexpected snapshot")
        backup_file = log.directory / "backup.json"
        save(backup_file, backup)
        protection = Protection(compatible=backup["schema"] == 1,
                                backup_digest=digest(json.loads(backup_file.read_bytes())),
                                web_only=True)
        log.data["protection"] = asdict(protection)
        log.record("backup")

        target.start("qa", green)
        checks = {path: target.probe("qa", path) for path in ("/ready", "/")}
        approval = {"artifact": asdict(target.identify("qa")),
                    "checks": [{"path": path, **asdict(check)} for path, check in checks.items()],
                    "passed": all(check.healthy("green", DATA) for check in checks.values())}
        approved_digest = digest(approval)
        evidence_file = log.directory / "qa.json"
        save(evidence_file, approval)
        log.data["qa"] = {**approval, "sha256": approved_digest}
        log.record("image_qa")
        if approval["artifact"] != asdict(green) or not approval["passed"]:
            raise ReleaseError("image QA failed")

        target.start("green", green)
        if digest(json.loads(backup_file.read_bytes())) != protection.backup_digest:
            raise ReleaseError("backup changed")
        result = deploy(target, blue, green, json.loads(evidence_file.read_bytes()),
                        approved_digest, protection, DATA, log)
        log.record("application", result=result)
        # Report a fault drill as successful only for the intended failure.
        if log.data["scenario"] == "db-down":
            if not any(event["phase"] == "readiness" and event["status"] == 503
                       and event["body"].get("error") == "database"
                       and event["body"].get("code") == "ECONNREFUSED"
                       for event in log.data["events"]):
                raise ReleaseError("database failure unverified")
        elif log.data["scenario"] == "http-500":
            if not any(event["phase"] == "monitor" and event["status"] == 500
                       and event["body"].get("error") == "application"
                       for event in log.data["events"]):
                raise ReleaseError("HTTP 500 unverified")
        return result
    except Exception as error:
        reason = str(error) if isinstance(error, ReleaseError) else type(error).__name__
        log.record("drill_failed", reason=reason, pending=target.pending)
        raise
    finally:
        target.close()
