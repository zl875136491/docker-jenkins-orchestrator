"""Docker Swarm deployment adapter for rendered Compose service mappings."""

from __future__ import annotations

import re
import time
from hashlib import sha256
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from copy import copy
from typing import Any, Callable, Literal
from urllib.parse import urlsplit

from orchestrator.adapters import AdapterError
from orchestrator.jenkins_diagnostics import redact_console
from orchestrator.models import DeploymentService, PublishedPort as PublishedPortModel, ResourceState
from orchestrator.naming import NamingError, bounded_resource_name, build_namespace, external_namespace, managed_volume_name


_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_ENV_KEY_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PORT_PROTOCOLS = {"tcp", "udp", "sctp"}
_DURATION_PART = re.compile(r"(?P<value>\d+(?:\.\d+)?)(?P<unit>ns|us|ms|s|m|h)")
_SUPPORTED_SERVICE_FIELDS = {
    "image",
    "command",
    "environment",
    "ports",
    "volumes",
    "shm_size",
    "working_dir",
    "labels",
    "restart",
    "healthcheck",
    "deploy",
    # Compose orchestration metadata is intentionally handled outside a
    # Swarm service specification.  The application overlay network provides
    # service discovery and Docker's scheduler provides restart behavior.
    "depends_on",
    "expose",
}
_REJECTED_SERVICE_FIELDS = {
    "build",
    "container_name",
    "configs",
    "devices",
    "dns",
    "dns_opt",
    "dns_search",
    "entrypoint",
    "extra_hosts",
    "gpus",
    "init",
    "ipc",
    "links",
    "logging",
    "network_mode",
    "networks",
    "pid",
    "privileged",
    "profiles",
    "read_only",
    "runtime",
    "secrets",
    "stop_grace_period",
    "stop_signal",
    "sysctls",
    "tmpfs",
    "tty",
    "ulimits",
    "user",
    "working_dir_host",
}
_SUPPORTED_DEPLOY_FIELDS = {"mode", "replicas", "restart_policy"}
_DEPENDENCY_CONDITIONS = {"service_started", "service_healthy"}
_SUPPORTED_TOP_LEVEL_FIELDS = {"version", "name", "services", "volumes"}
_MAX_DOCKER_NAME_LENGTH = 63
_APPID_LABEL = "io.docker-jenkins-orchestrator.appid"
_NAMESPACE_LABEL = "io.docker-jenkins-orchestrator.namespace"
_COMPOSE_SERVICE_LABEL = "io.docker-jenkins-orchestrator.compose-service"
_BUILD_LABEL = "io.docker-jenkins-orchestrator.build-id"
_MANAGED_LABEL = "io.docker-jenkins-orchestrator.managed"
_LOGICAL_LABEL = "io.docker-jenkins-orchestrator.logical-name"


class DockerServiceError(AdapterError):
    """A Swarm operation failed without including sensitive service values."""

    def __init__(
        self,
        message: str,
        *,
        error_detail: dict[str, Any] | None = None,
        raw_log_excerpt: str | None = None,
    ) -> None:
        super().__init__(message)
        if error_detail is not None:
            self.error_detail = error_detail
        if raw_log_excerpt is not None:
            self.raw_log_excerpt = raw_log_excerpt


_SAFE_PORT_EXCERPT_RE = re.compile(
    r"^\s*(?:\d{1,3}(?:\.\d{1,3}){3}:)?\d+(?:-\d+)?(?::\d+(?:-\d+)?)?(?:/(?:tcp|udp|sctp))?\s*$",
    re.IGNORECASE,
)
_SAFE_COMPOSE_KEY_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


def _compose_validation_error(
    message: str,
    *,
    subcode: str = "INVALID_COMPOSE_CONFIG",
    service: str | None = None,
    config_path: str | None = None,
    compose_fields: list[str] | None = None,
    endpoint_variable: str | None = None,
    raw_detail: str | None = None,
) -> DockerServiceError:
    safe_service = service if isinstance(service, str) and _NAME_PATTERN.fullmatch(service) else None
    detail: dict[str, Any] = {
        "code": "COMPOSE_CONFIG_ERROR",
        "subcode": subcode,
        "recognized": True,
    }
    if safe_service:
        detail["service"] = safe_service
    if config_path:
        detail["config_path"] = config_path
    if compose_fields:
        safe_fields = [item for item in compose_fields if isinstance(item, str) and _SAFE_COMPOSE_KEY_RE.fullmatch(item)]
        if safe_fields:
            detail["compose_fields"] = safe_fields
    if endpoint_variable:
        detail["endpoint_variable"] = endpoint_variable
    location = config_path or (f"services.{safe_service}" if safe_service else "compose")
    excerpt = f"[validating] {location}: {raw_detail or message}"
    return DockerServiceError(message, error_detail=detail, raw_log_excerpt=excerpt)


def _wrap_compose_error(
    exc: DockerServiceError,
    *,
    service: str | None = None,
    field: str | None = None,
    default_subcode: str = "INVALID_COMPOSE_CONFIG",
) -> DockerServiceError:
    safe_service = service if isinstance(service, str) and _NAME_PATTERN.fullmatch(service) else None
    existing_detail = getattr(exc, "error_detail", None)
    detail = dict(existing_detail) if isinstance(existing_detail, dict) else {}
    subcode = detail.get("subcode") or default_subcode
    config_path = detail.get("config_path")
    if safe_service:
        detail["service"] = safe_service
        if field:
            config_path = f"services.{safe_service}.{field}"
        elif not config_path:
            config_path = f"services.{safe_service}"
    elif field and not config_path:
        config_path = field
    if config_path:
        detail["config_path"] = config_path
    detail["code"] = detail.get("code") or "COMPOSE_CONFIG_ERROR"
    detail["subcode"] = subcode
    detail["recognized"] = True
    location = config_path or (f"services.{safe_service}" if safe_service else "compose")
    existing_excerpt = getattr(exc, "raw_log_excerpt", None)
    if isinstance(existing_excerpt, str) and existing_excerpt.strip():
        if config_path and config_path not in existing_excerpt:
            suffix = existing_excerpt.split(": ", 1)[-1]
            excerpt = f"[validating] {location}: {suffix}"
        else:
            excerpt = existing_excerpt
    else:
        excerpt = f"[validating] {location}: {exc}"
    return DockerServiceError(str(exc), error_detail=detail, raw_log_excerpt=excerpt)


@dataclass(frozen=True)
class PublishedPort:
    """A normalized Swarm service port publication."""

    target_port: int
    published_port: int | None
    protocol: str = "tcp"
    mode: str = "ingress"

    def endpoint_spec(self) -> dict[str, Any]:
        spec: dict[str, Any] = {
            "Protocol": self.protocol,
            "TargetPort": self.target_port,
            "PublishMode": self.mode,
        }
        if self.published_port is not None:
            spec["PublishedPort"] = self.published_port
        return spec


@dataclass(frozen=True)
class ServiceDeployment:
    """The Docker-facing result for a single Compose service."""

    service_id: str
    service_name: str
    image: str
    action: Literal["created", "updated"]
    endpoint: str | None
    ports: tuple[PublishedPort, ...]

    def to_model(self, appid: str, build_id: str, *, status: str = "deployed") -> DeploymentService:
        """Convert this external result into the repository's domain model."""

        return DeploymentService(
            service_id=self.service_id,
            appid=appid,
            build_id=build_id,
            service_name=self.service_name,
            image=self.image,
            status=status,
            endpoint=self.endpoint,
            published_ports=[
                PublishedPortModel(
                    target_port=port.target_port,
                    published_port=port.published_port,
                    protocol=port.protocol,
                    mode=port.mode,
                )
                for port in self.ports
            ],
        )


@dataclass(frozen=True)
class SwarmDeployment:
    """Structured outcome for all services in one application deployment."""

    appid: str
    network_name: str
    services: tuple[ServiceDeployment, ...]

    def to_models(self, build_id: str, *, status: str = "deployed") -> list[DeploymentService]:
        return [service.to_model(self.appid, build_id, status=status) for service in self.services]


class DockerSwarmAdapter:
    """Create or update app-namespaced Docker Swarm services.

    The adapter intentionally accepts a high-level Docker SDK client through
    ``docker_client``.  Tests can pass a small fake, and production clients are
    not instantiated until deployment actually begins.
    """

    def __init__(
        self,
        base_url: str | None = None,
        network_name: str = "orchestrator",
        *,
        docker_client: Any | None = None,
        client_factory: Callable[[str | None], Any] | None = None,
        readiness_timeout_seconds: float = 60.0,
        readiness_poll_interval_seconds: float = 1.0,
        published_port_range_start: int = 18000,
        published_port_range_end: int = 18999,
        workspace_host_root: Path | None = None,
        workspace_shared_storage: bool = False,
    ) -> None:
        if not isinstance(network_name, str) or not _NAME_PATTERN.fullmatch(network_name):
            raise ValueError("Docker services network name is invalid")
        if isinstance(readiness_timeout_seconds, bool) or readiness_timeout_seconds < 0:
            raise ValueError("Docker service readiness timeout is invalid")
        if isinstance(readiness_poll_interval_seconds, bool) or readiness_poll_interval_seconds <= 0:
            raise ValueError("Docker service readiness poll interval is invalid")
        if isinstance(published_port_range_start, bool) or not 1 <= published_port_range_start <= 65535:
            raise ValueError("Docker published port range start is invalid")
        if isinstance(published_port_range_end, bool) or not 1 <= published_port_range_end <= 65535:
            raise ValueError("Docker published port range end is invalid")
        if published_port_range_start > published_port_range_end:
            raise ValueError("Docker published port range start must not exceed end")
        self.base_url = base_url
        self.network_name = network_name
        self.readiness_timeout_seconds = float(readiness_timeout_seconds)
        self.readiness_poll_interval_seconds = float(readiness_poll_interval_seconds)
        self.published_port_range_start = int(published_port_range_start)
        self.published_port_range_end = int(published_port_range_end)
        self._docker_client = docker_client
        self._client_factory = client_factory or self._create_client
        self.workspace_host_root = workspace_host_root
        self.workspace_shared_storage = workspace_shared_storage
        self._build_id: str | None = None
        self._tracker: Any | None = None
        self._target = f"docker:{base_url or 'unix:///var/run/docker.sock'}"
        self._node_id: str | None = None

    def deploy_build(self, appid: str, build_id: str, compose: Mapping[str, Any], tracker: Any) -> SwarmDeployment:
        adapter = copy(self)
        adapter._build_id = build_id
        adapter._tracker = tracker
        adapter._allowed_bind_root = (
            adapter.workspace_host_root / external_namespace(appid) / "snapshots" / build_id / "files"
            if adapter.workspace_host_root is not None else None
        )
        adapter.validate_build_compose(compose)
        for service in self._compose_services(compose).values():
            image = service.get("image", "")
            if not isinstance(image, str) or not image.rsplit(":", 1)[-1].startswith(build_id + "-"):
                raise DockerServiceError("Build services require build-exclusive image references")
        return adapter.deploy(appid, compose)

    def validate_build_compose(self, compose: Mapping[str, Any], *, environment: Mapping[str, str] | None = None) -> None:
        if compose.get("networks") or compose.get("secrets") or compose.get("configs"):
            fields = [key for key in ("networks", "secrets", "configs") if compose.get(key)]
            raise _compose_validation_error(
                "Build-isolated deployments cannot reference external networks, secrets or configs",
                subcode="UNSUPPORTED_COMPOSE_FIELD",
                config_path="compose",
                compose_fields=fields,
            )
        volumes = compose.get("volumes", {})
        if not isinstance(volumes, Mapping):
            raise _compose_validation_error(
                "Compose volumes must be a mapping",
                subcode="INVALID_COMPOSE_CONFIG",
                config_path="volumes",
            )
        for vol_name, definition in volumes.items():
            vol_path = f"volumes.{vol_name}" if isinstance(vol_name, str) and _NAME_PATTERN.fullmatch(vol_name) else "volumes"
            if definition is not None and not isinstance(definition, Mapping):
                raise _compose_validation_error(
                    "Compose volume definition is invalid",
                    subcode="INVALID_COMPOSE_CONFIG",
                    config_path=vol_path,
                )
            if isinstance(definition, Mapping) and (definition.get("external") or definition.get("driver_opts") or definition.get("driver") not in (None, "local")):
                raise _compose_validation_error(
                    "Shared/external volume backends cannot be isolated by build",
                    subcode="UNSUPPORTED_COMPOSE_FIELD",
                    config_path=vol_path,
                )
        for svc_name, definition in self._compose_services(compose).items():
            for mount in definition.get("volumes", []):
                source = mount.split(":")[0] if isinstance(mount, str) else mount.get("source", "") if isinstance(mount, Mapping) else ""
                if not isinstance(source, str) or not source:
                    raise _compose_validation_error(
                        "Anonymous mounts are not supported in build-isolated deployments",
                        subcode="UNSUPPORTED_COMPOSE_FIELD",
                        service=svc_name,
                        config_path=f"services.{svc_name}.volumes" if _NAME_PATTERN.fullmatch(svc_name) else "volumes",
                    )
                if source.startswith("/"):
                    allowed = getattr(self, "_allowed_bind_root", self.workspace_host_root)
                    if allowed is None or not Path(source).is_relative_to(allowed) or ".." in Path(source).parts:
                        raise _compose_validation_error(
                            "Absolute bind mounts must belong to the build workspace",
                            subcode="UNSUPPORTED_COMPOSE_FIELD",
                            service=svc_name,
                            config_path=f"services.{svc_name}.volumes" if _NAME_PATTERN.fullmatch(svc_name) else "volumes",
                        )
        warnings = self._validate_private_backends(compose, environment or {})
        return warnings

    def _validate_private_backends(self, compose: Mapping[str, Any], environment: Mapping[str, str]) -> list[dict[str, Any]]:
        """Detect external stateful endpoints and return as non-blocking warnings.
        
        No longer blocks builds for external databases - returns warnings instead.
        Broken URI formats still cause INVALID_STATEFUL_ENDPOINT errors.
        """
        warnings = []
        services = self._compose_services(compose)
        private_hosts = set(services) | {"localhost", "127.0.0.1", "::1"}
        stateful_schemes = {"postgres", "postgresql", "mysql", "mariadb", "mongodb", "mongodb+srv", "redis", "rediss", "amqp", "amqps", "nats", "s3", "gs"}
        # Match endpoint variables: *_HOST, *_URL, *_URI, *_DSN, *_ENDPOINT, *_SERVER, *_ADDRESS
        # Heuristic pattern covers common database/storage/messaging endpoints without hardcoding all vendor names
        endpoint_key = re.compile(r"_(?:HOST|URL|URI|DSN|ENDPOINT|SERVER|ADDRESS)(?:_\w+)?$|^(?:HOST|URL|URI|DSN|ENDPOINT|SERVER)$", re.IGNORECASE)
        # Only scan actual service environment declarations (real Compose references), not runtime environment
        configurations = [(name, dict(value.split("=", 1) for value in self._environment(service.get("environment")))) for name, service in services.items()]
        
        # Aggregate warnings by (key, locations) to avoid duplicates
        warning_map: dict[str, dict[str, Any]] = {}
        
        for service_name, values in configurations:
            for key, raw in values.items():
                value = str(raw)
                # Resolve ${VAR:-default} with Compose semantics:
                # Only use actual values from environment, not templates from values
                def resolve_var(match):
                    var_name = match.group(1)
                    separator = match.group(2)  # ":-", "-", or None
                    default_val = match.group(3) if match.group(3) is not None else ""
                    
                    # Only check environment for actual values, never values (which may contain templates)
                    if var_name in environment:
                        env_val = environment[var_name]
                        # ${VAR:-default} treats empty as unset, ${VAR-default} doesn't
                        if separator == ":-" and env_val == "":
                            return default_val
                        return str(env_val)
                    # Variable not in environment
                    if separator:  # Has default
                        return default_val
                    # No default and not in environment - leave unresolved
                    return match.group(0)
                
                value = re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?:(:-|-)([^}]*))?\}", resolve_var, value)
                upper_key = key.upper()
                
                if upper_key in {"S3_BUCKET", "AWS_S3_BUCKET", "STORAGE_BUCKET", "GOOGLE_STORAGE_BUCKET"} and value:
                    endpoint_keys = {"S3_ENDPOINT", "MINIO_ENDPOINT", "STORAGE_ENDPOINT", "AWS_ENDPOINT_URL", "AWS_ENDPOINT_URL_S3"}
                    local_endpoint = False
                    for endpoint_key_name in endpoint_keys:
                        endpoint = str(values.get(endpoint_key_name, environment.get(endpoint_key_name, "")))
                        try:
                            host = urlsplit(endpoint if "://" in endpoint else "//" + endpoint).hostname
                        except ValueError:
                            host = None
                        if host in services:
                            local_endpoint = True
                    if not local_endpoint:
                        # 外部存储：生成warning而非阻断
                        loc = {"service": service_name, "key": key}
                        if key not in warning_map:
                            warning_map[key] = {
                                "code": "EXTERNAL_STORAGE_DETECTED",
                                "severity": "warning",
                                "blocking": False,
                                "message": "检测到外部存储配置",
                                "environment_key": key,
                                "locations": [loc],
                            }
                        else:
                            # Deduplicate by (service, key)
                            if not any(l.get("service") == service_name and l.get("key") == key for l in warning_map[key]["locations"]):
                                warning_map[key]["locations"].append(loc)
                    continue
                
                # Check if this is an endpoint variable
                is_endpoint = bool(endpoint_key.search(upper_key)) or upper_key in {"PGHOST", "AWS_ENDPOINT_URL", "AWS_ENDPOINT_URL_S3"}
                if not value or not is_endpoint:
                    continue
                
                # Unresolved variables are errors
                if "${" in value:
                    raise _compose_validation_error(
                        f"Stateful endpoint configuration {key} is unresolved",
                        subcode="INVALID_COMPOSE_CONFIG",
                        service=service_name,
                        config_path=f"services.{service_name}.environment.{key}" if _NAME_PATTERN.fullmatch(service_name) else f"environment.{key}",
                        endpoint_variable=key,
                    )
                
                # Try to parse as URI
                try:
                    parsed = urlsplit(value)
                    # Additional heuristic: if it looks like a URI scheme, require valid parsing
                    if parsed.scheme in stateful_schemes or "://" in value:
                        host = parsed.hostname
                        # Also validate port if present (will raise ValueError if invalid)
                        _ = parsed.port  # Access to validate port format
                        if not host:
                            # Has scheme but no valid host - this is a broken URI
                            raise ValueError("Invalid URI: no hostname")
                    else:
                        # Might be just a hostname:port or IP address
                        parsed_bare = urlsplit("//" + value)
                        host = parsed_bare.hostname
                        _ = parsed_bare.port  # Validate port if present
                        if not host:
                            # Can't parse even as hostname - broken format
                            raise ValueError("Invalid endpoint format")
                except ValueError:
                    # Broken URI format - block with INVALID_STATEFUL_ENDPOINT (security)
                    error_detail = {
                        "code": "COMPOSE_CONFIG_ERROR",
                        "subcode": "INVALID_STATEFUL_ENDPOINT",
                        "category": "configuration_error",
                        "responsible_party": "app_developer",
                        "summary": f"服务配置中端点格式无效",
                        "endpoint_variable": key,
                        "config_path": f"services.{service_name}.environment.{key}",
                        "action_guidance": "检查端点配置格式是否正确",
                        "recognized": True,
                    }
                    exc = DockerServiceError(
                        f"Invalid stateful endpoint format in {key}",
                        error_detail=error_detail,
                        raw_log_excerpt=f"[validating] services.{service_name}.environment.{key}: Invalid stateful endpoint format in {key}",
                    )
                    raise exc
                
                # Valid format - check if external
                if host and host not in private_hosts:
                    # 外部端点：生成非阻断warning（不再抛异常阻断构建）
                    loc = {"service": service_name, "key": key}
                    if key not in warning_map:
                        warning_map[key] = {
                            "code": "EXTERNAL_DEPENDENCY_DETECTED",
                            "severity": "warning",
                            "blocking": False,
                            "message": "检测到外部依赖端点配置",
                            "environment_key": key,
                            "locations": [loc],
                        }
                    else:
                        # Deduplicate by (service, key)
                        if not any(l.get("service") == service_name and l.get("key") == key for l in warning_map[key]["locations"]):
                            warning_map[key]["locations"].append(loc)
        
        return list(warning_map.values())

    def _assert_tracked_identity(self, kind: str, name: str, obj: Any) -> None:
        if self._tracker is None:
            return
        self._tracker.guard()
        manifest = self._tracker.repository.get_build_resources(self._build_id)
        for resource in manifest.resources.values():
            if resource.kind == kind and resource.target == self._target and resource.name == name and resource.native_id:
                if resource.native_id != self._object_id(obj):
                    raise DockerServiceError("Build resource identity changed; refusing reuse")
                if kind == "volume" and resource.metadata.get("creation_token") != self._volume_creation_token(obj):
                    raise DockerServiceError("Build volume creation identity changed; refusing reuse")

    @staticmethod
    def _volume_creation_token(volume: Any) -> str:
        created_at = volume.attrs.get("CreatedAt")
        if not isinstance(created_at, str) or not created_at:
            raise DockerServiceError("Build volume creation identity is unavailable")
        return sha256(created_at.encode()).hexdigest()

    def _record(self, kind: str, name: str, *, native_id: str | None = None, state: ResourceState = ResourceState.PLANNED,
                metadata: dict[str, Any] | None = None) -> None:
        if self._tracker is not None:
            self._tracker.guard()
            self._tracker.record(kind, name, target=self._target, native_id=native_id, state=state,
                                 metadata={"node_id": self._node_id, **(metadata or {})})

    def _build_labels(self, appid: str, namespace: str, logical_name: str = "default") -> dict[str, str]:
        labels = {_APPID_LABEL: appid, _NAMESPACE_LABEL: namespace}
        if self._build_id is not None:
            labels.update({_BUILD_LABEL: self._build_id, _MANAGED_LABEL: "true", _LOGICAL_LABEL: logical_name})
        return labels

    def _prepare_build_volumes(self, client: Any, appid: str, namespace: str, sources: Mapping[str, str]) -> None:
        for alias, name in sources.items():
            self._record("volume", name, metadata={"alias": alias})
            try:
                volume = client.volumes.get(name)
            except Exception as exc:
                if not self._is_not_found(exc):
                    raise DockerServiceError("Unable to inspect build volume") from exc
                self._tracker.guard()
                volume = client.volumes.create(name=name, driver="local", labels=self._build_labels(appid, namespace, alias))
            self._assert_resource_owner(volume, appid, namespace, kind="volume", name=name)
            self._assert_tracked_identity("volume", name, volume)
            self._record("volume", name, native_id=self._object_id(volume) or name, state=ResourceState.PRESENT,
                         metadata={"alias": alias, "creation_token": self._volume_creation_token(volume)})

    @classmethod
    def from_settings(cls, settings: Any, *, docker_client: Any | None = None) -> "DockerSwarmAdapter":
        return cls(
            settings.docker_base_url,
            settings.docker_services_network,
            docker_client=docker_client,
            readiness_timeout_seconds=getattr(settings, "deployment_readiness_timeout_seconds", 60),
            readiness_poll_interval_seconds=getattr(settings, "deployment_readiness_poll_interval_seconds", 1.0),
            published_port_range_start=getattr(settings, "deployment_port_range_start", 18000),
            published_port_range_end=getattr(settings, "deployment_port_range_end", 18999),
            workspace_host_root=(settings.workspace_host_root or settings.workspace_root).absolute(),
            workspace_shared_storage=settings.workspace_shared_storage,
        )

    def __repr__(self) -> str:
        return f"DockerSwarmAdapter(base_url={self.base_url!r}, network_name={self.network_name!r})"

    def deploy(self, appid: str, compose: Mapping[str, Any]) -> SwarmDeployment:
        """Create or update every service in a Compose document.

        ``depends_on`` and ``expose`` are Compose orchestration hints, not
        Swarm service properties.  Internal communication happens through the
        application overlay network; only ``ports`` become published endpoint
        specifications.  ``env_file`` is deliberately rejected because a
        Jenkins result artifact contains JSON, not the referenced file.  The
        caller must resolve those values into ``environment`` before handing
        the document to this adapter.
        """

        namespace = build_namespace(appid, self._build_id) if self._build_id is not None else self._namespace(appid)
        # Complete every deterministic validation before connecting to Docker.
        # In particular, image presence, service names, and dependency cycles
        # used to be checked while the deployment loop was already under way.
        self.validate_compose(compose)
        services = self._compose_services(compose)
        self._validate_unique_deployment_service_names(appid, namespace, services)
        volume_sources = self._volume_sources(compose, namespace)
        if self._build_id is not None:
            volume_sources = {alias: managed_volume_name(namespace, alias) for alias in volume_sources}
        shared_volume_aliases = self._shared_volume_aliases(compose)
        client = self._client()
        if self._build_id is not None:
            info = client.info()
            swarm = info.get("Swarm", {})
            self._node_id = swarm.get("NodeID")
            if not self._node_id:
                raise DockerServiceError("Build isolation requires an identifiable Swarm storage node")
            self._target = f"docker:{info.get('ID') or self._node_id}"
            self._prepare_build_volumes(client, appid, namespace, volume_sources)
        reserved_ports = self._occupied_published_ports(
            client,
            {self._deployment_service_name(appid, namespace, name, definition) for name, definition in services.items()},
        )
        network_name, network_target, network_created = self._ensure_network(client, appid, namespace)

        deployments: list[ServiceDeployment] = []
        created_services: list[ServiceDeployment] = []
        try:
            for compose_name in self._deployment_order(services):
                definition = services[compose_name]
                deployment = self._deploy_one(
                    client,
                    appid,
                    namespace,
                    compose_name,
                    definition,
                    network_target,
                    volume_sources,
                    reserved_ports,
                    shared_volume_aliases,
                )
                if deployment.action == "created":
                    created_services.append(deployment)
                self._wait_for_service_ready(client, deployment.service_name)
                if self._build_id is not None:
                    image = client.images.get(deployment.image)
                    self._record("local_image", deployment.image, native_id=image.id, state=ResourceState.PRESENT)
                deployments.append(deployment)
            if self._build_id is None:
                self._cleanup_stale_services(client, appid, namespace, {item.service_name for item in deployments})
        except Exception:
            # A failed rollout must leave the previous service set intact.  In
            # particular, updated services belong to the previous revision and
            # must not be removed as part of this deployment's rollback.
            if self._tracker is None or self._tracker.owner is not None:
                if self._tracker is not None:
                    self._tracker.guard()
                self._rollback_deployment(
                    client, appid, namespace, network_name, network_target, network_created, created_services
                )
            raise
        return SwarmDeployment(appid=appid, network_name=network_name, services=tuple(deployments))

    # Explicit spelling for integrations that describe their input as Compose.
    deploy_services = deploy
    deploy_service = deploy

    def deploy_one(self, appid: str, service_name: str, service: Mapping[str, Any]) -> ServiceDeployment:
        """Create or update one service definition without a full Compose document."""

        namespace = self._namespace(appid)
        if not isinstance(service, Mapping):
            raise DockerServiceError("Compose service definition is invalid")
        self._validate_compose_features({service_name: service})
        self._validate_service_name(service_name)
        self._validate_service_image(service_name, service)
        compose = {"services": {service_name: service}}
        volume_sources = self._volume_sources(compose, namespace)
        client = self._client()
        reserved_ports = self._occupied_published_ports(
            client, {self._deployment_service_name(appid, namespace, service_name, service)}
        )
        network_name, network_target, network_created = self._ensure_network(client, appid, namespace)
        created_services: list[ServiceDeployment] = []
        try:
            deployment = self._deploy_one(
                client, appid, namespace, service_name, service, network_target, volume_sources, reserved_ports, set()
            )
            if deployment.action == "created":
                created_services.append(deployment)
            self._wait_for_service_ready(client, deployment.service_name)
        except Exception:
            self._rollback_deployment(
                client, appid, namespace, network_name, network_target, network_created, created_services
            )
            raise
        return deployment

    def _wait_for_service_ready(self, client: Any, service_name: str) -> None:
        """Wait for real Docker services to have their desired running tasks.

        Small test doubles used by the unit suite do not expose ``tasks`` and
        are left untouched. The production Docker SDK does, so a successful
        deployment cannot be reported while an image pull, scheduling error,
        or immediate container exit is still pending.
        """

        services_api = getattr(client, "services", None)
        get_service = getattr(services_api, "get", None)
        if not callable(get_service):
            return
        try:
            service = get_service(service_name)
        except Exception as exc:
            if self._is_not_found(exc):
                raise DockerServiceError(f"Unable to inspect Docker service {service_name}: service was not found") from exc
            raise DockerServiceError(
                f"Unable to inspect Docker service {service_name}: {self._safe_error_detail(exc)}"
            ) from exc
        tasks_method = getattr(service, "tasks", None)
        if not callable(tasks_method):
            return

        desired = self._desired_task_count(service)
        if desired == 0:
            return
        deadline = time.monotonic() + self.readiness_timeout_seconds
        last_states: list[str] = []
        while True:
            if self._tracker is not None:
                self._tracker.guard()
            try:
                tasks = tasks_method()
            except Exception as exc:
                raise DockerServiceError(
                    f"Unable to inspect Docker tasks for service {service_name}: {self._safe_error_detail(exc)}"
                ) from exc
            if not isinstance(tasks, Sequence) or isinstance(tasks, (str, bytes)):
                raise DockerServiceError(f"Docker returned invalid tasks for service {service_name}")
            last_states = []
            running = 0
            failed_tasks = []
            in_progress = False
            for task in tasks:
                if not isinstance(task, Mapping):
                    continue
                status = task.get("Status")
                status = status if isinstance(status, Mapping) else {}
                state = str(status.get("State", "unknown"))
                desired_state = str(task.get("DesiredState", "running"))
                last_states.append(f"{desired_state}:{state}")
                if state in {"failed", "rejected"}:
                    task_error = status.get("Err") or status.get("Message")
                    if isinstance(task_error, str) and task_error.strip():
                        failed_tasks.append(self._safe_task_error_detail(service, task_error))
                if desired_state in {"running", "ready"} and state in {
                    "new", "allocated", "pending", "assigned", "accepted", "preparing", "ready", "starting",
                }:
                    in_progress = True
                # During an update Docker can report an old task as running
                # while its DesiredState is shutdown. It must not satisfy the
                # readiness check for the new revision.
                if desired_state in {"running", "ready"} and state == "running":
                    running += 1
            if running >= desired:
                return
            if len(failed_tasks) >= max(2, desired) and not in_progress:
                raise DockerServiceError(
                    f"Docker service {service_name} failed to start: {failed_tasks[-1]}"
                )
            if time.monotonic() >= deadline:
                detail = ", ".join(last_states) if last_states else "no tasks"
                if failed_tasks:
                    detail += f"; last task error: {failed_tasks[-1]}"
                raise DockerServiceError(
                    f"Docker service {service_name} did not reach running state within "
                    f"{self.readiness_timeout_seconds:g}s ({detail})"
                )
            time.sleep(min(self.readiness_poll_interval_seconds, max(0.01, deadline - time.monotonic())))

    @staticmethod
    def _desired_task_count(service: Any) -> int:
        attrs = getattr(service, "attrs", None)
        spec = attrs.get("Spec") if isinstance(attrs, Mapping) else None
        mode = spec.get("Mode") if isinstance(spec, Mapping) else None
        if isinstance(mode, Mapping):
            replicated = mode.get("Replicated")
            if isinstance(replicated, Mapping):
                replicas = replicated.get("Replicas", 1)
                if isinstance(replicas, int) and not isinstance(replicas, bool) and replicas >= 0:
                    return replicas
        return 1

    def deployment_models(self, appid: str, build_id: str, compose: Mapping[str, Any]) -> list[DeploymentService]:
        """Deploy Compose services and return repository-ready domain records."""

        return self.deploy(appid, compose).to_models(build_id)

    @classmethod
    def validate_compose(cls, compose: Any, *, require_images: bool = True) -> None:
        """Validate a Compose artifact before opening a Docker connection."""

        cls._validate_top_level(compose)
        services = cls._compose_services(compose)
        cls._validate_compose_features(services)
        cls._deployment_order(services)
        for name, definition in services.items():
            cls._validate_service_name(name)
            if require_images:
                cls._validate_service_image(name, definition)

    @staticmethod
    def _validate_service_name(name: Any) -> None:
        if not isinstance(name, str) or not _NAME_PATTERN.fullmatch(name):
            raise _compose_validation_error(
                "Compose service name is invalid",
                subcode="INVALID_COMPOSE_CONFIG",
                config_path="services",
            )

    @staticmethod
    def _validate_service_image(name: str, definition: Mapping[str, Any]) -> None:
        image = definition.get("image")
        if not isinstance(image, str) or not image.strip():
            raise _compose_validation_error(
                f"Compose service {name} must define an image",
                subcode="INVALID_COMPOSE_CONFIG",
                service=name,
                config_path=f"services.{name}.image" if _NAME_PATTERN.fullmatch(name) else "services",
            )

    def _client(self) -> Any:
        if self._docker_client is None:
            self._docker_client = self._client_factory(self.base_url)
        return self._docker_client

    @staticmethod
    def _create_client(base_url: str | None) -> Any:
        try:
            import docker
        except ImportError as exc:
            raise DockerServiceError("Docker SDK is required for Swarm deployment") from exc
        if base_url:
            return docker.DockerClient(base_url=base_url)
        return docker.from_env()

    def _ensure_network(self, client: Any, appid: str, namespace: str) -> tuple[str, str, bool]:
        name = self._network_name(namespace)
        created = False
        self._record("network", name)
        try:
            network = client.networks.get(name)
        except Exception as exc:
            if not self._is_not_found(exc):
                raise DockerServiceError(
                    f"Unable to inspect Docker network {name}: {self._safe_error_detail(exc)}"
                ) from exc
            try:
                if self._tracker is not None:
                    self._tracker.guard()
                network = client.networks.create(
                    name,
                    driver="overlay",
                    attachable=self._build_id is None,
                    labels=self._build_labels(appid, namespace),
                )
                created = True
            except Exception as create_exc:
                raise DockerServiceError(
                    f"Unable to create Docker network {name}: {self._safe_error_detail(create_exc)}"
                ) from create_exc
        if not created:
            self._assert_resource_owner(network, appid, namespace, kind="network", name=name)
            self._assert_tracked_identity("network", name, network)
        self._record("network", name, native_id=self._object_id(network), state=ResourceState.PRESENT)
        identifier = self._object_id(network) or name
        return name, identifier, created

    def _rollback_deployment(
        self,
        client: Any,
        appid: str,
        namespace: str,
        network_name: str,
        network_id: str,
        network_created: bool,
        created_services: Sequence[ServiceDeployment],
    ) -> None:
        """Remove only resources created by the failed deployment attempt."""

        services_api = getattr(client, "services", None)
        get_service = getattr(services_api, "get", None)
        all_created_removed = True
        if not callable(get_service):
            all_created_removed = not created_services
        else:
            for deployment in reversed(created_services):
                try:
                    # Docker object IDs, unlike names, cannot be reassigned to
                    # a replacement resource between rollout and rollback.
                    service = get_service(deployment.service_id)
                except Exception as exc:
                    if self._is_not_found(exc):
                        continue
                    all_created_removed = False
                    continue
                if self._object_id(service) != deployment.service_id:
                    all_created_removed = False
                    continue
                try:
                    self._assert_resource_owner(
                        service, appid, namespace, kind="service", name=deployment.service_name
                    )
                except DockerServiceError:
                    all_created_removed = False
                    continue
                remove = getattr(service, "remove", None)
                if not callable(remove):
                    all_created_removed = False
                    continue
                try:
                    remove()
                except Exception:
                    all_created_removed = False

        if not network_created or not all_created_removed:
            return
        if self._network_has_other_services(client, network_name, {item.service_id for item in created_services}):
            return

        networks_api = getattr(client, "networks", None)
        get_network = getattr(networks_api, "get", None)
        if not callable(get_network):
            return
        try:
            network = get_network(network_id)
            if self._object_id(network) != network_id:
                return
            self._assert_resource_owner(network, appid, namespace, kind="network", name=network_name)
            remove = getattr(network, "remove", None)
            if callable(remove):
                remove()
        except Exception:
            # Preserve the original deployment exception.  A cleanup failure
            # should not hide the readiness or service operation that failed.
            return

    def _network_has_other_services(
        self,
        client: Any,
        network_name: str,
        removed_service_ids: set[str],
    ) -> bool:
        """Return whether a service other than this rollout still uses a network."""

        services_api = getattr(client, "services", None)
        list_services = getattr(services_api, "list", None)
        if callable(list_services):
            try:
                existing_services = list_services(filters={"network": network_name})
            except TypeError:
                try:
                    existing_services = list_services()
                except Exception:
                    return True
            except Exception:
                return True
            if not isinstance(existing_services, Sequence) or isinstance(existing_services, (str, bytes)):
                return True
            return any(
                self._object_id(service) not in removed_service_ids
                for service in existing_services
            )

        # Older wrappers may not expose service listing.  Inspecting the
        # network is the conservative fallback: an unknown attachment means
        # it is unsafe to remove the network.
        networks_api = getattr(client, "networks", None)
        get_network = getattr(networks_api, "get", None)
        if not callable(get_network):
            return True
        try:
            network = get_network(network_name)
        except Exception:
            return True
        attrs = getattr(network, "attrs", None)
        if not isinstance(attrs, Mapping):
            return True
        for key in ("Services", "Containers"):
            attachments = attrs.get(key)
            if isinstance(attachments, Mapping) and attachments:
                return True
            if isinstance(attachments, Sequence) and not isinstance(attachments, (str, bytes)) and attachments:
                return True
        return False

    def _cleanup_stale_services(
        self, client: Any, appid: str, namespace: str, desired_names: set[str]
    ) -> None:
        """Remove services from an earlier Compose revision that disappeared.

        Reconciliation happens only after all desired services have been
        created or updated, so a failed rollout does not remove the previous
        working service set.  ``deploy_one`` intentionally skips this pass as
        it represents a partial update.
        """

        services_api = getattr(client, "services", None)
        list_services = getattr(services_api, "list", None)
        if not callable(list_services):
            # Keep small injected test doubles and older SDK wrappers usable;
            # production Docker SDK service collections always provide list().
            return
        try:
            existing_services = list_services(
                filters={"label": f"{_APPID_LABEL}={appid}"}
            )
        except Exception as exc:
            raise DockerServiceError(
                f"Unable to list Docker services for app {appid}: {self._safe_error_detail(exc)}"
            ) from exc
        stale_services: list[tuple[Any, str]] = []
        for service in existing_services:
            name = self._service_name_from_object(service)
            if not name or name in desired_names:
                continue
            # A pre-upgrade uppercase app may have been deployed under a
            # lowercase label. Never infer its owner from that legacy name.
            self._assert_resource_owner(service, appid, namespace, kind="service", name=name)
            stale_services.append((service, name))
        # Validate every candidate before removing any previous-revision
        # service, and refresh by immutable ID immediately before removal.
        get_service = getattr(services_api, "get", None)
        for service, name in stale_services:
            try:
                identifier = self._object_id(service)
                if not identifier:
                    raise DockerServiceError(f"Docker service {name} has no immutable ID; refusing stale cleanup")
                if callable(get_service):
                    service = get_service(identifier)
                    if self._object_id(service) != identifier:
                        raise DockerServiceError(f"Docker service {name} identity changed; refusing stale cleanup")
                    self._assert_resource_owner(service, appid, namespace, kind="service", name=name)
                remove = getattr(service, "remove", None)
                if not callable(remove):
                    raise RuntimeError("service remove operation is unavailable")
                remove()
            except Exception as exc:
                if self._is_not_found(exc):
                    continue
                raise DockerServiceError(
                    f"Unable to remove stale Docker service {name}: {self._safe_error_detail(exc)}"
                ) from exc

    @classmethod
    def _service_name_from_object(cls, service: Any) -> str | None:
        name = getattr(service, "name", None)
        if isinstance(name, str) and name:
            return name
        attrs = getattr(service, "attrs", None)
        if isinstance(attrs, Mapping):
            name = attrs.get("Spec", {}).get("Name") if isinstance(attrs.get("Spec"), Mapping) else None
            if isinstance(name, str) and name:
                return name
            name = attrs.get("Name")
            if isinstance(name, str) and name:
                return name
        if isinstance(service, Mapping):
            for key in ("Name", "name"):
                name = service.get(key)
                if isinstance(name, str) and name:
                    return name
        return None

    @classmethod
    def _validate_unique_deployment_service_names(
        cls, appid: str, namespace: str, services: Mapping[str, Mapping[str, Any]]
    ) -> None:
        """Reject distinct Compose services that resolve to one Swarm name."""

        compose_names_by_docker_name: dict[str, str] = {}
        for compose_name, definition in services.items():
            docker_name = cls._deployment_service_name(appid, namespace, compose_name, definition)
            previous_compose_name = compose_names_by_docker_name.get(docker_name)
            if previous_compose_name is not None:
                raise DockerServiceError(
                    f"Compose services {previous_compose_name} and {compose_name} map to the same "
                    f"Docker service name {docker_name}"
                )
            compose_names_by_docker_name[docker_name] = compose_name

    @classmethod
    def _volume_sources(cls, compose: Mapping[str, Any], namespace: str) -> dict[str, str]:
        """Scope ordinary named volumes, retaining explicit shared names.

        ``external`` and ``name`` are deliberate Compose sharing boundaries.
        Default physical names encode the complete namespace/alias pair so
        hyphenated app IDs and aliases cannot accidentally share a volume.
        App-bound templates declare final physical names explicitly; generic
        template aliases are isolated here just like any other implicit alias.
        """

        raw_volumes = compose.get("volumes")
        sources: dict[str, str] = {}
        implicit_aliases: dict[str, str] = {}
        for alias, definition in raw_volumes.items() if isinstance(raw_volumes, Mapping) else ():
            if not isinstance(alias, str) or not alias:
                continue
            config = definition if isinstance(definition, Mapping) else {}
            configured_name = config.get("name")
            if isinstance(configured_name, str) and configured_name.strip():
                sources[alias] = configured_name.strip()
            elif config.get("external") is True:
                sources[alias] = alias
            else:
                sources[alias] = cls._managed_volume_name(namespace, alias)
                implicit_aliases[alias] = sources[alias]

        # The adapter has historically accepted named mounts without a
        # top-level declaration (including deploy_one). They still require
        # isolation; absolute bind paths retain their explicit semantics.
        services = cls._compose_services(compose)
        for definition in services.values():
            raw_mounts = definition.get("volumes")
            if not isinstance(raw_mounts, Sequence) or isinstance(raw_mounts, (str, bytes)):
                continue
            for mount in raw_mounts:
                source: Any = None
                if isinstance(mount, str):
                    parts = mount.split(":")
                    if len(parts) in {2, 3} and not parts[0].startswith(("/", ".", "~")):
                        source = parts[0]
                elif isinstance(mount, Mapping) and mount.get("type", "volume") == "volume":
                    source = mount.get("source")
                if isinstance(source, str) and source and source not in sources:
                    sources[source] = cls._managed_volume_name(namespace, source)
                    implicit_aliases[source] = sources[source]

        implicit_aliases_by_physical_name: dict[str, str] = {}
        for alias, physical_name in implicit_aliases.items():
            previous_alias = implicit_aliases_by_physical_name.get(physical_name)
            if previous_alias is not None and previous_alias != alias:
                raise DockerServiceError(
                    f"Compose volumes {previous_alias} and {alias} map to the same managed Docker volume "
                    f"name {physical_name}"
                )
            implicit_aliases_by_physical_name[physical_name] = alias
        return sources

    @staticmethod
    def _managed_volume_name(namespace: str, alias: str) -> str:
        try:
            return managed_volume_name(namespace, alias)
        except NamingError as exc:
            raise DockerServiceError("Compose named volume is invalid for managed Docker volume naming") from exc

    @staticmethod
    def _shared_volume_aliases(compose: Mapping[str, Any]) -> set[str]:
        volumes = compose.get("volumes")
        if not isinstance(volumes, Mapping):
            return set()
        return {
            alias
            for alias, definition in volumes.items()
            if isinstance(alias, str)
            and isinstance(definition, Mapping)
            and (definition.get("external") is True or "name" in definition)
        }

    @classmethod
    def _deployment_order(cls, services: Mapping[str, Mapping[str, Any]]) -> list[str]:
        """Return a dependency-first order for Compose service creation.

        Swarm does not implement Compose's ``depends_on`` readiness gate, but
        creating dependencies first gives applications that retry connections
        a deterministic startup order.  Health checks remain attached to the
        service and are used by the application itself; this adapter does not
        block a rollout waiting for a task to become healthy.
        """

        dependencies: dict[str, set[str]] = {}
        for name, definition in services.items():
            raw = definition.get("depends_on")
            svc_path = f"services.{name}.depends_on" if isinstance(name, str) and _NAME_PATTERN.fullmatch(name) else "services"
            if raw is None:
                dependencies[name] = set()
            elif isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
                if not all(isinstance(item, str) and item for item in raw):
                    raise _compose_validation_error(
                        f"Compose service {name} has an invalid dependency name",
                        service=name,
                        config_path=svc_path,
                    )
                dependencies[name] = set(raw)
            elif isinstance(raw, Mapping):
                if not all(isinstance(item, str) and item for item in raw):
                    raise _compose_validation_error(
                        f"Compose service {name} has an invalid dependency name",
                        service=name,
                        config_path=svc_path,
                    )
                dependencies[name] = set(raw)
            else:
                raise _compose_validation_error(
                    f"Compose depends_on for {name} is invalid",
                    service=name,
                    config_path=svc_path,
                )

        ordered: list[str] = []
        remaining = {name: set(items) for name, items in dependencies.items()}
        while remaining:
            ready = sorted(name for name, items in remaining.items() if not items)
            if not ready:
                raise _compose_validation_error("Compose depends_on contains a cycle", config_path="services")
            ordered.extend(ready)
            for name in ready:
                remaining.pop(name)
            for items in remaining.values():
                items.difference_update(ready)
        return ordered

    def _deploy_one(
        self,
        client: Any,
        appid: str,
        namespace: str,
        compose_name: str,
        definition: Mapping[str, Any],
        network_target: str,
        volume_sources: Mapping[str, str],
        reserved_ports: set[tuple[int, str, str]],
        shared_volume_aliases: set[str],
    ) -> ServiceDeployment:
        if not isinstance(compose_name, str) or not _NAME_PATTERN.fullmatch(compose_name):
            raise DockerServiceError("Compose service name is invalid")
        if not isinstance(definition, Mapping):
            raise DockerServiceError("Compose service definition is invalid")
        image = definition.get("image")
        if not isinstance(image, str) or not image.strip():
            raise DockerServiceError("Compose service must define an image")

        name = self._deployment_service_name(appid, namespace, compose_name, definition)
        self._record("service", name, metadata={"compose_service": compose_name})
        self._record("local_image", image)
        ports = self._allocate_ports(
            self._ports(definition.get("ports")),
            reserved_ports,
            service_name=name,
        )
        reserved_ports.update(
            (port.published_port, port.protocol, port.mode)
            for port in ports
            if port.published_port is not None
        )
        kwargs = self._service_kwargs(appid, namespace, compose_name, definition, network_target, ports, volume_sources)
        if self.workspace_host_root is not None and not self.workspace_shared_storage:
            workspace_mount = any(
                isinstance(mount, str) and mount.startswith(f"{self.workspace_host_root}/")
                for mount in kwargs.get("mounts", [])
            )
            if workspace_mount:
                if self.base_url and not self.base_url.startswith("unix://"):
                    raise DockerServiceError("Workspace mounts on a remote Docker engine require configured shared workspace storage")
                try:
                    node_id = client.info().get("Swarm", {}).get("NodeID")
                except Exception as exc:
                    raise DockerServiceError("Unable to determine the workspace storage Swarm node") from exc
                if not node_id:
                    raise DockerServiceError("Workspace storage node is not a Swarm member")
                kwargs["constraints"] = [f"node.id=={node_id}"]

        try:
            existing = client.services.get(name)
        except Exception as exc:
            if not self._is_not_found(exc):
                raise DockerServiceError(
                    f"Unable to inspect Docker service {name}: {self._safe_error_detail(exc)}"
                ) from exc
            existing = None

        if existing is not None:
            self._assert_resource_owner(existing, appid, namespace, kind="service", name=name)
            self._assert_tracked_identity("service", name, existing)
            # Template-generated volume ``name`` values carry final physical
            # names, but do not authorize silently rebinding historical data.
            template_component = self._template_component(appid, namespace, compose_name, definition)
            self._assert_volume_rebinding_safe(
                existing, definition, volume_sources, set() if template_component else shared_volume_aliases, name
            )

        if self._build_id is not None:
            kwargs["constraints"] = [f"node.id=={self._node_id}"]
            if self._tracker is not None:
                self._tracker.guard()

        try:
            if existing is None:
                service = client.services.create(image, name=name, **kwargs)
                action: Literal["created", "updated"] = "created"
            else:
                existing.update(image=image, **kwargs)
                service = existing
                action = "updated"
        except Exception as exc:
            raise DockerServiceError(
                f"Unable to {'create' if existing is None else 'update'} Docker service "
                f"{name}: {self._safe_error_detail(exc)}"
            ) from exc

        service_id = self._object_id(service) or name
        self._record("service", name, native_id=service_id, state=ResourceState.PRESENT, metadata={"compose_service": compose_name})
        endpoint = self._endpoint(name, ports)
        return ServiceDeployment(
            service_id=service_id,
            service_name=name,
            image=image,
            action=action,
            endpoint=endpoint,
            ports=tuple(ports),
        )

    def _service_kwargs(
        self,
        appid: str,
        namespace: str,
        compose_name: str,
        definition: Mapping[str, Any],
        network_target: str,
        ports: list[PublishedPort],
        volume_sources: Mapping[str, str],
    ) -> dict[str, Any]:
        labels = self._labels(appid, compose_name, definition.get("labels"), namespace=namespace)
        labels.update(self._build_labels(appid, namespace, compose_name))
        kwargs: dict[str, Any] = {
            "env": self._environment(definition.get("environment")),
            "labels": labels,
            # Keep Compose service discovery names inside the app-scoped
            # network. Docker Swarm uses the namespaced service name as its
            # object name, so without this alias values such as
            # ``postgres://planka-db/...`` cannot resolve at runtime.
            "networks": [{"Target": network_target, "Aliases": [compose_name]}],
        }
        if self._build_id is not None:
            kwargs["container_labels"] = dict(labels)
        command = definition.get("command")
        if command is not None:
            kwargs["command"] = self._command(command)
        working_dir = definition.get("working_dir")
        if working_dir is not None:
            if not isinstance(working_dir, str) or not working_dir.startswith("/"):
                raise DockerServiceError("Compose working directory is invalid")
            kwargs["workdir"] = working_dir
        mounts = self._mounts(definition.get("volumes"), volume_sources)
        shm_size = definition.get("shm_size")
        if shm_size is not None:
            mounts.append(self._shm_mount(shm_size))
        if mounts:
            kwargs["mounts"] = mounts
        endpoint_spec = self._endpoint_spec(ports)
        if endpoint_spec is not None:
            kwargs["endpoint_spec"] = endpoint_spec
        mode = self._mode(definition.get("deploy"))
        if mode is not None:
            kwargs["mode"] = mode
        restart_policy = self._restart_policy(definition.get("restart"), definition.get("deploy"))
        if restart_policy is not None:
            kwargs["restart_policy"] = restart_policy
        resources = self._resources(definition.get("deploy"))
        if resources is not None:
            kwargs["resources"] = resources
        healthcheck = self._healthcheck(definition.get("healthcheck"))
        if healthcheck is not None:
            kwargs["healthcheck"] = healthcheck
        return kwargs

    def _occupied_published_ports(
        self,
        client: Any,
        ignored_service_names: set[str] | None = None,
    ) -> set[tuple[int, str, str]]:
        """Read published Swarm ports, ignoring services being reconciled."""

        services_api = getattr(client, "services", None)
        list_services = getattr(services_api, "list", None)
        if not callable(list_services):
            return set()
        try:
            services = list_services()
        except Exception as exc:
            raise DockerServiceError(f"Unable to inspect existing Docker service ports: {self._safe_error_detail(exc)}") from exc
        occupied: set[tuple[int, str, str]] = set()
        ignored_service_ids = set()
        ignored_service_names = ignored_service_names or set()
        for service in services if isinstance(services, Sequence) and not isinstance(services, (str, bytes)) else ():
            name = self._service_name_from_object(service)
            if name in ignored_service_names:
                ignored_service_ids.add(self._object_id(service))
                continue
            attrs = getattr(service, "attrs", None)
            if not isinstance(attrs, Mapping) and isinstance(service, Mapping):
                attrs = service
            endpoint = attrs.get("Endpoint") if isinstance(attrs, Mapping) else None
            raw_ports = endpoint.get("Ports") if isinstance(endpoint, Mapping) else None
            if not isinstance(raw_ports, Sequence) or isinstance(raw_ports, (str, bytes)):
                continue
            for raw in raw_ports:
                if not isinstance(raw, Mapping) or raw.get("PublishedPort") is None:
                    continue
                try:
                    published = self._port_number(raw.get("PublishedPort"))
                except DockerServiceError:
                    continue
                protocol = raw.get("Protocol", "tcp")
                mode = raw.get("PublishMode", "ingress")
                if isinstance(protocol, str) and isinstance(mode, str):
                    occupied.update({(published, protocol, "ingress"), (published, protocol, "host")} if self._build_id is not None else {(published, protocol, mode)})
        if self._build_id is not None:
            try:
                for container in client.containers.list(all=True):
                    owner = container.attrs.get("Config", {}).get("Labels", {}).get("com.docker.swarm.service.id")
                    if owner and owner in ignored_service_ids:
                        continue
                    ports = self._container_bound_ports(container)
                    for published, protocol in ports:
                        occupied.update({(published, protocol, "ingress"), (published, protocol, "host")})
            except Exception as exc:
                raise DockerServiceError("Unable to inspect Docker container port bindings") from exc
        return occupied

    @staticmethod
    def _container_bound_ports(container: Any) -> set[tuple[int, str]]:
        result = set()
        attrs = container.attrs
        bindings = [attrs.get("HostConfig", {}).get("PortBindings") or {}, attrs.get("NetworkSettings", {}).get("Ports") or {}]
        for mapping in bindings:
            for target, addresses in mapping.items():
                protocol = target.rsplit("/", 1)[-1]
                for address in addresses or []:
                    try:
                        number = int(address.get("HostPort", ""))
                    except (TypeError, ValueError):
                        continue
                    if 1 <= number <= 65535:
                        result.add((number, protocol))
        return result

    def _allocate_ports(
        self,
        ports: list[PublishedPort],
        occupied: set[tuple[int, str, str]],
        *,
        service_name: str,
    ) -> list[PublishedPort]:
        """Preserve free requests and allocate conflicting/dynamic ports."""

        allocated: list[PublishedPort] = []
        for port_index, port in enumerate(ports):
            requested = port.published_port
            key = (requested, port.protocol, port.mode) if requested is not None else None
            allocation_owner = f"{service_name}:{port_index}:{port.target_port}:{port.mode}"
            if self._tracker is not None:
                previous = [item for item in self._tracker.repository.list_build_ports(self._build_id)
                            if item["target"] == self._target and item["protocol"] == port.protocol and item["service_name"] == allocation_owner]
                if previous:
                    requested = previous[0]["port"]
                    key = (requested, port.protocol, port.mode)
            if key is not None and key not in occupied and self._reserve_port(requested, port.protocol, allocation_owner):
                chosen = requested
            else:
                chosen = None
                for candidate in range(self.published_port_range_start, self.published_port_range_end + 1):
                    candidate_key = (candidate, port.protocol, port.mode)
                    if candidate_key not in occupied and self._reserve_port(candidate, port.protocol, allocation_owner):
                        chosen = candidate
                        break
                if chosen is None:
                    raise DockerServiceError(
                        f"No available published port for Docker service {service_name} "
                        f"in range {self.published_port_range_start}-{self.published_port_range_end}"
                    )
            allocated_port = PublishedPort(
                target_port=port.target_port,
                published_port=chosen,
                protocol=port.protocol,
                mode=port.mode,
            )
            allocated.append(allocated_port)
            occupied.add((chosen, port.protocol, port.mode))
            self._record("port", f"{chosen}/{port.protocol}", state=ResourceState.PRESENT,
                         metadata={"port": chosen, "protocol": port.protocol, "service_name": service_name})
        return allocated

    def _reserve_port(self, port: int, protocol: str, service_name: str) -> bool:
        if self._tracker is None or self._build_id is None:
            return True
        self._tracker.guard()
        return self._tracker.repository.reserve_port(self._target, protocol, port, self._build_id, service_name)

    @classmethod
    def _validate_compose_features(cls, services: Mapping[str, Mapping[str, Any]]) -> None:
        """Reject Compose inputs whose values cannot be represented safely.

        Compose ``env_file`` entries are paths resolved by Compose itself.  A
        Jenkins artifact has no filesystem context for those paths, so
        silently dropping them would create a service with incomplete
        credentials and connection settings.  Reject the whole document
        before creating the application network or any service.
        """

        for name, definition in services.items():
            # Run all pure input conversions before deploy() creates the
            # application network. This keeps malformed artifacts atomic:
            # validation errors must not leave infrastructure behind.
            try:
                cls._environment(definition.get("environment"))
            except DockerServiceError as exc:
                raise _wrap_compose_error(exc, service=name, field="environment") from exc
            try:
                cls._labels("validation", name, definition.get("labels"))
            except DockerServiceError as exc:
                raise _wrap_compose_error(exc, service=name, field="labels") from exc
            try:
                cls._ports(definition.get("ports"))
            except DockerServiceError as exc:
                raise _wrap_compose_error(exc, service=name, field="ports") from exc
            command = definition.get("command")
            if command is not None:
                try:
                    cls._command(command)
                except DockerServiceError as exc:
                    raise _wrap_compose_error(exc, service=name, field="command") from exc
            working_dir = definition.get("working_dir")
            if working_dir is not None and (not isinstance(working_dir, str) or not working_dir.startswith("/")):
                raise _compose_validation_error(
                    "Compose working directory is invalid",
                    service=name,
                    config_path=f"services.{name}.working_dir" if _NAME_PATTERN.fullmatch(name) else "working_dir",
                )
            try:
                cls._mounts(definition.get("volumes"))
            except DockerServiceError as exc:
                default_subcode = (
                    "UNSUPPORTED_COMPOSE_FIELD"
                    if "relative bind volume paths are not supported" in str(exc)
                    else "INVALID_COMPOSE_CONFIG"
                )
                raise _wrap_compose_error(exc, service=name, field="volumes", default_subcode=default_subcode) from exc
            if definition.get("shm_size") is not None:
                try:
                    cls._shm_mount(definition["shm_size"])
                except DockerServiceError as exc:
                    raise _wrap_compose_error(exc, service=name, field="shm_size") from exc
            try:
                cls._healthcheck(definition.get("healthcheck"))
            except DockerServiceError as exc:
                default_subcode = (
                    "UNSUPPORTED_COMPOSE_FIELD" if "unsupported fields" in str(exc) else "INVALID_COMPOSE_CONFIG"
                )
                raise _wrap_compose_error(exc, service=name, field="healthcheck", default_subcode=default_subcode) from exc
            try:
                cls._mode(definition.get("deploy"))
            except DockerServiceError as exc:
                raise _wrap_compose_error(exc, service=name, field="deploy") from exc
            try:
                cls._restart_policy(definition.get("restart"), definition.get("deploy"))
            except DockerServiceError as exc:
                field_name = "restart" if definition.get("restart") is not None and not (
                    isinstance(definition.get("deploy"), Mapping) and definition["deploy"].get("restart_policy") is not None
                ) else "deploy"
                raise _wrap_compose_error(exc, service=name, field=field_name) from exc
            try:
                cls._resources(definition.get("deploy"))
            except DockerServiceError as exc:
                default_subcode = (
                    "UNSUPPORTED_COMPOSE_FIELD" if "unsupported fields" in str(exc) else "INVALID_COMPOSE_CONFIG"
                )
                raise _wrap_compose_error(exc, service=name, field="deploy", default_subcode=default_subcode) from exc
            if "env_file" in definition:
                raise _compose_validation_error(
                    f"Compose service {name} uses env_file; resolve it into environment before deployment",
                    subcode="UNSUPPORTED_COMPOSE_FIELD",
                    service=name,
                    config_path=f"services.{name}.env_file" if _NAME_PATTERN.fullmatch(name) else "env_file",
                    compose_fields=["env_file"],
                )
            rejected = sorted(
                key
                for key in definition
                if key in cls._rejected_service_fields() or (key not in _SUPPORTED_SERVICE_FIELDS and not key.startswith("x-"))
            )
            if rejected:
                raise _compose_validation_error(
                    f"Compose service {name} uses unsupported fields: {', '.join(rejected)}",
                    subcode="UNSUPPORTED_COMPOSE_FIELD",
                    service=name,
                    config_path=f"services.{name}" if _NAME_PATTERN.fullmatch(name) else "services",
                    compose_fields=rejected,
                )
            deploy = definition.get("deploy")
            if deploy is not None:
                if not isinstance(deploy, Mapping):
                    raise _compose_validation_error(
                        f"Compose deploy settings for {name} are invalid",
                        service=name,
                        config_path=f"services.{name}.deploy" if _NAME_PATTERN.fullmatch(name) else "deploy",
                    )
                unsupported_deploy = sorted(set(deploy) - (_SUPPORTED_DEPLOY_FIELDS | {"resources"}))
                if unsupported_deploy:
                    raise _compose_validation_error(
                        f"Compose deploy settings for {name} use unsupported fields: {', '.join(unsupported_deploy)}",
                        subcode="UNSUPPORTED_COMPOSE_FIELD",
                        service=name,
                        config_path=f"services.{name}.deploy" if _NAME_PATTERN.fullmatch(name) else "deploy",
                        compose_fields=unsupported_deploy,
                    )
                restart_policy = deploy.get("restart_policy")
                if isinstance(restart_policy, Mapping):
                    unsupported_policy = sorted(set(restart_policy) - {"condition"})
                    if unsupported_policy:
                        raise _compose_validation_error(
                            f"Compose restart policy for {name} uses unsupported fields: {', '.join(unsupported_policy)}",
                            subcode="UNSUPPORTED_COMPOSE_FIELD",
                            service=name,
                            config_path=f"services.{name}.deploy" if _NAME_PATTERN.fullmatch(name) else "deploy",
                            compose_fields=unsupported_policy,
                        )
                resources = deploy.get("resources")
                if resources is not None:
                    try:
                        cls._validate_resources(name, resources)
                    except DockerServiceError as exc:
                        default_subcode = (
                            "UNSUPPORTED_COMPOSE_FIELD" if "unsupported fields" in str(exc) else "INVALID_COMPOSE_CONFIG"
                        )
                        raise _wrap_compose_error(exc, service=name, field="deploy", default_subcode=default_subcode) from exc

            depends_on = definition.get("depends_on")
            if depends_on is not None:
                dep_path = f"services.{name}.depends_on" if _NAME_PATTERN.fullmatch(name) else "depends_on"
                if isinstance(depends_on, Sequence) and not isinstance(depends_on, (str, bytes)):
                    if not all(isinstance(item, str) and item for item in depends_on):
                        raise _compose_validation_error(
                            f"Compose service {name} has an invalid dependency name",
                            service=name,
                            config_path=dep_path,
                        )
                    dependencies = {item: {} for item in depends_on}
                elif isinstance(depends_on, Mapping):
                    dependencies = depends_on
                else:
                    raise _compose_validation_error(
                        f"Compose depends_on for {name} is invalid",
                        service=name,
                        config_path=dep_path,
                    )
                for dependency, config in dependencies.items():
                    if not isinstance(dependency, str) or not dependency:
                        raise _compose_validation_error(
                            f"Compose service {name} has an invalid dependency name",
                            service=name,
                            config_path=dep_path,
                        )
                    if dependency not in services:
                        raise _compose_validation_error(
                            f"Compose service {name} depends on unknown service {dependency}",
                            service=name,
                            config_path=dep_path,
                        )
                    if config in (None, {}):
                        continue
                    if not isinstance(config, Mapping):
                        raise _compose_validation_error(
                            f"Compose dependency {name}->{dependency} is invalid",
                            service=name,
                            config_path=dep_path,
                        )
                    unsupported_config = sorted(set(config) - {"condition"})
                    if unsupported_config:
                        raise _compose_validation_error(
                            f"Compose dependency {name}->{dependency} uses unsupported fields: {', '.join(unsupported_config)}",
                            subcode="UNSUPPORTED_COMPOSE_FIELD",
                            service=name,
                            config_path=dep_path,
                            compose_fields=unsupported_config,
                        )
                    condition = config.get("condition", "service_started")
                    if condition not in _DEPENDENCY_CONDITIONS:
                        raise _compose_validation_error(
                            f"Compose dependency {name}->{dependency} uses unsupported condition {condition}",
                            subcode="UNSUPPORTED_COMPOSE_FIELD",
                            service=name,
                            config_path=dep_path,
                        )
                    if condition == "service_healthy" and not services[dependency].get("healthcheck"):
                        raise _compose_validation_error(
                            f"Compose dependency {name}->{dependency} requires service_healthy but has no healthcheck",
                            service=name,
                            config_path=dep_path,
                        )

    @staticmethod
    def _rejected_service_fields() -> set[str]:
        # Keep this as a method so downstream integrations can subclass the
        # adapter and explicitly opt into a field after adding a safe mapping.
        return _REJECTED_SERVICE_FIELDS

    @classmethod
    def _validate_resources(cls, service_name: str, raw: Any) -> None:
        if not isinstance(raw, Mapping):
            raise DockerServiceError(f"Compose resources for {service_name} are invalid")
        unsupported = sorted(set(raw) - {"limits", "reservations"})
        if unsupported:
            raise DockerServiceError(
                f"Compose resources for {service_name} use unsupported fields: {', '.join(unsupported)}"
            )
        for section in ("limits", "reservations"):
            values = raw.get(section)
            if values is None:
                continue
            if not isinstance(values, Mapping):
                raise DockerServiceError(f"Compose {section} resources for {service_name} are invalid")
            unsupported_values = sorted(set(values) - {"cpus", "memory"})
            if unsupported_values:
                raise DockerServiceError(
                    f"Compose {section} resources for {service_name} use unsupported fields: {', '.join(unsupported_values)}"
                )
            for key, value in values.items():
                if key == "cpus":
                    cls._cpu_nano(value)
                else:
                    cls._memory_bytes(value)

    @classmethod
    def _resources(cls, raw_deploy: Any) -> dict[str, Any] | None:
        if not isinstance(raw_deploy, Mapping) or raw_deploy.get("resources") is None:
            return None
        raw = raw_deploy["resources"]
        cls._validate_resources("service", raw)
        result: dict[str, Any] = {}
        for source, target in (("limits", "Limits"), ("reservations", "Reservations")):
            values = raw.get(source)
            if not values:
                continue
            mapped: dict[str, int] = {}
            if "cpus" in values:
                mapped["NanoCPUs"] = cls._cpu_nano(values["cpus"])
            if "memory" in values:
                mapped["MemoryBytes"] = cls._memory_bytes(values["memory"])
            if mapped:
                result[target] = mapped
        return result or None

    @staticmethod
    def _cpu_nano(raw: Any) -> int:
        if isinstance(raw, bool):
            raise DockerServiceError("Compose CPU resource is invalid")
        try:
            value = Decimal(str(raw))
            nanos = int(value * Decimal(1_000_000_000))
        except (InvalidOperation, TypeError, ValueError):
            raise DockerServiceError("Compose CPU resource is invalid") from None
        if value <= 0 or nanos <= 0:
            raise DockerServiceError("Compose CPU resource is invalid")
        return nanos

    @staticmethod
    def _memory_bytes(raw: Any) -> int:
        if isinstance(raw, bool):
            raise DockerServiceError("Compose memory resource is invalid")
        try:
            from docker.utils import parse_bytes

            value = parse_bytes(raw) if isinstance(raw, str) else int(raw)
        except (ImportError, TypeError, ValueError):
            raise DockerServiceError("Compose memory resource is invalid") from None
        if value <= 0:
            raise DockerServiceError("Compose memory resource is invalid")
        return value

    @staticmethod
    def _compose_services(compose: Mapping[str, Any]) -> Mapping[str, Mapping[str, Any]]:
        if not isinstance(compose, Mapping):
            raise _compose_validation_error("Compose document must be a mapping", config_path="compose")
        services = compose.get("services")
        if not isinstance(services, Mapping) or not services:
            raise _compose_validation_error("Compose document must contain services", config_path="services")
        if not all(isinstance(name, str) and isinstance(value, Mapping) for name, value in services.items()):
            raise _compose_validation_error("Compose services must be named mappings", config_path="services")
        return services

    @staticmethod
    def _validate_top_level(compose: Any) -> None:
        if not isinstance(compose, Mapping):
            raise _compose_validation_error("Compose document must be a mapping", config_path="compose")
        unsupported = sorted(
            key for key in compose if key not in _SUPPORTED_TOP_LEVEL_FIELDS and not str(key).startswith("x-")
        )
        if unsupported:
            raise _compose_validation_error(
                f"Compose document uses unsupported top-level fields: {', '.join(map(str, unsupported))}",
                subcode="UNSUPPORTED_COMPOSE_FIELD",
                config_path="compose",
                compose_fields=[str(item) for item in unsupported],
            )
        volumes = compose.get("volumes")
        if volumes is None:
            return
        if not isinstance(volumes, Mapping):
            raise _compose_validation_error("Compose top-level volumes must be a mapping", config_path="volumes")
        for name, definition in volumes.items():
            if not isinstance(name, str) or not name:
                raise _compose_validation_error("Compose volume name is invalid", config_path="volumes")
            vol_path = f"volumes.{name}" if _NAME_PATTERN.fullmatch(name) else "volumes"
            if definition in (None, {}):
                continue
            if not isinstance(definition, Mapping):
                raise _compose_validation_error(f"Compose volume {name} is invalid", config_path=vol_path)
            unsupported_volume = sorted(set(definition) - {"name", "external"})
            if unsupported_volume:
                raise _compose_validation_error(
                    f"Compose volume {name} uses unsupported fields: {', '.join(unsupported_volume)}",
                    subcode="UNSUPPORTED_COMPOSE_FIELD",
                    config_path=vol_path,
                    compose_fields=unsupported_volume,
                )
            if "name" in definition and (not isinstance(definition["name"], str) or not definition["name"].strip()):
                raise _compose_validation_error(f"Compose volume {name} has an invalid name", config_path=vol_path)
            if "external" in definition and not isinstance(definition["external"], bool):
                raise _compose_validation_error(f"Compose volume {name} has an invalid external flag", config_path=vol_path)

    @staticmethod
    def _namespace(appid: str) -> str:
        try:
            return external_namespace(appid)
        except (TypeError, ValueError) as exc:
            raise DockerServiceError("Application ID is invalid for Docker service deployment") from exc

    def _network_name(self, namespace: str) -> str:
        raw = f"{self.network_name}-{namespace}"
        if len(raw) <= _MAX_DOCKER_NAME_LENGTH:
            return raw
        if namespace.startswith("appid-v1-"):
            return bounded_resource_name(raw, max_length=_MAX_DOCKER_NAME_LENGTH)
        # Keep the historical long canonical name shape (base + namespace
        # prefix + hash) while ensuring the complete hash remains present.
        digest = sha256(namespace.encode("utf-8")).hexdigest()[:10]
        prefix_budget = _MAX_DOCKER_NAME_LENGTH - len(self.network_name) - len(digest) - 2
        if prefix_budget > 0:
            return f"{self.network_name}-{namespace[:prefix_budget]}-{digest}"
        return bounded_resource_name(raw, max_length=_MAX_DOCKER_NAME_LENGTH)

    @staticmethod
    def _service_name(namespace: str, compose_name: str) -> str:
        prefix = f"{namespace}-"
        raw = compose_name if compose_name.lower().startswith(prefix.lower()) else f"{prefix}{compose_name}"
        if len(raw) <= _MAX_DOCKER_NAME_LENGTH:
            return raw
        if namespace.startswith("appid-v1-"):
            return bounded_resource_name(raw, max_length=_MAX_DOCKER_NAME_LENGTH)
        # Preserve the previous service shortening contract for existing
        # canonical apps; unlike the old final slice this keeps the digest
        # complete even when the compose name is unusually long.
        digest = sha256(f"{namespace}:{compose_name}".encode("utf-8")).hexdigest()[:10]
        suffix = f"-{digest}-{compose_name}"
        prefix_budget = _MAX_DOCKER_NAME_LENGTH - len(suffix)
        if prefix_budget > 0:
            return f"{namespace[:prefix_budget]}{suffix}"
        compose_budget = max(1, _MAX_DOCKER_NAME_LENGTH - len(digest) - 2)
        return f"{digest}-{compose_name[:compose_budget]}"[:_MAX_DOCKER_NAME_LENGTH]

    @classmethod
    def _deployment_service_name(
        cls, appid: str, namespace: str, compose_name: str, definition: Mapping[str, Any]
    ) -> str:
        component = cls._template_component(appid, namespace, compose_name, definition)
        if component is None:
            return cls._service_name(namespace, compose_name)
        if namespace.startswith("appid-v1-"):
            # Recomputed from the full namespace, not guessed from a truncated
            # string prefix. Encoded names have no pre-upgrade resources.
            return compose_name
        # Canonical template names may now be bounded in the artifact. Rebuild
        # their previous raw Compose key so existing long Swarm names survive.
        return cls._service_name(namespace, f"{namespace}-{component}")

    @staticmethod
    def _template_component(
        appid: str, namespace: str, compose_name: str, definition: Mapping[str, Any]
    ) -> str | None:
        labels = definition.get("labels")
        if not isinstance(labels, Mapping):
            return None
        component = labels.get("io.docker-jenkins-orchestrator.component")
        if (
            labels.get(_APPID_LABEL) != appid
            or labels.get(_NAMESPACE_LABEL) != namespace
            or not isinstance(component, str)
            or _NAME_PATTERN.fullmatch(component) is None
        ):
            return None
        expected = bounded_resource_name(namespace, component)
        return component if compose_name == expected else None

    @classmethod
    def _labels(
        cls, appid: str, compose_name: str, raw: Any, *, namespace: str | None = None
    ) -> dict[str, str]:
        if raw is not None and not isinstance(raw, Mapping):
            raise DockerServiceError("Compose labels must be a mapping")
        labels: dict[str, str] = {}
        for key, value in raw.items() if isinstance(raw, Mapping) else ():
            if not isinstance(key, str) or not key or value is None:
                raise DockerServiceError("Compose labels are invalid")
            labels[key] = str(value).lower() if isinstance(value, bool) else str(value)
        # Managed ownership and service-discovery labels always take
        # precedence over user-supplied labels, including rendered templates.
        labels.update(
            {
                _APPID_LABEL: appid,
                _NAMESPACE_LABEL: namespace if namespace is not None else cls._namespace(appid),
                _COMPOSE_SERVICE_LABEL: compose_name,
            }
        )
        return labels

    @staticmethod
    def _resource_labels(resource: Any) -> Mapping[str, Any]:
        attrs = getattr(resource, "attrs", None)
        if not isinstance(attrs, Mapping) and isinstance(resource, Mapping):
            attrs = resource
        if not isinstance(attrs, Mapping):
            return {}
        spec = attrs.get("Spec")
        labels = spec.get("Labels") if isinstance(spec, Mapping) else attrs.get("Labels")
        return labels if isinstance(labels, Mapping) else {}

    @classmethod
    def _assert_resource_owner(
        cls, resource: Any, appid: str, namespace: str, *, kind: str, name: str
    ) -> None:
        labels = cls._resource_labels(resource)
        if namespace.startswith("build-v1-"):
            try:
                matching = build_namespace(appid, labels.get(_BUILD_LABEL)) == namespace
            except NamingError:
                matching = False
            if not matching or labels.get(_MANAGED_LABEL) != "true":
                raise DockerServiceError("Build resource ownership could not be verified")
        recorded_namespace = labels.get(_NAMESPACE_LABEL)
        # The old adapter lowercased appid before persisting ownership labels:
        # a legacy "foo" label could therefore belong to either Foo or foo.
        # Neither a canonical name nor that label alone proves the raw owner.
        # Require both labels for every resource, including canonical apps.
        if labels.get(_APPID_LABEL) == appid and recorded_namespace == namespace:
            return
        raise DockerServiceError(
            f"Docker {kind} {name} ownership could not be verified for app {appid}; "
            "refusing to reuse or remove it. Verify the original owner and migrate legacy resources explicitly"
        )

    @classmethod
    def _assert_volume_rebinding_safe(
        cls,
        service: Any,
        definition: Mapping[str, Any],
        volume_sources: Mapping[str, str],
        shared_aliases: set[str],
        service_name: str,
    ) -> None:
        """Never silently switch an existing unscoped volume to an empty one."""

        attrs = getattr(service, "attrs", None)
        spec = attrs.get("Spec") if isinstance(attrs, Mapping) else None
        task = spec.get("TaskTemplate") if isinstance(spec, Mapping) else None
        container = task.get("ContainerSpec") if isinstance(task, Mapping) else None
        existing_mounts = container.get("Mounts", []) if isinstance(container, Mapping) else None
        desired_raw = definition.get("volumes")
        desired_named = False
        if isinstance(desired_raw, Sequence) and not isinstance(desired_raw, (str, bytes)):
            for mount in desired_raw:
                if isinstance(mount, str):
                    parts = mount.split(":")
                    desired_named = desired_named or (
                        len(parts) in {2, 3}
                        and not parts[0].startswith(("/", ".", "~"))
                        and parts[0] in volume_sources
                        and parts[0] not in shared_aliases
                    )
                elif isinstance(mount, Mapping):
                    desired_named = desired_named or (
                        mount.get("type", "volume") == "volume"
                        and isinstance(mount.get("source"), str)
                        and mount.get("source") in volume_sources
                        and mount.get("source") not in shared_aliases
                    )
        if desired_named and (
            not isinstance(existing_mounts, Sequence) or isinstance(existing_mounts, (str, bytes))
        ):
            raise DockerServiceError(
                f"Docker service {service_name} volume ownership could not be inspected; "
                "refusing to rebind historical data automatically"
            )
        if not isinstance(existing_mounts, Sequence) or isinstance(existing_mounts, (str, bytes)):
            return
        existing_sources = {
            mount.get("Target"): mount.get("Source")
            for mount in existing_mounts
            if isinstance(mount, Mapping) and mount.get("Type") == "volume"
        }
        original_mounts = cls._mounts(definition.get("volumes"))
        desired_mounts = cls._mounts(definition.get("volumes"), volume_sources)
        for original, desired in zip(original_mounts, desired_mounts):
            original_source = original.split(":", 1)[0]
            if original_source in shared_aliases or original_source not in volume_sources:
                continue
            desired_source, target = desired.split(":")[:2]
            existing_source = existing_sources.get(target)
            if existing_source is not None and existing_source != desired_source:
                raise DockerServiceError(
                    f"Docker service {service_name} uses an existing differently named volume at {target}; "
                    "refusing to rebind historical data automatically. Preserve it with an explicit Compose "
                    "volume name/external declaration or migrate the data explicitly"
                )

    @staticmethod
    def _environment(raw: Any) -> list[str]:
        if raw is None:
            return []
        if isinstance(raw, Mapping):
            if not all(isinstance(key, str) and _ENV_KEY_PATTERN.fullmatch(key) for key in raw):
                raise DockerServiceError("Compose service environment is invalid")
            environment: list[str] = []
            for key in sorted(raw):
                value = raw[key]
                if value is None:
                    raise DockerServiceError("Compose service environment is invalid")
                text = str(value).lower() if isinstance(value, bool) else str(value)
                environment.append(f"{key}={text}")
            return environment
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
            environment = []
            for item in raw:
                if not isinstance(item, str) or "=" not in item:
                    raise DockerServiceError("Compose service environment is invalid")
                key, _ = item.split("=", 1)
                if not _ENV_KEY_PATTERN.fullmatch(key):
                    raise DockerServiceError("Compose service environment is invalid")
                environment.append(item)
            return environment
        raise DockerServiceError("Compose service environment is invalid")

    @staticmethod
    def _command(raw: Any) -> str | list[str]:
        if isinstance(raw, str):
            return raw
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)) and all(isinstance(item, str) for item in raw):
            return list(raw)
        raise DockerServiceError("Compose service command is invalid")

    @classmethod
    def _ports(cls, raw: Any) -> list[PublishedPort]:
        if raw is None:
            return []
        if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
            raise DockerServiceError("Compose service ports must be a list")
        ports: list[PublishedPort] = []
        for item in raw:
            if isinstance(item, str):
                ports.append(cls._short_port(item))
            elif isinstance(item, Mapping):
                ports.append(cls._long_port(item))
            else:
                raise DockerServiceError("Compose service port is invalid")
        return ports

    @classmethod
    def _short_port(cls, raw: str) -> PublishedPort:
        value = raw.strip()
        if not value:
            raise DockerServiceError("Compose service port is invalid")
        protocol = "tcp"
        if "/" in value:
            value, protocol = value.rsplit("/", 1)
        if protocol not in _PORT_PROTOCOLS:
            raise DockerServiceError("Compose service port protocol is invalid")
        parts = value.split(":")
        # Swarm endpoint specifications do not support per-service host
        # IP bindings, and port ranges require one service per binding.
        if len(parts) not in {1, 2} or any(re.fullmatch(r"\d+-\d+", part) for part in parts):
            message = "Compose host-IP and port-range bindings are not supported for Swarm services"
            raw_detail = f"{message} ({value})" if _SAFE_PORT_EXCERPT_RE.fullmatch(value) else message
            raise _compose_validation_error(
                message,
                subcode="UNSUPPORTED_PORT_BINDING",
                config_path="ports",
                raw_detail=raw_detail,
            )
        if len(parts) == 1:
            target, published = cls._port_number(parts[0]), None
        else:
            published, target = cls._port_number(parts[0]), cls._port_number(parts[1])
        return PublishedPort(target_port=target, published_port=published, protocol=protocol)

    @classmethod
    def _long_port(cls, raw: Mapping[str, Any]) -> PublishedPort:
        target = cls._port_number(raw.get("target"))
        published_value = raw.get("published")
        published = None if published_value is None else cls._port_number(published_value)
        protocol = raw.get("protocol", "tcp")
        mode = raw.get("mode", "ingress")
        if not isinstance(protocol, str) or not isinstance(mode, str) or protocol not in _PORT_PROTOCOLS or mode not in {
            "ingress",
            "host",
        }:
            raise DockerServiceError("Compose service port is invalid")
        if raw.get("host_ip") not in (None, ""):
            raise _compose_validation_error(
                "Compose host-IP bindings are not supported for Swarm services",
                subcode="UNSUPPORTED_PORT_BINDING",
                config_path="ports",
            )
        return PublishedPort(target_port=target, published_port=published, protocol=protocol, mode=mode)

    @staticmethod
    def _port_number(value: Any) -> int:
        if isinstance(value, bool):
            raise DockerServiceError("Compose service port is invalid")
        try:
            number = int(value)
        except (TypeError, ValueError) as exc:
            raise DockerServiceError("Compose service port is invalid") from exc
        if not 1 <= number <= 65535:
            raise DockerServiceError("Compose service port is invalid")
        return number

    @staticmethod
    def _endpoint_spec(ports: list[PublishedPort]) -> dict[str, Any] | None:
        if not ports:
            return None
        return {"Mode": "vip", "Ports": [port.endpoint_spec() for port in ports]}

    @staticmethod
    def _endpoint(service_name: str, ports: list[PublishedPort]) -> str | None:
        for port in ports:
            if port.published_port is not None:
                return f"{service_name}:{port.published_port}"
        return None

    @staticmethod
    def _mounts(raw: Any, volume_sources: Mapping[str, str] | None = None) -> list[str]:
        if raw is None:
            return []
        if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
            raise DockerServiceError("Compose service volumes must be a list")
        mounts: list[str] = []
        volume_sources = volume_sources or {}
        for item in raw:
            if isinstance(item, str) and item:
                parts = item.split(":")
                if len(parts) in {2, 3} and not parts[0].startswith("/") and parts[0] in volume_sources:
                    parts[0] = volume_sources[parts[0]]
                    item = ":".join(parts)
                elif len(parts) in {2, 3} and parts[0].startswith((".", "~")):
                    raise DockerServiceError("Compose relative bind volume paths are not supported for Swarm services")
                mounts.append(item)
                continue
            if not isinstance(item, Mapping):
                raise DockerServiceError("Compose service volume is invalid")
            source, target = item.get("source"), item.get("target")
            if not isinstance(source, str) or not source or not isinstance(target, str) or not target.startswith("/"):
                raise DockerServiceError("Compose service volume is invalid")
            mount_type = item.get("type", "volume")
            if mount_type not in {"volume", "bind"}:
                raise DockerServiceError("Compose service volume type is invalid")
            if mount_type == "bind" and not source.startswith("/"):
                raise DockerServiceError("Compose relative bind volume paths are not supported for Swarm services")
            if item.get("read_only") not in (None, True, False):
                raise DockerServiceError("Compose service volume read_only flag is invalid")
            mode = "ro" if item.get("read_only") is True else "rw"
            if mount_type == "volume" and source in volume_sources:
                source = volume_sources[source]
            mounts.append(f"{source}:{target}:{mode}")
        return mounts

    @staticmethod
    def _shm_mount(raw: Any) -> dict[str, Any]:
        """Represent Compose ``shm_size`` using a Swarm tmpfs mount.

        Swarm's service API does not expose the standalone Compose
        ``shm_size`` field.  A tmpfs mounted at ``/dev/shm`` has the same
        container-visible semantics and is accepted by Docker's ContainerSpec.
        """

        try:
            from docker.utils import parse_bytes

            size = parse_bytes(raw) if isinstance(raw, str) else int(raw)
        except (ImportError, TypeError, ValueError):
            raise DockerServiceError("Compose shm_size is invalid") from None
        if size <= 0:
            raise DockerServiceError("Compose shm_size is invalid")
        return {
            "Type": "tmpfs",
            "Source": "",
            "Target": "/dev/shm",
            "ReadOnly": False,
            "TmpfsOptions": {"SizeBytes": size},
        }

    @staticmethod
    def _healthcheck(raw: Any) -> dict[str, Any] | None:
        """Normalize Compose healthcheck values to Docker API field names."""

        if raw is None:
            return None
        if not isinstance(raw, Mapping):
            raise DockerServiceError("Compose healthcheck is invalid")
        if raw.get("disable") is True:
            return {"Test": ["NONE"]}
        if raw.get("disable") not in (None, False):
            raise DockerServiceError("Compose healthcheck disable flag is invalid")

        test = raw.get("test")
        if test is None:
            # ``disable: false`` means inherit the image healthcheck.  No
            # service-level Healthcheck object is needed in that case.
            return None
        if isinstance(test, str):
            normalized_test: list[str] = ["CMD-SHELL", test]
        elif isinstance(test, Sequence) and not isinstance(test, (str, bytes)) and all(
            isinstance(item, str) for item in test
        ):
            normalized_test = list(test)
        else:
            raise DockerServiceError("Compose healthcheck test is invalid")
        if not normalized_test:
            raise DockerServiceError("Compose healthcheck test is invalid")

        result: dict[str, Any] = {"Test": normalized_test}
        for source, target in (
            ("interval", "Interval"),
            ("timeout", "Timeout"),
            ("start_period", "StartPeriod"),
        ):
            if source in raw and raw[source] is not None:
                result[target] = DockerSwarmAdapter._duration_ns(raw[source])
        if "retries" in raw and raw["retries"] is not None:
            retries = raw["retries"]
            if isinstance(retries, bool) or not isinstance(retries, int) or retries < 0:
                raise DockerServiceError("Compose healthcheck retries are invalid")
            result["Retries"] = retries
        unsupported = set(raw) - {"test", "disable", "interval", "timeout", "start_period", "retries"}
        if unsupported:
            raise DockerServiceError("Compose healthcheck contains unsupported fields")
        return result

    @staticmethod
    def _duration_ns(raw: Any) -> int:
        if isinstance(raw, bool):
            raise DockerServiceError("Compose healthcheck duration is invalid")
        if isinstance(raw, int):
            value = raw
        elif isinstance(raw, str):
            text = raw.strip()
            if not text:
                raise DockerServiceError("Compose healthcheck duration is invalid")
            position = 0
            total = Decimal(0)
            multipliers = {"ns": Decimal(1), "us": Decimal(1_000), "ms": Decimal(1_000_000), "s": Decimal(1_000_000_000), "m": Decimal(60_000_000_000), "h": Decimal(3_600_000_000_000)}
            try:
                while position < len(text):
                    match = _DURATION_PART.match(text, position)
                    if match is None:
                        raise ValueError
                    total += Decimal(match.group("value")) * multipliers[match.group("unit")]
                    position = match.end()
                value = int(total)
            except (InvalidOperation, ValueError):
                raise DockerServiceError("Compose healthcheck duration is invalid") from None
        else:
            raise DockerServiceError("Compose healthcheck duration is invalid")
        if value < 0:
            raise DockerServiceError("Compose healthcheck duration is invalid")
        return value

    @staticmethod
    def _mode(raw_deploy: Any) -> dict[str, Any] | None:
        if raw_deploy is None:
            return None
        if not isinstance(raw_deploy, Mapping):
            raise DockerServiceError("Compose deploy settings are invalid")
        mode = raw_deploy.get("mode", "replicated")
        if mode == "global":
            return {"global": {}}
        if mode != "replicated":
            raise DockerServiceError("Compose deploy mode is invalid")
        replicas = raw_deploy.get("replicas", 1)
        if isinstance(replicas, bool) or not isinstance(replicas, int) or replicas < 0:
            raise DockerServiceError("Compose service replica count is invalid")
        return {"replicated": {"Replicas": replicas}}

    @staticmethod
    def _restart_policy(restart: Any, raw_deploy: Any) -> dict[str, str] | None:
        deploy_policy = raw_deploy.get("restart_policy") if isinstance(raw_deploy, Mapping) else None
        if deploy_policy is not None:
            if not isinstance(deploy_policy, Mapping):
                raise DockerServiceError("Compose restart policy is invalid")
            condition = deploy_policy.get("condition", "any")
            if condition not in {"none", "on-failure", "any"}:
                raise DockerServiceError("Compose restart policy is invalid")
            return {"Condition": condition}
        if restart is None:
            return None
        mapping = {
            "no": "none",
            "always": "any",
            "unless-stopped": "any",
            "on-failure": "on-failure",
        }
        if not isinstance(restart, str) or restart not in mapping:
            raise DockerServiceError("Compose restart policy is invalid")
        return {"Condition": mapping[restart]}

    @staticmethod
    def _object_id(value: Any) -> str | None:
        identifier = getattr(value, "id", None)
        if isinstance(identifier, str) and identifier:
            return identifier
        attributes = getattr(value, "attrs", None)
        if isinstance(attributes, Mapping):
            for key in ("ID", "Id"):
                identifier = attributes.get(key)
                if isinstance(identifier, str) and identifier:
                    return identifier
        if isinstance(value, Mapping):
            for key in ("ID", "Id", "id"):
                identifier = value.get(key)
                if isinstance(identifier, str) and identifier:
                    return identifier
        return None

    @staticmethod
    def _is_not_found(exc: Exception) -> bool:
        return isinstance(exc, KeyError) or getattr(exc, "status_code", None) == 404 or exc.__class__.__name__ == "NotFound"

    @staticmethod
    def _safe_error_detail(exc: Exception, *, sensitive_values: Sequence[str] = ()) -> str:
        """Return a bounded Docker error explanation without credentials.

        Docker SDK API errors expose a server-provided ``explanation``.  Keep
        that useful context in the build alert, but strip URL credentials and
        cap the length so a low-level response cannot become an event-log dump.
        """

        detail = getattr(exc, "explanation", None) or str(exc) or exc.__class__.__name__
        if isinstance(detail, bytes):
            detail = detail.decode("utf-8", "replace")
        detail = redact_console(str(detail), sensitive_values)
        detail = re.sub(r"(https?://)\*\*\*@", r"\1***:***@", detail)
        detail = str(detail).replace("\r", " ").replace("\n", " ").strip()
        return detail[:300] or exc.__class__.__name__

    @classmethod
    def _safe_task_error_detail(cls, service: Any, detail: str) -> str:
        attrs = getattr(service, "attrs", None)
        spec = attrs.get("Spec") if isinstance(attrs, Mapping) else None
        task_template = spec.get("TaskTemplate") if isinstance(spec, Mapping) else None
        container = task_template.get("ContainerSpec") if isinstance(task_template, Mapping) else None
        environment = container.get("Env") if isinstance(container, Mapping) else None
        sensitive_values = []
        if isinstance(environment, Sequence) and not isinstance(environment, (str, bytes)):
            for item in environment:
                if not isinstance(item, str) or "=" not in item:
                    continue
                key, value = item.split("=", 1)
                if re.search(r"password|passwd|secret|token|credential|authorization|api[_-]?key", key, re.IGNORECASE):
                    sensitive_values.append(value)
        return cls._safe_error_detail(RuntimeError(detail), sensitive_values=sensitive_values)


# A descriptive alias for callers using the existing adapter terminology.
DockerServicesAdapter = DockerSwarmAdapter
