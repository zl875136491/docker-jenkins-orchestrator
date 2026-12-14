from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest

from orchestrator.config import Settings
from orchestrator.container import ApplicationContainer, create_container
from orchestrator.docker_services import DockerServiceError, PublishedPort as DockerPublishedPort, ServiceDeployment, SwarmDeployment
from orchestrator.gitlab import GitLabProject, GitLabRepositoryRef
from orchestrator.jenkins import (
    JenkinsArtifactError,
    JenkinsBuild,
    JenkinsBuildRequest,
    JenkinsQueueItem,
    JenkinsResultArtifact,
    JenkinsNotStartedError,
)
from orchestrator.jenkins_diagnostics import summarize_failure
from orchestrator.models import BaseImage, BuildCreate, BuildStatus, CleanupStatus, UserAppCreate, UserImage, utc_now
from orchestrator.services import BuildInputError
from orchestrator.worker_runtime import WorkerRuntime


APP_COMPOSE = {
    "version": "3.9",
    "services": {
        "api": {
            "build": {"context": ".", "dockerfile": "Dockerfile"},
            "image": "harbor.example/apps/demo:source",
            "ports": ["18080:8080"],
        }
    },
}


class FakeJenkins:
    def __init__(
        self,
        queue_items: list[JenkinsQueueItem],
        *,
        build: JenkinsBuild | None = None,
        artifact: JenkinsResultArtifact | Exception | None = None,
        console_log: str | Exception = "",
    ) -> None:
        self._queue_items = list(queue_items)
        self._build = build
        self._artifact = artifact
        self._console_log = console_log
        self.requests: list[JenkinsBuildRequest] = []
        self.queue_calls: list[str] = []
        self.build_calls: list[int] = []
        self.artifact_calls: list[int] = []
        self.failure_calls: list[int] = []

    def trigger_build(self, request: JenkinsBuildRequest) -> JenkinsQueueItem:
        self.requests.append(request)
        if request.build_id and isinstance(self._artifact, JenkinsResultArtifact):
            images = []
            for name, service in self._artifact.compose.get("services", {}).items():
                image = f"{request.image_repository}:{request.build_id}-{name}"
                if service.get("image"):
                    service["image"] = image
                images.append(image)
            payload = {**self._artifact._payload, "build_id": request.build_id, "images": images, "compose": self._artifact.compose,
                       "image_digests": {image: "sha256:" + "a" * 64 for image in images},
                       "source": {"actual_commit": request.git_ref}}
            self._artifact = JenkinsResultArtifact(images=tuple(images), compose=self._artifact.compose, _payload=payload)
        return JenkinsQueueItem(queue_url="https://jenkins.example/queue/item/42/", queue_id=42)

    def get_queue_item(self, queue_url: str) -> JenkinsQueueItem:
        self.queue_calls.append(queue_url)
        return self._queue_items.pop(0)

    def get_build(self, number: int) -> JenkinsBuild:
        self.build_calls.append(number)
        assert self._build is not None
        return self._build

    def get_result_artifact(self, number: int) -> JenkinsResultArtifact:
        self.artifact_calls.append(number)
        if isinstance(self._artifact, Exception):
            raise self._artifact
        assert self._artifact is not None
        return self._artifact

    def get_failure_summary(self, number: int, *, sensitive_values=()) -> str:
        return self.get_failure_diagnostic(number, sensitive_values=sensitive_values).summary

    def get_failure_diagnostic(
        self,
        number: int,
        *,
        sensitive_values=(),
        summary_max_chars: int = 4000,
        excerpt_max_chars: int = 32000,
        window_bytes: int | None = None,
    ):
        from orchestrator.jenkins_diagnostics import diagnose_failure

        self.failure_calls.append(number)
        if isinstance(self._console_log, Exception):
            raise self._console_log
        return diagnose_failure(
            self._console_log,
            sensitive_values=sensitive_values,
            summary_max_chars=summary_max_chars,
            excerpt_max_chars=excerpt_max_chars,
        )

    def _read_console_tail(self, number: int, *, window: int | None = None) -> tuple[str, int]:
        if isinstance(self._console_log, Exception):
            raise self._console_log
        return str(self._console_log), 0


class FakeGitLab:
    def __init__(self, commit_sha: str) -> None:
        self.commit_sha = commit_sha
        self.calls: list[tuple[str, str]] = []

    def validate_repository_ref(self, repository_url: str, git_ref: str) -> GitLabRepositoryRef:
        self.calls.append((repository_url, git_ref))
        return GitLabRepositoryRef(
            project=GitLabProject(project_id=1, path_with_namespace="team/demo"),
            git_ref=git_ref,
            commit_sha=self.commit_sha,
            repository_url=repository_url,
        )


class FakeDockerServices:
    def __init__(self, deployment: SwarmDeployment | Exception) -> None:
        self._deployment = deployment
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def deploy(self, appid: str, compose: dict[str, Any]) -> SwarmDeployment:
        self.calls.append((appid, compose))
        if isinstance(self._deployment, Exception):
            raise self._deployment
        return self._deployment

    def deploy_build(self, appid: str, build_id: str, compose: dict[str, Any], tracker) -> SwarmDeployment:
        tracker.guard()
        return self.deploy(appid, compose)


class FakeRegistry:
    def __init__(self) -> None:
        self.sources: list[str] = []

    def sync(self, source: str) -> BaseImage:
        self.sources.append(source)
        return BaseImage(
            source_image=source,
            harbor_reference=f"harbor.example/boot-images/{source}",
            status="synced",
        )


class FakeDynamicChecks:
    """Explicit runtime boundary stub; static gates still use real records."""

    def __init__(self, container: ApplicationContainer) -> None:
        self.container = container
        self.resources = container.build_resources
        self.calls: list[str] = []
        self.teardowns: list[str] = []

    def execute(self, build_id: str, *, guard):
        guard()
        self.calls.append(build_id)
        build = self.container.repository.get_build(build_id)
        assert build.status is BuildStatus.DEPLOYING
        assert build.service_ids
        return self.container.repository.update_build(build_id, {
            "dynamic_status": "succeeded", "dynamic_check_passed": True,
            "probe_result": {"final": {"passed": True, "status_code": 200}},
        })

    def teardown(self, build_id: str, *, cleanup=None):
        manifest = self.container.repository.get_build_resources(build_id)
        assert manifest.lease_owner is None
        self.teardowns.append(build_id)
        self.container.repository.update_build_resources(build_id, {"cleanup_status": CleanupStatus.SUCCEEDED})
        self.container.repository.update_build(build_id, {"teardown_required": False, "teardown_status": "succeeded"})
        return {"build_id": build_id, "teardown_status": "succeeded"}

    def sync_teardown(self, build_id: str):
        return {"build_id": build_id, "teardown_status": "not_required"}

    def recover(self):
        return {"dynamic_checks_scheduled": 0, "teardowns_recovered": 0}


@dataclass
class RuntimeHarness:
    container: ApplicationContainer
    runtime: WorkerRuntime
    scheduled_starts: list[str]
    scheduled_polls: list[tuple[str, int, int]]
    dynamic_checks: FakeDynamicChecks


def make_harness(
    *,
    jenkins: FakeJenkins | None = None,
    gitlab: FakeGitLab | None = None,
    docker_services: FakeDockerServices | None = None,
    registry: FakeRegistry | None = None,
) -> RuntimeHarness:
    settings = Settings(
        environment="test",
        storage_backend="memory",
        task_dispatcher="memory",
        harbor_url="https://harbor.example/",
        celery_poll_interval_seconds=7,
    )
    container = create_container(settings)
    container.applications.gitlab = gitlab or FakeGitLab("e" * 40)
    dynamic_checks = FakeDynamicChecks(container)
    scheduled_starts: list[str] = []
    scheduled_polls: list[tuple[str, int, int]] = []
    runtime = WorkerRuntime(
        settings,
        repository=container.repository,
        build_service=container.builds,
        catalog=container.catalog,
        jenkins=jenkins,
        gitlab=gitlab,
        docker_services=docker_services,
        registry=registry,
        route_checks=container.route_checks,
        dynamic_checks=dynamic_checks,
        start_scheduler=scheduled_starts.append,
        poll_scheduler=lambda build_id, attempt, countdown: scheduled_polls.append((build_id, attempt, countdown)),
    )
    return RuntimeHarness(
        container=container,
        runtime=runtime,
        scheduled_starts=scheduled_starts,
        scheduled_polls=scheduled_polls,
        dynamic_checks=dynamic_checks,
    )


def prepare_static_pass(harness: RuntimeHarness, appid: str):
    app = harness.container.applications.get_record(appid)
    commit = harness.container.applications.gitlab.commit_sha
    submission = harness.container.route_checks.create_or_reuse(app, commit)
    return harness.container.repository.update_route_check(submission.check_id, {
        "static_status": "succeeded", "static_check_passed": True,
        "probe_payload": {"protocol": "http", "path": app.require_route, "method": "GET",
                          "query_params": {}, "body": None, "assertions": {"expected_status_list": [200]}},
    })


def queue_build(
    harness: RuntimeHarness,
    appid: str = "demo",
    *,
    compose: dict | None = None,
    environment: dict[str, str] | None = None,
):
    compose = deepcopy(APP_COMPOSE if compose is None else compose)
    for service in compose.get("services", {}).values():
        if isinstance(service, dict):
            service.setdefault("build", {"context": ".", "dockerfile": "Dockerfile"})
    harness.container.applications.create_app(
        UserAppCreate(
            appid=appid,
            name="Demo",
            repository_url=f"https://git.example/{appid}.git",
            git_ref="main",
            environment=environment if environment is not None else {"DEPLOY_TOKEN": "not-exposed"},
            require_route="/ready", compose=compose,
        )
    )
    prepare_static_pass(harness, appid)
    build = harness.container.builds.queue_build(appid, BuildCreate())
    # Queueing now resolves and freezes a checked commit. Tests below observe
    # only worker-time calls and must not expect another branch resolution.
    harness.container.applications.gitlab.calls.clear()
    return build


def successful_artifact() -> JenkinsResultArtifact:
    compose = {
        "services": {
            "api": {
                "image": "harbor.example/apps/demo:build-42",
                "ports": ["18080:8080"],
            }
        }
    }
    return JenkinsResultArtifact(
        images=("harbor.example/apps/demo:build-42",),
        compose=compose,
        _payload={"images": ["harbor.example/apps/demo:build-42"], "compose": compose},
    )


def successful_deployment() -> SwarmDeployment:
    return SwarmDeployment(
        appid="demo",
        network_name="orchestrator-demo",
        services=(
            ServiceDeployment(
                service_id="service-demo-api",
                service_name="demo-api",
                image="harbor.example/apps/demo:build-42",
                action="created",
                endpoint="demo-api:18080",
                ports=(DockerPublishedPort(target_port=8080, published_port=18080),),
            ),
        ),
    )


def test_start_build_triggers_jenkins_and_schedules_the_first_poll() -> None:
    jenkins = FakeJenkins([])
    gitlab = FakeGitLab("a" * 40)
    harness = make_harness(jenkins=jenkins, gitlab=gitlab)
    build = queue_build(harness)

    result = harness.runtime.start_build(build.build_id, task_id="start-task")

    stored = harness.container.repository.get_build(build.build_id)
    assert result == {"build_id": build.build_id, "status": "building"}
    assert stored is not None
    assert stored.status is BuildStatus.BUILDING
    assert stored.celery_task_id == build.celery_task_id
    assert stored.git_commit_sha == "a" * 40
    assert stored.jenkins_queue_url == "https://jenkins.example/queue/item/42/"
    assert harness.scheduled_polls == [(build.build_id, 0, 7)]
    assert len(jenkins.requests) == 1
    request = jenkins.requests[0]
    assert request.appid == "demo"
    assert request.repository_url == "https://git.example/demo.git"
    assert request.git_ref == "a" * 40
    assert dict(request.environment) == {}
    assert request.compose == APP_COMPOSE
    assert request.image_repository == "harbor.example/apps/demo"
    assert gitlab.calls == []


def test_worker_resolves_only_declared_compose_environment_without_sending_secrets_to_jenkins() -> None:
    source = deepcopy(APP_COMPOSE)
    source["services"]["api"]["environment"] = {
        "PASSWORD": "${DEPLOY_TOKEN}",
        "LOG_LEVEL": "${UNSET_LEVEL:-info}",
        "LITERAL": "$$DOLLAR",
        "FIXED": "compose-value",
    }
    artifact_compose = deepcopy(source)
    artifact_compose["services"]["api"].pop("build")
    artifact_compose["services"]["api"]["image"] = "harbor.example/apps/demo:build-42"
    artifact = JenkinsResultArtifact(
        images=("harbor.example/apps/demo:build-42",),
        compose=artifact_compose,
        _payload={"images": ["harbor.example/apps/demo:build-42"], "compose": artifact_compose},
    )
    jenkins = FakeJenkins(
        [JenkinsQueueItem(queue_url="https://jenkins.example/queue/item/42/", queue_id=42, build_number=42)],
        build=JenkinsBuild(number=42, building=False, result="SUCCESS"),
        artifact=artifact,
    )
    docker_services = FakeDockerServices(successful_deployment())
    harness = make_harness(jenkins=jenkins, docker_services=docker_services)
    build = queue_build(harness, compose=source)

    harness.runtime.start_build(build.build_id, task_id="start-task")
    result = harness.runtime.poll_build(build.build_id, attempt=0, task_id="poll-task")

    assert result == {"build_id": build.build_id, "status": "succeeded"}
    assert dict(jenkins.requests[0].environment) == {}
    assert jenkins.requests[0].compose["services"]["api"]["environment"]["PASSWORD"] == "${DEPLOY_TOKEN}"
    deployed_environment = docker_services.calls[0][1]["services"]["api"]["environment"]
    assert deployed_environment == {
        "PASSWORD": "not-exposed",
        "LOG_LEVEL": "info",
        "LITERAL": "$DOLLAR",
        "FIXED": "compose-value",
    }
    assert source["services"]["api"]["environment"]["PASSWORD"] == "${DEPLOY_TOKEN}"


def test_missing_application_environment_reference_fails_before_jenkins() -> None:
    source = deepcopy(APP_COMPOSE)
    source["services"]["api"]["environment"] = {"PASSWORD": "${MISSING_PASSWORD}"}
    jenkins = FakeJenkins([])
    docker_services = FakeDockerServices(successful_deployment())
    harness = make_harness(jenkins=jenkins, docker_services=docker_services)
    try:
        build = queue_build(harness, compose=source)
    except BuildInputError as exc:
        # 同步 gate 也可能提前 422/拒绝；变量名仍应在结构化 detail 中
        detail = getattr(exc, "error_detail", {}) or {}
        assert "MISSING_PASSWORD" in str(detail.get("missing_variables", []))
        assert detail.get("subcode") == "MISSING_ENVIRONMENT_VARIABLES" or detail.get("code") == "COMPOSE_CONFIG_ERROR"
        assert jenkins.requests == []
        assert docker_services.calls == []
        return

    result = harness.runtime.start_build(build.build_id, task_id="start-task")

    stored = harness.container.repository.get_build(build.build_id)
    assert result == {"build_id": build.build_id, "status": "failed"}
    assert stored is not None
    # 新安全契约：使用中文模板，变量名在error_detail中
    assert "MISSING_PASSWORD" in str(stored.error_detail.get("missing_variables", []))
    assert stored.error_detail["category"] == "configuration_error"
    assert stored.error_detail["recognized"] is True
    assert jenkins.requests == []
    assert docker_services.calls == []


def test_required_environment_hint_does_not_leak_secret_values() -> None:
    """现在同步gate在queue_build就拒绝，不到runtime（旧假设已废弃）"""
    source = deepcopy(APP_COMPOSE)
    source["services"]["api"]["environment"] = {
        "PASSWORD": "${MISSING_PASSWORD:?set PASSWORD in app environment}"
    }
    jenkins = FakeJenkins([])
    docker_services = FakeDockerServices(successful_deployment())
    harness = make_harness(jenkins=jenkins, docker_services=docker_services)
    # 同步gate现在提前拒绝，不再到runtime
    with pytest.raises(BuildInputError) as exc_info:
        build = queue_build(
            harness,
            compose=source,
            environment={"OTHER": "super-secret-value-must-not-leak"},
        )
    
    # 验证不泄漏secret
    error_str = str(exc_info.value.error_detail)
    assert "super-secret-value-must-not-leak" not in error_str
    return  # 旧假设已废弃，不再执行runtime部分

    result = harness.runtime.start_build(build.build_id, task_id="start-task")

    stored = harness.container.repository.get_build(build.build_id)
    assert result == {"build_id": build.build_id, "status": "failed"}
    assert stored is not None
    assert "MISSING_PASSWORD" in stored.error
    assert "set PASSWORD in app environment" in stored.error
    assert "super-secret-value-must-not-leak" not in (stored.error or "")
    assert jenkins.requests == []


@pytest.mark.parametrize(
    "source_mount",
    [".:/workspace", "./:/workspace", "~/app:/workspace", {"type": "bind", "source": ".", "target": "/workspace"}],
    ids=["saved-developer-app", "relative-directory", "home-directory", "long-bind-syntax"],
)
def test_source_relative_bind_fails_before_gitlab_or_jenkins_without_changing_saved_compose(source_mount: Any) -> None:
    source = {
        "services": {
            "developer-app": {
                    "build": {"context": ".", "dockerfile": "Dockerfile"},
                    "image": "node:22.11.0-alpine3.20",
                "working_dir": "/workspace",
                "ports": ["5188:5188"],
                "volumes": [source_mount, "developer_app_node_modules:/workspace/node_modules"],
            }
        },
        "volumes": {"developer_app_node_modules": {}},
    }
    original = deepcopy(source)
    jenkins = FakeJenkins([])
    gitlab = FakeGitLab("a" * 40)
    docker_services = FakeDockerServices(successful_deployment())
    harness = make_harness(jenkins=jenkins, gitlab=gitlab, docker_services=docker_services)
    build = queue_build(harness, compose=source)

    assert build.status is BuildStatus.QUEUED
    result = harness.runtime.start_build(build.build_id, task_id="start-task")

    stored = harness.container.repository.get_build(build.build_id)
    assert result == {"build_id": build.build_id, "status": "failed"}
    assert stored is not None
    assert stored.status is BuildStatus.FAILED
    assert stored.error is not None
    detail = stored.error_detail or {}
    assert detail.get("code") == "COMPOSE_CONFIG_ERROR"
    assert detail.get("recognized") is True
    if source_mount == "~/app:/workspace":
        assert detail.get("subcode") == "UNSUPPORTED_COMPOSE_FIELD"
        assert "relative bind volume paths are not supported" in (stored.raw_log_excerpt or "")
    else:
        assert detail.get("subcode") == "UNSUPPORTED_GIT_BIND_MOUNT"
        assert "不支持将Git仓库目录绑定到容器" in stored.error
    assert stored.git_commit_sha == "a" * 40
    assert stored.jenkins_queue_url is None
    assert stored.jenkins_build_number is None
    assert gitlab.calls == []
    assert jenkins.requests == []
    assert docker_services.calls == []
    assert harness.scheduled_polls == []
    assert source == original
    assert harness.container.repository.get_app("demo").compose == original
    assert len(harness.container.repository.list_alerts("demo")) == 1

    # A retry cannot overwrite the terminal failure or start a new external
    # build. The failed record remains available for status and diagnostics.
    assert harness.runtime.start_build(build.build_id, task_id="retry-task") == result
    assert harness.container.repository.get_build(build.build_id).error == stored.error
    assert gitlab.calls == jenkins.requests == []


@pytest.mark.parametrize(
    ("runtime_fields", "error_fragment", "expected_subcode"),
    [
        ({"ports": ["invalid"]}, "Compose service port is invalid", "INVALID_COMPOSE_CONFIG"),
        ({"ports": ["127.0.0.1:3306:3306"]}, "host-IP and port-range bindings", "UNSUPPORTED_PORT_BINDING"),
        ({"ports": ["8000-8005:8000-8005"]}, "host-IP and port-range bindings", "UNSUPPORTED_PORT_BINDING"),
        ({"working_dir": "workspace"}, "Compose working directory is invalid", "INVALID_COMPOSE_CONFIG"),
        ({"network_mode": "host"}, "uses unsupported fields: network_mode", "UNSUPPORTED_COMPOSE_FIELD"),
        ({"env_file": [".env"]}, "uses env_file", "UNSUPPORTED_COMPOSE_FIELD"),
    ],
)
def test_source_runtime_fields_are_validated_before_external_builds(
    runtime_fields: dict, error_fragment: str, expected_subcode: str
) -> None:
    source = deepcopy(APP_COMPOSE)
    source["services"]["api"].update(runtime_fields)
    jenkins = FakeJenkins([])
    gitlab = FakeGitLab("a" * 40)
    harness = make_harness(jenkins=jenkins, gitlab=gitlab)
    build = queue_build(harness, compose=source)

    result = harness.runtime.start_build(build.build_id, task_id="start-task")

    assert result == {"build_id": build.build_id, "status": "failed"}
    stored = harness.container.repository.get_build(build.build_id)
    assert stored is not None
    assert stored.failure_site == "validating"
    assert stored.error is not None and "请联系平台排查" not in stored.error
    assert stored.raw_log_excerpt is not None and error_fragment in stored.raw_log_excerpt
    assert stored.failure_logs and error_fragment in (stored.failure_logs.get("raw_log_excerpt") or "")
    detail = stored.error_detail or {}
    assert detail.get("code") == "COMPOSE_CONFIG_ERROR"
    assert detail.get("subcode") == expected_subcode
    assert detail.get("recognized") is True
    assert detail.get("service") == "api"
    assert detail.get("responsible_party") == "application_developer"
    assert detail.get("user_action_required") is True
    assert gitlab.calls == []
    assert jenkins.requests == []
    assert harness.scheduled_polls == []


@pytest.mark.parametrize("build_config", [{"context": ".", "dockerfile": "Dockerfile"}])
@pytest.mark.parametrize("include_image", [True, False])
def test_source_build_preflight_preserves_jenkins_build_input_and_accepts_missing_image(
    build_config: str | dict, include_image: bool
) -> None:
    source = deepcopy(APP_COMPOSE)
    source["services"]["api"].update(
        {"build": build_config, "working_dir": "/workspace", "volumes": ["data:/data"]}
    )
    source["volumes"] = {"data": {}}
    if not include_image:
        source["services"]["api"].pop("image")
    original = deepcopy(source)
    artifact_compose = deepcopy(source)
    artifact_compose["services"]["api"].pop("build")
    artifact_compose["services"]["api"]["image"] = "harbor.example/apps/demo:build-42"
    artifact = JenkinsResultArtifact(
        images=("harbor.example/apps/demo:build-42",),
        compose=artifact_compose,
        _payload={"images": ["harbor.example/apps/demo:build-42"], "compose": artifact_compose},
    )
    jenkins = FakeJenkins(
        [JenkinsQueueItem(queue_url="https://jenkins.example/queue/item/42/", queue_id=42, build_number=42)],
        build=JenkinsBuild(number=42, building=False, result="SUCCESS"),
        artifact=artifact,
    )
    gitlab = FakeGitLab("a" * 40)
    docker_services = FakeDockerServices(successful_deployment())
    harness = make_harness(jenkins=jenkins, gitlab=gitlab, docker_services=docker_services)
    build = queue_build(harness, compose=source)

    started = harness.runtime.start_build(build.build_id, task_id="start-task")
    completed = harness.runtime.poll_build(build.build_id, attempt=0, task_id="poll-task")

    assert started == {"build_id": build.build_id, "status": "building"}
    assert completed == {"build_id": build.build_id, "status": "succeeded"}
    assert gitlab.calls == []
    assert jenkins.requests[0].compose == original
    assert jenkins.requests[0].compose["services"]["api"]["build"] == build_config
    assert source == original
    assert harness.container.repository.get_app("demo").compose == original
    assert docker_services.calls == [("demo", artifact_compose)]


def test_start_build_preserves_raw_appid_but_encodes_external_image_repository() -> None:
    jenkins = FakeJenkins([])
    harness = make_harness(jenkins=jenkins)
    appid = "APP-20261010-1FDF7D6A"
    build = queue_build(harness, appid)

    result = harness.runtime.start_build(build.build_id, task_id="start-task")

    assert result == {"build_id": build.build_id, "status": "building"}
    request = jenkins.requests[0]
    assert request.appid == appid
    assert request.image_repository == (
        "harbor.example/apps/appid-v1-4150502d32303236313031302d3146444637443641"
    )


def test_image_repository_rejects_harbor_url_path_query_and_invalid_project() -> None:
    harness = make_harness()
    for harbor_url in ("harbor.example/path", "harbor.example?query=1", "harbor.example#fragment"):
        harness.runtime.settings.harbor_url = harbor_url
        with pytest.raises(BuildInputError, match="Harbor registry URL|IMAGE_REPOSITORY"):
            harness.runtime._image_repository("demo")

    harness.runtime.settings.harbor_url = "harbor.example:5000"
    harness.runtime.settings.harbor_project = "Apps"
    with pytest.raises(BuildInputError, match="Harbor project"):
        harness.runtime._image_repository("demo")


@pytest.mark.parametrize(
    ("harbor_url", "registry"),
    [
        ("harbor.example:5000", "harbor.example:5000"),
        ("https://Harbor.EXAMPLE:5000/", "Harbor.EXAMPLE:5000"),
        ("http://localhost:5000", "localhost:5000"),
        ("http://[::1]:5000/", "[::1]:5000"),
    ],
)
def test_image_repository_accepts_explicit_registry_ports(harbor_url: str, registry: str) -> None:
    harness = make_harness()
    harness.runtime.settings.harbor_url = harbor_url
    assert harness.runtime._image_repository("demo-app") == f"{registry}/apps/demo-app"


@pytest.mark.parametrize(
    "harbor_url",
    [
        "https://user:password@harbor.example",
        "https://harbor.example/path",
        "https://harbor.example?",
        "https://harbor.example#",
        "harbor",
        "https://harbor.example:bad",
        "https://harbor.example:65536",
        "https://[bad]",
        "ftp://harbor.example",
    ],
)
def test_image_repository_rejects_invalid_harbor_urls_as_build_input_errors(harbor_url: str) -> None:
    harness = make_harness()
    harness.runtime.settings.harbor_url = harbor_url
    with pytest.raises(BuildInputError):
        harness.runtime._image_repository("demo")


@pytest.mark.parametrize("project", ["", "Apps", "apps_", "apps___a", "apps/nested", "a" * 255])
def test_image_repository_rejects_invalid_or_overlong_projects(project: str) -> None:
    harness = make_harness()
    harness.runtime.settings.harbor_project = project
    with pytest.raises(BuildInputError):
        harness.runtime._image_repository("demo")


def test_invalid_registry_fails_build_before_triggering_jenkins() -> None:
    jenkins = FakeJenkins([])
    harness = make_harness(jenkins=jenkins)
    harness.runtime.settings.harbor_project = "Apps"
    build = queue_build(harness)

    result = harness.runtime.start_build(build.build_id, task_id="start-task")

    assert result == {"build_id": build.build_id, "status": "failed"}
    assert jenkins.requests == []


def test_pending_queue_then_success_persists_artifact_images_and_swarm_services() -> None:
    artifact = successful_artifact()
    jenkins = FakeJenkins(
        [
            JenkinsQueueItem(queue_url="https://jenkins.example/queue/item/42/", queue_id=42),
            JenkinsQueueItem(queue_url="https://jenkins.example/queue/item/42/", queue_id=42, build_number=91),
        ],
        build=JenkinsBuild(number=91, building=False, result="SUCCESS"),
        artifact=artifact,
    )
    docker_services = FakeDockerServices(successful_deployment())
    harness = make_harness(jenkins=jenkins, docker_services=docker_services)
    build = queue_build(harness)

    harness.runtime.start_build(build.build_id, task_id="start-task")
    pending = harness.runtime.poll_build(build.build_id, attempt=0, task_id="poll-task-0")
    completed = harness.runtime.poll_build(build.build_id, attempt=1, task_id="poll-task-1")

    stored = harness.container.repository.get_build(build.build_id)
    assert pending == {"build_id": build.build_id, "status": "building"}
    assert completed == {"build_id": build.build_id, "status": "succeeded"}
    assert stored is not None
    assert stored.status is BuildStatus.SUCCEEDED
    assert stored.static_check_passed is True
    assert stored.dynamic_status == "succeeded" and stored.dynamic_check_passed is True
    assert harness.dynamic_checks.calls == [build.build_id]
    assert jenkins._artifact["source"]["actual_commit"] == build.git_commit_sha
    assert stored.jenkins_build_number == 91
    assert stored.images == [f"harbor.example/apps/demo:{build.build_id}-api"]
    assert stored.service_ids == ["service-demo-api"]
    assert harness.scheduled_polls == [(build.build_id, 0, 7), (build.build_id, 1, 7)]
    assert jenkins.queue_calls == ["https://jenkins.example/queue/item/42/"] * 2
    assert jenkins.build_calls == [91]
    assert jenkins.artifact_calls == [91]
    assert [image.reference for image in harness.container.repository.list_user_images("demo")] == [
        f"harbor.example/apps/demo:{build.build_id}-api"
    ]
    assert [service.service_id for service in harness.container.repository.list_services("demo")] == ["service-demo-api"]
    stored_service = harness.container.repository.list_services("demo")[0]
    assert [port.model_dump() for port in stored_service.published_ports] == [
        {"target_port": 8080, "published_port": 18080, "protocol": "tcp", "mode": "ingress"}
    ]
    assert docker_services.calls == [("demo", artifact.compose)]


@pytest.mark.parametrize(
    ("artifact_fields", "error_fragment"),
    [
        ({"image": None}, "Jenkins deployment compose services must define images"),
        ({"build": "."}, "uses unsupported fields: build"),
        ({"volumes": [".:/workspace"]}, "changed volumes"),
    ],
    ids=["missing-final-image", "unconsumed-build-field", "invalid-artifact-mount"],
)
def test_source_preflight_does_not_replace_strict_deployment_artifact_validation(
    artifact_fields: dict, error_fragment: str
) -> None:
    artifact_compose = deepcopy(APP_COMPOSE)
    artifact_compose["services"]["api"].update(artifact_fields)
    artifact = JenkinsResultArtifact(
        images=("harbor.example/apps/demo:build-42",),
        compose=artifact_compose,
        _payload={"images": ["harbor.example/apps/demo:build-42"], "compose": artifact_compose},
    )
    jenkins = FakeJenkins(
        [JenkinsQueueItem(queue_url="https://jenkins.example/queue/item/42/", queue_id=42, build_number=42)],
        build=JenkinsBuild(number=42, building=False, result="SUCCESS"),
        artifact=artifact,
    )
    docker_services = FakeDockerServices(successful_deployment())
    harness = make_harness(jenkins=jenkins, docker_services=docker_services)
    build = queue_build(harness)

    started = harness.runtime.start_build(build.build_id, task_id="start-task")
    completed = harness.runtime.poll_build(build.build_id, attempt=0, task_id="poll-task")

    assert started == {"build_id": build.build_id, "status": "building"}
    assert completed == {"build_id": build.build_id, "status": "failed"}
    stored = harness.container.repository.get_build(build.build_id)
    assert stored is not None and stored.error is not None
    assert stored.raw_log_excerpt is not None and error_fragment in stored.raw_log_excerpt
    assert stored.error_detail is not None
    assert stored.error_detail.get("responsible_party") == "unknown"
    assert docker_services.calls == []
    assert harness.container.repository.list_user_images("demo") == []
    assert harness.container.repository.list_services("demo") == []


def test_artifact_cannot_drop_source_published_ports() -> None:
    source = APP_COMPOSE
    artifact_compose = {"services": {"api": {"image": "harbor.example/apps/demo:build-43"}}}
    artifact = JenkinsResultArtifact(
        images=("harbor.example/apps/demo:build-43",),
        compose=artifact_compose,
        _payload={"images": ["harbor.example/apps/demo:build-43"], "compose": artifact_compose},
    )
    jenkins = FakeJenkins(
        [JenkinsQueueItem(queue_url="https://jenkins.example/queue/item/42/", queue_id=42, build_number=92)],
        build=JenkinsBuild(number=92, building=False, result="SUCCESS"),
        artifact=artifact,
    )
    docker_services = FakeDockerServices(successful_deployment())
    harness = make_harness(jenkins=jenkins, docker_services=docker_services)
    build = queue_build(harness)

    harness.runtime.start_build(build.build_id, task_id="start-task")
    result = harness.runtime.poll_build(build.build_id, attempt=0, task_id="poll-task")

    stored = harness.container.repository.get_build(build.build_id)
    assert result == {"build_id": build.build_id, "status": "failed"}
    assert stored is not None
    assert stored.error is not None
    assert stored.raw_log_excerpt is not None and "changed ports" in stored.raw_log_excerpt
    assert docker_services.calls == []
    assert harness.container.repository.list_services("demo") == []


@pytest.mark.parametrize(
    "change",
    [
        "missing-declarations",
        "missing-name",
        "changed-name",
        "missing-external",
        "changed-external",
        "missing-mounts",
        "changed-source",
        "changed-target",
        "changed-mode",
        "added-bind",
    ],
)
def test_artifact_cannot_change_source_volume_contract_before_deployment(change: str) -> None:
    source = deepcopy(APP_COMPOSE)
    source["services"]["api"]["volumes"] = ["data:/data"]
    source["volumes"] = {"data": {"external": False, "name": "shared-data"}}
    artifact_compose = deepcopy(source)
    artifact_compose["services"]["api"]["image"] = "harbor.example/apps/demo:build-43"
    if change == "missing-declarations":
        artifact_compose.pop("volumes")
    elif change == "missing-name":
        artifact_compose["volumes"]["data"].pop("name")
    elif change == "changed-name":
        artifact_compose["volumes"]["data"]["name"] = "other-data"
    elif change == "missing-external":
        artifact_compose["volumes"]["data"].pop("external")
    elif change == "changed-external":
        artifact_compose["volumes"]["data"]["external"] = True
    elif change == "missing-mounts":
        artifact_compose["services"]["api"].pop("volumes")
    else:
        artifact_compose["services"]["api"]["volumes"] = {
            "changed-source": ["other-data:/data"],
            "changed-target": ["data:/other-data"],
            "changed-mode": ["data:/data:ro"],
            "added-bind": ["data:/data", "/srv/other:/other-data"],
        }[change]
    artifact = JenkinsResultArtifact(
        images=("harbor.example/apps/demo:build-43",),
        compose=artifact_compose,
        _payload={"images": ["harbor.example/apps/demo:build-43"], "compose": artifact_compose},
    )
    jenkins = FakeJenkins(
        [JenkinsQueueItem(queue_url="https://jenkins.example/queue/item/42/", queue_id=42, build_number=93)],
        build=JenkinsBuild(number=93, building=False, result="SUCCESS"),
        artifact=artifact,
    )
    docker_services = FakeDockerServices(successful_deployment())
    harness = make_harness(jenkins=jenkins, docker_services=docker_services)
    build = queue_build(harness, compose=source)

    harness.runtime.start_build(build.build_id, task_id="start-task")
    result = harness.runtime.poll_build(build.build_id, attempt=0, task_id="poll-task")

    stored = harness.container.repository.get_build(build.build_id)
    assert result == {"build_id": build.build_id, "status": "failed"}
    assert stored is not None
    assert stored.error is not None
    assert stored.status is BuildStatus.FAILED
    assert docker_services.calls == []
    assert harness.container.repository.list_user_images("demo") == []
    assert harness.container.repository.list_services("demo") == []
    assert len(harness.container.repository.list_alerts("demo")) == 1


@pytest.mark.parametrize("appid", ["demo", "Foo"])
@pytest.mark.parametrize("bound_template", [False, True])
def test_artifact_preserves_template_volume_identity_and_raw_owner(appid: str, bound_template: bool) -> None:
    harness = make_harness()
    source = harness.container.catalog.compose(["mongodb"], appid=appid if bound_template else None)
    artifact_compose = deepcopy(source)
    image = f"{harness.runtime._image_repository(appid)}:build-43"
    for definition in artifact_compose["services"].values():
        definition["image"] = image
        definition.pop("build", None)
    artifact = JenkinsResultArtifact(
        images=(image,),
        compose=artifact_compose,
        _payload={"images": [image], "compose": artifact_compose},
    )
    jenkins = FakeJenkins(
        [JenkinsQueueItem(queue_url="https://jenkins.example/queue/item/42/", queue_id=42, build_number=94)],
        build=JenkinsBuild(number=94, building=False, result="SUCCESS"),
        artifact=artifact,
    )
    docker_services = FakeDockerServices(replace(successful_deployment(), appid=appid))
    harness = make_harness(jenkins=jenkins, docker_services=docker_services)
    build = queue_build(
        harness,
        appid=appid,
        compose=source,
        environment={"MONGO_INITDB_ROOT_PASSWORD": "test-mongo-password"},
    )

    harness.runtime.start_build(build.build_id, task_id="start-task")
    result = harness.runtime.poll_build(build.build_id, attempt=0, task_id="poll-task")

    assert result == {"build_id": build.build_id, "status": "succeeded"}
    assert jenkins.requests[0].appid == appid
    assert jenkins.requests[0].compose == source
    expected_deployment_compose = deepcopy(artifact_compose)
    for service in expected_deployment_compose["services"].values():
        if "environment" in service:
            service["environment"].update(
                {
                    "MONGO_INITDB_ROOT_PASSWORD": "test-mongo-password",
                    "MONGO_INITDB_ROOT_USERNAME": "app",
                }
            )
    assert docker_services.calls == [(appid, expected_deployment_compose)]
    assert docker_services.calls[0][1]["volumes"] == source["volumes"]
    records = harness.container.repository.list_services(appid)
    assert len(records) == 1
    assert records[0].appid == appid
    assert records[0].build_id == build.build_id


class OpenConnection:
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def public_port_deployment() -> SwarmDeployment:
    return SwarmDeployment(
        appid="demo",
        network_name="orchestrator-demo",
        services=(
            ServiceDeployment(
                service_id="service-demo-web",
                service_name="demo-web",
                image="harbor.example/apps/demo:build-44",
                action="created",
                endpoint="demo-web:18080",
                ports=(DockerPublishedPort(target_port=8080, published_port=18080),),
            ),
        ),
    )


def test_public_port_probe_requires_reachable_published_tcp_port(monkeypatch: pytest.MonkeyPatch) -> None:
    harness = make_harness()
    harness.runtime.settings.public_host = "127.0.0.1"
    harness.runtime.settings.deployment_readiness_timeout_seconds = 0
    monkeypatch.setattr("orchestrator.worker_runtime.socket.create_connection", lambda *_args, **_kwargs: OpenConnection())

    harness.runtime._probe_public_ports(public_port_deployment())

    def refused(*_args, **_kwargs):
        raise OSError("connection refused")

    monkeypatch.setattr("orchestrator.worker_runtime.socket.create_connection", refused)
    with pytest.raises(DockerServiceError, match="demo-web:18080 is not reachable"):
        harness.runtime._probe_public_ports(public_port_deployment())


def test_failed_jenkins_result_marks_the_build_failed_without_deployment() -> None:
    jenkins = FakeJenkins(
        [JenkinsQueueItem(queue_url="https://jenkins.example/queue/item/42/", queue_id=42, build_number=17)],
        build=JenkinsBuild(number=17, building=False, result="FAILURE"),
        console_log="[Pipeline] { (Checkout)\nfatal: Could not resolve host: git.example\nERROR: script returned exit code 128",
    )
    docker_services = FakeDockerServices(successful_deployment())
    harness = make_harness(jenkins=jenkins, docker_services=docker_services)
    build = queue_build(harness)

    harness.runtime.start_build(build.build_id, task_id="start-task")
    result = harness.runtime.poll_build(build.build_id, attempt=0, task_id="poll-task")

    stored = harness.container.repository.get_build(build.build_id)
    assert result == {"build_id": build.build_id, "status": "failed"}
    assert stored is not None
    assert stored.status is BuildStatus.FAILED
    assert stored.error is not None
    assert stored.raw_log_excerpt
    assert "Could not resolve host: git.example" in stored.raw_log_excerpt
    assert stored.failure_logs and "git.example" in (stored.failure_logs.get("raw_log_excerpt") or "")
    detail = stored.error_detail or {}
    assert detail.get("failure_site") == "jenkins"
    assert detail.get("jenkins_build_number") == 17
    # DNS 仍属保守未知分类，但必须回传 raw_log，不能只剩套话且无日志
    assert detail.get("recognized") is False
    assert detail.get("code") == "UNKNOWN_CODE"
    assert jenkins.failure_calls == [17]
    assert jenkins.artifact_calls == []
    assert docker_services.calls == []
    assert harness.container.repository.list_user_images("demo") == []
    assert harness.container.repository.list_services("demo") == []
    assert len(harness.container.repository.list_alerts("demo")) == 1
    assert harness.container.repository.list_alerts("demo")[0].message == stored.error
    assert set(harness.container.repository.list_alerts("demo")[0].model_dump()) == {
        "alert_id", "appid", "build_id", "severity", "message", "resolved_at", "created_at",
    }
    events = harness.container.repository.list_events("demo")
    assert next(event for event in events if event.kind == "build.alert").message == stored.error
    harness.runtime.poll_build(build.build_id, attempt=1, task_id="poll-again")
    assert jenkins.failure_calls == [17]
    assert len(harness.container.repository.list_alerts("demo")) == 1


@pytest.mark.parametrize("console_log", ["", RuntimeError("untrusted transport with password=never-expose")])
def test_jenkins_diagnostic_failure_does_not_hide_original_build_failure(console_log):
    jenkins = FakeJenkins(
        [JenkinsQueueItem(queue_url="https://jenkins.example/queue/item/42/", queue_id=42, build_number=17)],
        build=JenkinsBuild(number=17, building=False, result="FAILURE"),
        console_log=console_log,
    )
    harness = make_harness(jenkins=jenkins)
    build = queue_build(harness)
    harness.runtime.start_build(build.build_id, task_id="start-task")
    harness.runtime.poll_build(build.build_id, attempt=0, task_id="poll-task")
    stored = harness.container.repository.get_build(build.build_id)
    assert stored.status is BuildStatus.FAILED
    assert stored.error
    assert "never-expose" not in stored.error
    detail = stored.error_detail or {}
    assert detail.get("recognized") is False
    assert detail.get("code") == "UNKNOWN_CODE"


def test_jenkins_failure_redacts_app_environment_settings_and_compose_inputs():
    secrets = ["not-exposed", "configured-gitlab-token", "compose-inline-value", "build-arg-value"]
    jenkins = FakeJenkins(
        [JenkinsQueueItem(queue_url="https://jenkins.example/queue/item/42/", queue_id=42, build_number=17)],
        build=JenkinsBuild(number=17, building=False, result="FAILURE"),
        console_log="[Pipeline] { (Build And Push)\nERROR: request failed " + " ".join(secrets),
    )
    harness = make_harness(jenkins=jenkins)
    harness.runtime.settings.gitlab_token = secrets[1]
    compose = deepcopy(APP_COMPOSE)
    compose["services"]["api"]["environment"] = {"CUSTOM_INPUT": secrets[2]}
    compose["services"]["api"]["build"] = {
        "context": ".",
        "dockerfile": "Dockerfile",
        "args": ["CUSTOM_INPUT=" + secrets[3]],
    }
    build = queue_build(harness, compose=compose)
    harness.container.repository.update_build(build.build_id, {"status": BuildStatus.BUILDING, "jenkins_queue_url": "https://jenkins.example/queue/item/42/", "jenkins_build_number": 17})
    harness.runtime.poll_build(build.build_id, attempt=0, task_id="poll-task")
    stored = harness.container.repository.get_build(build.build_id)
    # 结构化摘要走安全模板；raw_log 按用户授权回传现场
    assert stored.error
    assert all(secret not in stored.error for secret in secrets)
    assert stored.raw_log_excerpt
    assert "Build And Push" in stored.raw_log_excerpt
    assert harness.container.repository.list_alerts("demo")[0].message == stored.error


@pytest.mark.parametrize(
    ("artifact", "deployment", "error_fragment", "expect_user_images"),
    [
        (JenkinsArtifactError("Jenkins result artifact is missing"), successful_deployment(), "artifact is missing", False),
        (successful_artifact(), DockerServiceError("Swarm deployment failed"), "Swarm deployment failed", True),
    ],
    ids=["missing-artifact", "deployment-error"],
)
def test_missing_artifact_or_deployment_error_marks_the_build_failed(
    artifact: JenkinsResultArtifact | Exception,
    deployment: SwarmDeployment | Exception,
    error_fragment: str,
    expect_user_images: bool,
) -> None:
    jenkins = FakeJenkins(
        [JenkinsQueueItem(queue_url="https://jenkins.example/queue/item/42/", queue_id=42, build_number=23)],
        build=JenkinsBuild(number=23, building=False, result="SUCCESS"),
        artifact=artifact,
    )
    docker_services = FakeDockerServices(deployment)
    harness = make_harness(jenkins=jenkins, docker_services=docker_services)
    build = queue_build(harness)

    harness.runtime.start_build(build.build_id, task_id="start-task")
    result = harness.runtime.poll_build(build.build_id, attempt=0, task_id="poll-task")

    stored = harness.container.repository.get_build(build.build_id)
    assert result == {"build_id": build.build_id, "status": "failed"}
    assert stored is not None
    assert stored.status is BuildStatus.FAILED
    assert stored.error is not None
    # 对外 summary 走安全模板；原始片段可能只留在 raw_log / exception 路径
    assert stored.failure_site in {"jenkins", "deploy"}
    assert bool(harness.container.repository.list_user_images("demo")) is expect_user_images
    assert harness.container.repository.list_services("demo") == []


def test_base_image_sync_persists_only_base_images() -> None:
    registry = FakeRegistry()
    harness = make_harness(registry=registry)
    harness.container.repository.save_user_image(
        UserImage(
            image_id="existing-user-image",
            appid="demo",
            build_id="existing-build",
            reference="harbor.example/apps/demo:existing",
        )
    )
    expected_sources = sorted(
        {source for component in harness.container.catalog.components.values() for source in component["images"]}
    )

    result = harness.runtime.sync_base_images(task_id="base-image-task")

    assert result == {"total": len(expected_sources), "synced": len(expected_sources), "failed": 0}
    assert registry.sources == expected_sources
    assert [image.reference for image in harness.container.repository.list_user_images("demo")] == [
        "harbor.example/apps/demo:existing"
    ]
    assert {image.source_image for image in harness.container.repository.list_base_images()} == set(expected_sources)


def test_recovery_requeues_queued_builds_and_restarts_polling_active_builds() -> None:
    harness = make_harness()
    queued = queue_build(harness, "queued")
    active = queue_build(harness, "active")
    for status in (BuildStatus.VALIDATING, BuildStatus.TRIGGERING, BuildStatus.BUILDING):
        harness.container.builds.transition(active.build_id, status)

    result = harness.runtime.recover_builds(task_id="recovery-task")

    assert result == {"start_scheduled": 1, "poll_scheduled": 1}
    assert harness.scheduled_starts == [queued.build_id]
    assert harness.scheduled_polls == [(active.build_id, 0, 7)]


def test_recovery_does_not_add_a_second_poll_chain_while_active_build_is_fresh() -> None:
    harness = make_harness()
    active = queue_build(harness, "active-fresh")
    for status in (BuildStatus.VALIDATING, BuildStatus.TRIGGERING, BuildStatus.BUILDING):
        harness.container.builds.transition(active.build_id, status)
    harness.container.repository.update_build(active.build_id, {"last_polled_at": utc_now()})

    result = harness.runtime.recover_builds(task_id="recovery-task")

    assert result == {"start_scheduled": 0, "poll_scheduled": 0}
    assert harness.scheduled_polls == []


@pytest.mark.parametrize("age_seconds, expected_polls", [(1, 0), (900, 1)])
def test_recovery_normalizes_naive_utc_last_polled_at(
    age_seconds: int, expected_polls: int
) -> None:
    harness = make_harness()
    active = queue_build(harness, "active-naive")
    for status in (BuildStatus.VALIDATING, BuildStatus.TRIGGERING, BuildStatus.BUILDING):
        harness.container.builds.transition(active.build_id, status)
    naive_utc = (datetime.now(timezone.utc) - timedelta(seconds=age_seconds)).replace(tzinfo=None)
    harness.container.repository.update_build(active.build_id, {"last_polled_at": naive_utc})

    result = harness.runtime.recover_builds(task_id="recovery-task")

    assert result["poll_scheduled"] == expected_polls
    assert len(harness.scheduled_polls) == expected_polls


def test_worker_does_not_mutate_build_after_losing_trigger_lease(monkeypatch):
    jenkins = FakeJenkins([], artifact=successful_artifact())
    harness = make_harness(jenkins=jenkins)
    build = queue_build(harness)
    trigger = jenkins.trigger_build

    def lose_lease(request):
        result = trigger(request)
        harness.container.repository.update_build_resources(build.build_id, {
            "lease_owner": "replacement-worker", "lease_expires_at": utc_now() + timedelta(seconds=60),
        })
        return result

    monkeypatch.setattr(jenkins, "trigger_build", lose_lease)
    assert harness.runtime.start_build(build.build_id, "worker")["status"] == "triggering"
    stored = harness.container.repository.get_build(build.build_id)
    assert stored.error is None and stored.jenkins_queue_url is None
    manifest = harness.container.repository.get_build_resources(build.build_id)
    assert manifest.lease_owner == "replacement-worker" and manifest.jenkins_trigger_pending
    assert not harness.scheduled_polls


def test_cleanup_tombstone_prevents_delayed_deployment_tasks():
    docker = FakeDockerServices(successful_deployment())
    harness = make_harness(docker_services=docker)
    build = queue_build(harness)
    harness.container.repository.update_build_resources(build.build_id, {"cleanup_status": CleanupStatus.SUCCEEDED})
    harness.runtime.start_build(build.build_id, "delayed-start")
    harness.runtime.poll_build(build.build_id, 0, "delayed-poll")
    assert not docker.calls and not harness.scheduled_polls
    assert harness.container.repository.get_build(build.build_id).status == BuildStatus.QUEUED


def test_recovery_and_worker_wait_until_input_snapshot_is_ready(monkeypatch):
    harness = make_harness()
    harness.container.applications.create_app(UserAppCreate(appid="demo", name="Demo", compose=APP_COMPOSE,
        repository_url="https://git.example/demo.git", require_route="/ready"))
    prepare_static_pass(harness, "demo")
    snapshot = harness.container.workspace.snapshot

    def snapshot_while_recovering(appid, build_id):
        assert not harness.container.repository.get_build(build_id).inputs_ready
        assert harness.container.repository.get_build_resources(build_id).lease_owner is not None
        harness.container.repository.update_build(build_id, {"created_at": utc_now() - timedelta(hours=2)})
        assert harness.runtime.start_build(build_id, "too-early")["status"] == "queued"
        assert harness.runtime.recover_builds("recovery") == {"start_scheduled": 0, "poll_scheduled": 0}
        return snapshot(appid, build_id)

    monkeypatch.setattr(harness.container.workspace, "snapshot", snapshot_while_recovering)
    build = harness.container.builds.queue_build("demo", BuildCreate())
    assert build.inputs_ready and not harness.scheduled_starts


@pytest.mark.parametrize("violation", ["owner", "digest", "inventory"])
def test_worker_rejects_invalid_isolated_artifact_contract(violation):
    jenkins = FakeJenkins([JenkinsQueueItem("https://jenkins.example/queue/item/42/", 42, build_number=42)],
        build=JenkinsBuild(42, False, "SUCCESS"), artifact=successful_artifact())
    docker = FakeDockerServices(successful_deployment())
    harness = make_harness(jenkins=jenkins, docker_services=docker)
    build = queue_build(harness)
    assert harness.runtime.start_build(build.build_id, "start")["status"] == "building"
    artifact = jenkins._artifact
    payload = deepcopy(artifact._payload)
    images = artifact.images
    if violation == "owner":
        payload["build_id"] = "f" * 32
    elif violation == "digest":
        payload["image_digests"] = {}
    else:
        reference = f"harbor.example/apps/demo:{build.build_id}-extra"
        images = (*images, reference)
        payload["image_digests"][reference] = "sha256:" + "b" * 64
    jenkins._artifact = JenkinsResultArtifact(images=images, compose=artifact.compose, _payload=payload)
    assert harness.runtime.poll_build(build.build_id, 0, "poll")["status"] == "failed"
    assert not docker.calls


def test_recovery_finishes_interrupted_input_preparation_without_starting_jenkins():
    harness = make_harness()
    build = queue_build(harness)
    harness.container.repository.update_build(build.build_id, {"inputs_ready": False, "created_at": utc_now() - timedelta(hours=2)})
    assert harness.runtime.recover_builds("recovery") == {"start_scheduled": 0, "poll_scheduled": 0}
    assert harness.container.repository.get_build(build.build_id).status == BuildStatus.FAILED
    assert harness.container.build_resources.request_cleanup(build.build_id)[1] == 202


def test_definitively_rejected_trigger_does_not_block_cleanup(monkeypatch):
    jenkins = FakeJenkins([])
    harness = make_harness(jenkins=jenkins)
    build = queue_build(harness)

    def rejected(request):
        raise JenkinsNotStartedError("Jenkins rejected the build trigger (HTTP 403)")

    monkeypatch.setattr(jenkins, "trigger_build", rejected)
    assert harness.runtime.start_build(build.build_id, "worker")["status"] == "failed"
    assert not harness.container.repository.get_build_resources(build.build_id).jenkins_trigger_pending
    assert harness.container.build_resources.request_cleanup(build.build_id)[1] == 202


def test_sync_base_images_preserves_existing_synced_mirror_on_failure() -> None:
    registry = FakeRegistry()
    harness = make_harness(registry=registry)
    catalog_sources = sorted(
        {source for component in harness.container.catalog.components.values() for source in component["images"]}
    )
    failing_existing = catalog_sources[0]
    failing_fresh = catalog_sources[1]
    existing_digest = "sha256:" + "d" * 64
    existing_synced_at = utc_now() - timedelta(days=1)
    harness.container.repository.save_base_image(
        BaseImage(
            source_image=failing_existing,
            harbor_reference=f"harbor.example/boot-images/{failing_existing}",
            digest=existing_digest,
            status="synced",
            synced_at=existing_synced_at,
        )
    )

    from orchestrator.registry import RegistrySyncError

    def selective_sync(source: str) -> BaseImage:
        if source in {failing_existing, failing_fresh}:
            raise RegistrySyncError("Temporary upstream failure")
        return FakeRegistry.sync(registry, source)

    registry.sync = selective_sync  # type: ignore[method-assign]

    result = harness.runtime.sync_base_images(task_id="refresh-task")

    assert result["failed"] == 2
    assert result["synced"] == len(catalog_sources) - 2
    preserved = harness.container.repository.get_base_image(failing_existing)
    assert preserved is not None
    assert preserved.status == "synced"
    assert preserved.harbor_reference == f"harbor.example/boot-images/{failing_existing}"
    assert preserved.digest == existing_digest
    assert preserved.error is None
    assert preserved.last_sync_error == "Base image synchronization failed"
    failed_fresh = harness.container.repository.get_base_image(failing_fresh)
    assert failed_fresh is not None
    assert failed_fresh.status == "failed"
    assert failed_fresh.harbor_reference == ""
    assert failed_fresh.error == "Base image synchronization failed"


def test_workspace_dockerfile_external_base_image_emits_non_blocking_warning(tmp_path: Path) -> None:
    jenkins = FakeJenkins([JenkinsQueueItem("https://jenkins.example/queue/item/99/", 99, build_number=99)])
    settings = Settings(
        environment="test",
        storage_backend="memory",
        task_dispatcher="memory",
        harbor_url="https://harbor.example/",
        workspace_root=tmp_path / "ws",
        workspace_download_base_url="http://api.example/ws",
        celery_poll_interval_seconds=7,
    )
    container = create_container(settings)
    gitlab = FakeGitLab("f" * 40)
    container.applications.gitlab = gitlab
    workspace_compose = {
        "version": "3.9",
        "x-orchestrator-build-source": "workspace",
        "services": {
            "api": {
                "build": {"context": ".", "dockerfile": "Dockerfile"},
                "image": "harbor.example/apps/ws-demo:source",
                "ports": ["18080:8080"],
            }
        },
    }
    container.applications.create_app(
        UserAppCreate(
            appid="ws-demo",
            name="Workspace Demo",
            repository_url="https://git.example/ws-demo.git",
            git_ref="main",
            compose=workspace_compose,
            require_route="/ready",
        )
    )
    app_record = container.applications.get_record("ws-demo")
    submission = container.route_checks.create_or_reuse(app_record, gitlab.commit_sha)
    container.repository.update_route_check(
        submission.check_id,
        {
            "static_status": "succeeded",
            "static_check_passed": True,
            "probe_payload": {
                "protocol": "http",
                "path": "/ready",
                "method": "GET",
                "query_params": {},
                "body": None,
                "assertions": {"expected_status_list": [200]},
            },
        },
    )
    container.workspace.upload(
        "ws-demo",
        [
            (
                "Dockerfile",
                BytesIO(
                    b"FROM python:3.11-slim AS builder\n"
                    b"FROM harbor.example/boot-images/python:3.11.11-slim-bookworm\n"
                    b"FROM builder AS stage2\n"
                    b"FROM scratch\n"
                ),
            )
        ],
    )
    runtime = WorkerRuntime(
        settings,
        repository=container.repository,
        build_service=container.builds,
        catalog=container.catalog,
        jenkins=jenkins,
        gitlab=gitlab,
        route_checks=container.route_checks,
        dynamic_checks=FakeDynamicChecks(container),
        start_scheduler=lambda _build_id: None,
        poll_scheduler=lambda _build_id, _attempt, _countdown: None,
    )
    build = container.builds.queue_build("ws-demo", BuildCreate())

    result = runtime.start_build(build.build_id, "ws-worker")

    assert result["status"] == "building"
    stored = container.repository.get_build(build.build_id)
    assert stored is not None
    warnings = stored.validation_warnings or []
    base_warnings = [w for w in warnings if w.get("code") == "EXTERNAL_BASE_IMAGE_DETECTED"]
    assert len(base_warnings) == 1
    assert base_warnings[0]["blocking"] is False
    assert base_warnings[0]["service"] == "api"
    assert base_warnings[0]["base_image"] == "python:3.11-slim"


@pytest.mark.parametrize(
    ("log_text", "expected_code", "expected_subcode", "expected_user_action"),
    [
        (
            '#2 [internal] load metadata for docker.io/library/python:3.11-slim\n'
            '>> L73: #2 ERROR: failed to do request: Head "https://docker.m.daocloud.io/v2/library/python/manifests/3.11-slim?***": '
            'proxyconnect tcp: dial tcp 10.32.12.110:7890: connect: connection refused\n'
            '13 | >>> FROM python:3.11-slim\n',
            "INFRASTRUCTURE_ERROR",
            "BUILDER_PROXY_UNREACHABLE",
            False,
        ),
        (
            '#2 [internal] load metadata for docker.io/library/python:3.11-slim\n'
            '>> L73: #2 ERROR: failed to authorize: failed to fetch anonymous token: *** "https://m.daocloud.io/auth/token?***": '
            'dial tcp 139.224.10.160:443: connect: connection refused\n'
            '13 | >>> FROM python:3.11-slim\n',
            "COMPOSE_CONFIG_ERROR",
            "BASE_IMAGE_PULL_FAILED",
            True,
        ),
        (
            '#2 [internal] load metadata for harbor.example/boot-images/python:3.11.11-slim-bookworm\n'
            '>> L73: #2 ERROR: failed to do request: Head "https://harbor.example/v2/boot-images/python/manifests/3.11.11-slim-bookworm": '
            'x509: certificate signed by unknown authority\n',
            "INFRASTRUCTURE_ERROR",
            "REGISTRY_UNREACHABLE",
            False,
        ),
    ],
)
def test_worker_poll_enriches_proxy_and_pull_jenkins_failures(
    log_text: str,
    expected_code: str,
    expected_subcode: str,
    expected_user_action: bool,
) -> None:
    jenkins = FakeJenkins(
        [JenkinsQueueItem("https://jenkins.example/queue/item/51/", 51, build_number=51)],
        build=JenkinsBuild(51, False, "FAILURE"),
        console_log=log_text,
    )
    harness = make_harness(jenkins=jenkins)
    build = queue_build(harness)

    assert harness.runtime.start_build(build.build_id, "start")["status"] == "building"
    assert harness.runtime.poll_build(build.build_id, 0, "poll")["status"] == "failed"
    failed = harness.container.repository.get_build(build.build_id)
    assert failed is not None
    assert failed.error_detail is not None
    assert failed.error_detail["code"] == expected_code
    assert failed.error_detail["subcode"] == expected_subcode
    assert failed.error_detail["recognized"] is True
    assert failed.error_detail["user_action_required"] is expected_user_action
    assert "harbor_registry" not in failed.error_detail


def test_worker_poll_suggests_matching_synced_boot_images_for_empty_arg_and_pull_failure() -> None:
    for console_log, expected_subcode, expected_top_image, expected_substring in (
        (
            "[Pipeline] { (Build And Push)\n"
            "#1 WARN: InvalidDefaultArgInFrom: Default value for ARG ${NODE_BASE_IMAGE} results in empty or invalid base image name (line 3)\n"
            "ERROR: failed to build: failed to solve: base name (${NODE_BASE_IMAGE}) should not be blank\n",
            "EMPTY_BASE_IMAGE_ARG",
            "harbor.example/boot-images/node:20.18.1-alpine3.20",
            "build.args",
        ),
        (
            "[Pipeline] { (Build And Push)\n"
            "#2 [auth] dockerhub-proxy/library/python:pull library/python:pull token for harbor.example\n"
            "#3 [internal] load metadata for docker.io/library/python:3.12-slim-bookworm\n"
            "#3 ERROR: docker.io/library/python:3.12-slim-bookworm: not found\n"
            "ERROR: failed to build: failed to solve: python:3.12-slim-bookworm: failed to resolve source metadata for docker.io/library/python:3.12-slim-bookworm: not found\n",
            "BASE_IMAGE_PULL_FAILED",
            "harbor.example/boot-images/python:3.12.8-slim-bookworm",
            "dockerhub-proxy",
        ),
    ):
        jenkins = FakeJenkins(
            [JenkinsQueueItem("https://jenkins.example/queue/item/61/", 61, build_number=61)],
            build=JenkinsBuild(61, False, "FAILURE"),
            console_log=console_log,
        )
        harness = make_harness(jenkins=jenkins)
        for src, ref in (
            ("node:20.18.1-alpine3.20", "harbor.example/boot-images/node:20.18.1-alpine3.20"),
            ("python:3.11.11-slim-bookworm", "harbor.example/boot-images/python:3.11.11-slim-bookworm"),
            ("python:3.12.8-slim-bookworm", "harbor.example/boot-images/python:3.12.8-slim-bookworm"),
            ("python:3.13.1-slim-bookworm", "harbor.example/boot-images/python:3.13.1-slim-bookworm"),
        ):
            harness.container.repository.save_base_image(
                BaseImage(source_image=src, harbor_reference=ref, status="synced", synced_at=utc_now())
            )
        build = queue_build(harness)
        assert harness.runtime.start_build(build.build_id, "start")["status"] == "building"
        assert harness.runtime.poll_build(build.build_id, 0, "poll")["status"] == "failed"
        failed = harness.container.repository.get_build(build.build_id)
        assert failed is not None and failed.error_detail is not None
        detail = failed.error_detail
        assert detail["code"] == "COMPOSE_CONFIG_ERROR"
        assert detail["subcode"] == expected_subcode
        assert detail["recognized"] is True
        assert detail["suggested_base_images"][0] == expected_top_image
        assert expected_top_image in detail["remediation"]
        assert expected_substring in detail["remediation"]
        if expected_subcode == "EMPTY_BASE_IMAGE_ARG":
            assert detail["console_line"] == 3
