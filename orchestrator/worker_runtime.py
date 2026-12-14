"""Durable Celery worker orchestration for builds and base images.

The runtime keeps external clients injectable so the full lifecycle can be
tested without contacting GitLab, Jenkins, Harbor, or a Docker daemon.  It
only exchanges identifiers through Celery; all meaningful state is persisted
through the configured repository.
"""

from __future__ import annotations

from copy import deepcopy
import hashlib
import re
import socket
import time
from contextvars import ContextVar
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from jose import jwt

from orchestrator.config import Settings, get_settings
from orchestrator.docker_services import DockerServiceError, DockerSwarmAdapter
from orchestrator.gitlab import GitLabError, GitLabHttpAdapter
from orchestrator.jenkins import JenkinsBuildRequest, JenkinsBuildState, JenkinsError, JenkinsHttpAdapter, JenkinsNotStartedError
from orchestrator.jenkins_diagnostics import (
    DEFAULT_EXCERPT_MAX_CHARS,
    DEFAULT_SUMMARY_MAX_CHARS,
    failure_logs_payload,
    redact_console,
    structured_failure,
    FAILURE_SITE_PRECHECK,
    FAILURE_SITE_VALIDATING,
    FAILURE_SITE_TRIGGERING,
    FAILURE_SITE_JENKINS,
    FAILURE_SITE_POLL_TIMEOUT,
    FAILURE_SITE_DEPLOY,
    FAILURE_SITE_DYNAMIC_CHECK,
    FAILURE_SITE_WORKER,
)
from orchestrator.models import BaseImage, BuildJob, BuildResources, BuildStatus, CleanupStatus, EventLevel, ResourceState, UserAppRecord, UserImage, utc_now
from orchestrator.naming import NamingError, external_namespace, is_docker_repository_component, validate_image_repository
from orchestrator.registry import DockerRegistrySynchronizer, RegistrySyncError
from orchestrator.services import BuildInputError, BuildService, NotFoundError
from orchestrator.templates import TemplateCatalog, TemplateError
from orchestrator.workspaces import ComposeConfigError, WorkspaceError, WorkspaceStore
from orchestrator.compose_validator import ComposeEnvironmentValidator, format_validation_error
from orchestrator.build_resources import build_lease, ResourceConflict


_SYSTEM_APPID = "_system"
_TERMINAL_STATUSES = {BuildStatus.SUCCEEDED, BuildStatus.FAILED, BuildStatus.CANCELLED}
_COMPOSE_VARIABLE = re.compile(
    r"\$\$|\$\{(?P<braced>[A-Za-z_][A-Za-z0-9_]*)(?:(?P<operator>:-|:\?|\-|\?)(?P<default>[^}]*))?\}"
    r"|\$(?P<bare>[A-Za-z_][A-Za-z0-9_]*)"
)


class WorkerRuntime:
    """Advance build records through the Jenkins and Docker lifecycle."""

    def __init__(
        self,
        settings: Settings,
        *,
        repository: Any | None = None,
        build_service: BuildService | None = None,
        catalog: TemplateCatalog | None = None,
        gitlab: Any | None = None,
        jenkins: Any | None = None,
        registry: Any | None = None,
        docker_services: Any | None = None,
        route_checks: Any | None = None,
        dynamic_checks: Any | None = None,
        start_scheduler: Callable[[str], Any] | None = None,
        poll_scheduler: Callable[[str, int, int], Any] | None = None,
    ) -> None:
        self.settings = settings
        self._repository = repository
        self._build_service = build_service
        self._catalog = catalog
        self._gitlab = gitlab
        self._jenkins = jenkins
        self._registry = registry
        self._docker_services = docker_services
        self._route_checks = route_checks
        self._dynamic_checks = dynamic_checks
        self._start_scheduler = start_scheduler
        self._poll_scheduler = poll_scheduler
        self.workspace = WorkspaceStore.from_settings(settings)
        self._operation_tracker = ContextVar("build_resource_tracker", default=None)

    def _ensure_dependencies(self) -> None:
        if self._repository is not None and self._build_service is not None and self._catalog is not None:
            return
        from orchestrator.container import create_container

        container = create_container(self.settings)
        self._repository = container.repository
        self._build_service = container.builds
        self._catalog = container.catalog
        if self._route_checks is None:
            self._route_checks = container.route_checks
        if self._dynamic_checks is None:
            self._dynamic_checks = container.dynamic_checks

    @property
    def repository(self):
        self._ensure_dependencies()
        return self._repository

    @property
    def builds(self) -> BuildService:
        self._ensure_dependencies()
        return self._build_service

    @property
    def catalog(self) -> TemplateCatalog:
        self._ensure_dependencies()
        return self._catalog

    @property
    def route_checks(self):
        self._ensure_dependencies()
        if self._route_checks is None:
            self._route_checks = self._build_service.route_checks
        if self._route_checks is None:
            from orchestrator.route_checks import BUILD_GATE_ERROR

            raise BuildInputError(BUILD_GATE_ERROR)
        return self._route_checks

    @property
    def dynamic_checks(self):
        self._ensure_dependencies()
        if self._dynamic_checks is None:
            from orchestrator.container import create_container

            container = create_container(
                self.settings, repository=self.repository,
                dispatcher=self.builds.dispatcher, catalog=self.catalog,
            )
            self._dynamic_checks = container.dynamic_checks
        resources = getattr(self._dynamic_checks, "resources", None)
        if resources is not None:
            # Cleanup must verify the same Jenkins execution used to build.
            # This also keeps injected clients consistent in integration tests.
            resources.jenkins_factory = self._jenkins_adapter
        return self._dynamic_checks

    def _gitlab_adapter(self):
        if self._gitlab is None and self.settings.gitlab_url:
            self._gitlab = GitLabHttpAdapter.from_settings(self.settings)
        return self._gitlab

    def _jenkins_adapter(self):
        if self._jenkins is None:
            self._jenkins = JenkinsHttpAdapter.from_settings(self.settings)
        return self._jenkins

    def _registry_adapter(self):
        if self._registry is None:
            self._registry = DockerRegistrySynchronizer.from_settings(self.settings)
        return self._registry

    def _docker_services_adapter(self):
        if self._docker_services is None:
            self._docker_services = DockerSwarmAdapter.from_settings(self.settings)
        return self._docker_services

    def start_build(self, build_id: str, task_id: str | None) -> dict[str, str]:
        return self._run_build_operation(build_id, lambda: self._start_build(build_id, task_id))

    def poll_build(self, build_id: str, attempt: int, task_id: str | None) -> dict[str, str]:
        return self._run_build_operation(build_id, lambda: self._poll_build(build_id, attempt, task_id))

    def static_route_check(self, check_id: str, generation: int | None = None) -> dict[str, Any]:
        return self.route_checks.execute_static(check_id, generation)

    def dynamic_route_check(self, build_id: str, run_id: str | None = None) -> dict[str, str]:
        def execute() -> dict[str, str]:
            current = self.builds.get_build(build_id)
            if run_id is not None and current.dynamic_run_id != run_id:
                return _result(current)
            if current.status is not BuildStatus.DEPLOYING:
                return _result(current)
            try:
                return self._complete_dynamic_deployment(current)
            except Exception as exc:
                return _result(self._fail(current, exc, "Dynamic route check failed"))

        return self._run_build_operation(build_id, execute)

    def recover_route_checks(self) -> dict[str, int]:
        return {**self.route_checks.recover(), **self.dynamic_checks.recover()}

    def _run_build_operation(self, build_id: str, operation: Callable) -> dict[str, str]:
        try:
            build = self.builds.get_build(build_id)
            if build.status in _TERMINAL_STATUSES or not build.inputs_ready:
                return _result(build)
            self.repository.ensure_build_resources(BuildResources(build_id=build_id, appid=build.appid, ownership_version=0))
            with build_lease(self.repository, build_id, [CleanupStatus.NOT_STARTED]) as tracker:
                if tracker is None:
                    return _result(self.builds.get_build(build_id))
                token = self._operation_tracker.set(tracker)
                try:
                    tracker.guard()
                    return operation()
                except ResourceConflict:
                    try:
                        tracker.guard()
                    except ResourceConflict:
                        return _result(self.builds.get_build(build_id))
                    raise
                finally:
                    self._operation_tracker.reset(token)
        finally:
            # Both request_cleanup and the cleanup runner need their own
            # lease. Never run teardown inside the deployment lease, even on
            # an exception or a delayed task for an already failed build.
            self._teardown_if_required(build_id)

    def _teardown_if_required(self, build_id: str) -> None:
        build = self.repository.get_build(build_id)
        if build is None or not build.teardown_required:
            return
        manifest = self.repository.get_build_resources(build_id)
        if (manifest is not None and manifest.lease_owner and manifest.lease_expires_at
                and self._utc_aware_datetime(manifest.lease_expires_at) > utc_now()):
            return
        try:
            self.dynamic_checks.teardown(build_id, cleanup=self.cleanup_build)
        except Exception:
            # The failure remains durable and recoverable, without replacing
            # the actual route diagnosis or leaking an adapter exception.
            self.repository.update_build(build_id, {"teardown_required": True,
                "teardown_status": "partial_failed", "updated_at": utc_now()})

    def _guard_operation(self) -> None:
        tracker = self._operation_tracker.get()
        if tracker is not None:
            tracker.guard()

    def _start_build(self, build_id: str, task_id: str | None) -> dict[str, str]:
        """Validate input, trigger Jenkins once, and schedule a durable poll."""

        build = self.builds.get_build(build_id)
        if build.status in _TERMINAL_STATUSES:
            return _result(build)
        app = self._application(build)
        compose = build.compose_snapshot if build.compose_snapshot is not None else app.compose

        try:
            self._guard_operation()
            if build.celery_task_id is None and task_id:
                build = self.repository.update_build(build_id, {"celery_task_id": task_id, "updated_at": utc_now()}) or build
            if build.status is BuildStatus.QUEUED:
                build = self.builds.transition(build_id, BuildStatus.VALIDATING)

            if build.status is BuildStatus.VALIDATING:
                try:
                    runtime_compose = self._workspace_compose(build, compose)
                except ComposeConfigError as exc:
                    if not getattr(exc, "raw_log_excerpt", None):
                        config_path = getattr(exc, "config_path", None) or "compose"
                        exc.raw_log_excerpt = f"[validating] {config_path}: {redact_console(str(exc), self._jenkins_sensitive_values(build))}"
                    raise
                except WorkspaceError as exc:
                    msg = redact_console(str(exc), self._jenkins_sensitive_values(build))
                    raise BuildInputError(
                        msg,
                        error_detail={
                            "code": "COMPOSE_CONFIG_ERROR",
                            "subcode": "INVALID_COMPOSE_CONFIG",
                            "failure_site": "validating",
                            "build_id": build_id,
                        },
                        raw_log_excerpt=f"[validating] compose: {msg}",
                    ) from exc
                # Use _application() to get snapshot environment (via build_resources if ownership_version==1)
                app_with_snapshot = self._application(build)
                application_environment = self.builds.application_service.secret_box.decrypt_environment(app_with_snapshot.environment_ciphertext)
                
                # Batch validate environment variables (async defense-in-depth)
                missing_vars = ComposeEnvironmentValidator.validate(runtime_compose, application_environment)
                if missing_vars:
                    error_detail = format_validation_error(missing_vars)
                    error_detail["failure_site"] = "validating"
                    error_detail["build_id"] = build_id
                    summary = error_detail.get("summary", "Compose配置缺失必需的环境变量")
                    raise BuildInputError(
                        summary,
                        error_detail=error_detail,
                        raw_log_excerpt=f"[validating] services.environment: {summary}",
                    )
                
                runtime_compose = self._resolve_application_environment(runtime_compose, application_environment)
                self._validate_source_compose(runtime_compose)
                warnings: list[dict[str, Any]] = []
                if self._isolated(build):
                    try:
                        docker_warnings = self._docker_validation_adapter().validate_build_compose(
                            runtime_compose,
                            environment=application_environment,
                        )
                        # 存储非阻断warnings到build
                        if docker_warnings:
                            warnings.extend(docker_warnings)
                    except DockerServiceError as exc:
                        # DockerServiceError可能携带error_detail（如external stateful endpoint）
                        # 确保error_detail被保留并enriched
                        error_detail = getattr(exc, "error_detail", None)
                        raw_excerpt = getattr(exc, "raw_log_excerpt", None)
                        if error_detail:
                            detail = {**error_detail, "failure_site": "validating", "build_id": build_id}
                            raise BuildInputError(str(exc), error_detail=detail, raw_log_excerpt=raw_excerpt) from exc
                        raise
                    if any(len(f"{build.build_id}-{name}") > 128 for name in compose["services"]):
                        msg = "Build-exclusive image tags must fit Docker's 128-character limit"
                        raise BuildInputError(
                            msg,
                            error_detail={
                                "code": "COMPOSE_CONFIG_ERROR",
                                "subcode": "INVALID_COMPOSE_CONFIG",
                                "config_path": "services",
                                "failure_site": "validating",
                                "build_id": build_id,
                            },
                            raw_log_excerpt=f"[validating] services: {msg}",
                        )
                dockerfile_warnings = self._workspace_dockerfile_warnings(build, runtime_compose)
                if dockerfile_warnings:
                    warnings.extend(dockerfile_warnings)
                if warnings:
                    self.repository.update_build(
                        build_id,
                        {"validation_warnings": warnings},
                    )
                build_source = self.workspace.build_source(compose)
                if build_source == "git" and not app.repository_url and any(service.get("build") is not None for service in compose["services"].values()):
                    msg = "A repository_url is required for git builds; use x-orchestrator-build-source: workspace for uploaded sources"
                    raise BuildInputError(
                        msg,
                        error_detail={
                            "code": "COMPOSE_CONFIG_ERROR",
                            "subcode": "INVALID_COMPOSE_CONFIG",
                            "config_path": "x-orchestrator-build-source",
                            "failure_site": "validating",
                            "build_id": build_id,
                        },
                        raw_log_excerpt=f"[validating] x-orchestrator-build-source: {msg}",
                    )
                self.builds.record_event(app.appid, build_id, "build.compose_validated", "Build compose input validated")
                git_ref = build.git_ref
                gitlab = self._gitlab_adapter()
                if gitlab is not None and app.repository_url and build_source != "workspace" and build.git_commit_sha is None:
                    resolved = gitlab.validate_repository_ref(app.repository_url, build.git_ref)
                    self._guard_operation()
                    git_ref = resolved.commit_sha
                    build = self.repository.update_build(
                        build_id,
                        {"git_commit_sha": resolved.commit_sha, "updated_at": utc_now()},
                    ) or build
                    self.builds.record_event(
                        app.appid,
                        build_id,
                        "build.gitlab_ref_validated",
                        "GitLab repository reference validated",
                        git_ref=build.git_ref,
                        commit_sha=resolved.commit_sha,
                    )
                git_ref = build.git_commit_sha or git_ref
                self._guard_operation()
                build = self.builds.transition(build_id, BuildStatus.TRIGGERING)
            else:
                git_ref = build.git_commit_sha or build.git_ref

            if build.status is BuildStatus.TRIGGERING and not build.jenkins_queue_url:
                tracker = self._operation_tracker.get()
                tracker.guard()
                manifest = self.repository.get_build_resources(build_id)
                if manifest.jenkins_trigger_pending:
                    raise BuildInputError("Jenkins trigger outcome is unknown; verify external execution before retrying")
                if self._isolated(build):
                    for name in compose["services"]:
                        tracker.record("registry_image", f"{self._image_repository(app.appid)}:{build.build_id}-{name}", target="harbor")
                # Push-model invariant: Jenkins receives environment={} only.
                # Decrypted secrets stay in Worker memory for validating/deploying.
                request = JenkinsBuildRequest(
                    appid=app.appid,
                    repository_url=app.repository_url,
                    git_ref=git_ref,
                    environment={},
                    compose=compose or {},
                    image_repository=self._image_repository(app.appid),
                    workspace_archive_url=self._workspace_archive_url(build, compose),
                    workspace_archive_sha256=build.workspace_archive_sha256 or "",
                    workspace_archive_token=self._workspace_archive_token(build),
                    build_id=build.build_id if self._isolated(build) else "",
                )
                request.as_parameters()
                jenkins = self._jenkins_adapter()
                tracker.guard()
                # Queue-time validation is insufficient: configuration, role
                # version, cache deletion, or a forced generation can change
                # before a worker consumes this message.
                current = self.builds.get_build(build_id)
                current_app = self.repository.get_app(current.appid)
                if current_app is None:
                    raise NotFoundError("Application for build was not found")
                self.route_checks.verify_build_gate(current, current_app)
                tracker.guard()
                self.repository.update_build_resources(build_id, {"jenkins_trigger_pending": True}, {"lease_owner": tracker.owner})
                try:
                    queued = jenkins.trigger_build(request)
                except JenkinsNotStartedError:
                    tracker.guard()
                    self.repository.update_build_resources(build_id, {"jenkins_trigger_pending": False}, {"lease_owner": tracker.owner})
                    raise
                tracker.guard()
                build = self.repository.update_build(
                    build_id,
                    {"jenkins_queue_url": queued.queue_url, "updated_at": utc_now()},
                ) or build
                self.repository.update_build_resources(build_id, {"jenkins_trigger_pending": False}, {"lease_owner": tracker.owner})
                self.builds.record_event(
                    app.appid,
                    build_id,
                    "build.jenkins_triggered",
                    "Jenkins build triggered",
                    queue_id=queued.queue_id,
                )

            if build.status is BuildStatus.TRIGGERING:
                self._guard_operation()
                build = self.builds.transition(build_id, BuildStatus.BUILDING)
            if build.status in {BuildStatus.BUILDING, BuildStatus.DEPLOYING}:
                self._schedule_poll(build_id, 0)
            return _result(build)
        except Exception as exc:
            failed = self._fail(build, exc, "Build validation or Jenkins trigger failed")
            return _result(failed)

    def _poll_build(self, build_id: str, attempt: int, task_id: str | None) -> dict[str, str]:
        """Poll Jenkins or resume deployment after a worker retry/restart."""

        build = self.builds.get_build(build_id)
        if build.status in _TERMINAL_STATUSES:
            return _result(build)
        self._guard_operation()
        if build.status is not BuildStatus.DEPLOYING and attempt >= self.settings.celery_max_poll_attempts:
            detail, excerpt, logs, site = structured_failure(
                failure_site=FAILURE_SITE_POLL_TIMEOUT,
                summary="Jenkins build polling exceeded the configured limit",
                build_id=build_id,
                stage=build.status.value if build.status else None,
                extra={"poll_attempt": attempt, "source": "poll_timeout"},
            )
            return _result(
                self.builds.fail(
                    build_id,
                    "Jenkins build polling exceeded the configured limit",
                    error_detail=detail,
                    raw_log_excerpt=excerpt,
                    failure_logs=logs,
                    failure_site=site,
                )
            )
        if build.status in {BuildStatus.QUEUED, BuildStatus.VALIDATING, BuildStatus.TRIGGERING}:
            return self._start_build(build_id, task_id)

        try:
            if build.status is BuildStatus.DEPLOYING:
                return self._resume_deployment(build)
            if not build.jenkins_queue_url:
                raise JenkinsError("Jenkins queue reference is missing")

            build_number = build.jenkins_build_number
            if build_number is None:
                queue = self._jenkins_adapter().get_queue_item(build.jenkins_queue_url)
                self._guard_operation()
                if queue.cancelled:
                    raise JenkinsError("Jenkins build was cancelled")
                if queue.build_number is None:
                    self.repository.update_build(build_id, {"last_polled_at": utc_now(), "updated_at": utc_now()})
                    self._schedule_poll(build_id, attempt + 1)
                    return _result(build)
                build_number = queue.build_number
                build = self.repository.update_build(
                    build_id,
                    {"jenkins_build_number": build_number, "last_polled_at": utc_now(), "updated_at": utc_now()},
                ) or build
                self.builds.record_event(
                    build.appid,
                    build_id,
                    "build.jenkins_started",
                    "Jenkins assigned a build number",
                    jenkins_build_number=build_number,
                )

            current = self._jenkins_adapter().get_build(build_number)
            self._guard_operation()
            self.repository.update_build(build_id, {"last_polled_at": utc_now(), "updated_at": utc_now()})
            if current.state is JenkinsBuildState.BUILDING or current.state is JenkinsBuildState.UNKNOWN:
                self._schedule_poll(build_id, attempt + 1)
                return _result(build)
            if current.state is not JenkinsBuildState.SUCCEEDED:
                fail_message, fail_detail, fail_excerpt, fail_logs = self._jenkins_failure_diagnostic(
                    build, current.number, current.result
                )
                if isinstance(fail_detail, dict):
                    fail_detail = {**fail_detail, "failure_site": FAILURE_SITE_JENKINS}
                raise JenkinsError(
                    fail_message,
                    error_detail=fail_detail,
                    raw_log_excerpt=fail_excerpt,
                    failure_logs=fail_logs,
                    failure_site=FAILURE_SITE_JENKINS,
                )
            return self._complete_deployment(build, current.number)
        except Exception as exc:
            failed = self._fail(build, exc, "Build polling or deployment failed")
            return _result(failed)

    def sync_base_images(self, task_id: str | None) -> dict[str, int]:
        """Mirror every distinct pinned catalog image and persist every outcome."""

        sources = sorted({image for component in self.catalog.components.values() for image in component["images"]})
        results = {"total": len(sources), "synced": 0, "failed": 0}
        try:
            registry = self._registry_adapter()
        except Exception as exc:
            for source in sources:
                self._save_base_image_failure(source, exc, "Base image synchronization is not configured", task_id)
                results["failed"] += 1
            return results

        for source in sources:
            try:
                outcome = registry.sync(source)
            except Exception as exc:
                self._save_base_image_failure(source, exc, "Base image synchronization failed", task_id)
                results["failed"] += 1
                continue
            self.repository.save_base_image(outcome)
            self.builds.record_event(
                _SYSTEM_APPID,
                None,
                "base_image.synced",
                "Base image synchronized",
                source_image=source,
                harbor_reference=outcome.harbor_reference,
                digest=outcome.digest,
                task_id=task_id,
            )
            results["synced"] += 1
        return results

    def recover_builds(self, task_id: str | None) -> dict[str, int]:
        """Requeue non-terminal builds after a worker or broker interruption."""

        results = {"start_scheduled": 0, "poll_scheduled": 0}
        # A recovery tick must not add a second polling chain while the normal
        # chain is still active. Without this lease window, every recovery
        # tick schedules ``attempt=0`` again; the chains then race during
        # deployment and Docker Swarm can reject concurrent service updates.
        stale_after = max(
            float(self.settings.celery_recovery_interval_seconds) * 2,
            float(self.settings.deployment_readiness_timeout_seconds)
            + float(self.settings.celery_poll_interval_seconds) * 2,
            30.0,
        )
        for build in self.repository.list_active_builds():
            if not build.inputs_ready:
                age = (utc_now() - self._utc_aware_datetime(build.created_at)).total_seconds()
                if age >= max(3600, stale_after):
                    self.repository.ensure_build_resources(BuildResources(build_id=build.build_id, appid=build.appid, ownership_version=0))
                    with build_lease(self.repository, build.build_id, [CleanupStatus.NOT_STARTED]) as tracker:
                        current = self.builds.get_build(build.build_id)
                        if tracker is not None and not current.inputs_ready:
                            tracker.guard()
                            self.builds.fail(build.build_id, "Build input snapshot preparation was interrupted; create a new build or clean its private resources")
                continue
            if build.status in {BuildStatus.QUEUED, BuildStatus.VALIDATING, BuildStatus.TRIGGERING}:
                self._schedule_start(build.build_id)
                results["start_scheduled"] += 1
            elif build.status in {BuildStatus.BUILDING, BuildStatus.DEPLOYING}:
                if build.last_polled_at is not None:
                    last_polled_at = self._utc_aware_datetime(build.last_polled_at)
                    age = (utc_now() - last_polled_at).total_seconds()
                    if age < stale_after:
                        continue
                self._schedule_poll(build.build_id, 0)
                results["poll_scheduled"] += 1
        return results

    def cleanup_build(self, build_id: str) -> dict[str, str]:
        from orchestrator.build_resources import BuildCleanupRunner, BuildResourceService

        service = BuildResourceService(self.repository, self.builds.dispatcher, self.workspace, jenkins_factory=self._jenkins_adapter)
        try:
            return BuildCleanupRunner(self.settings, service).run(build_id)
        finally:
            self.dynamic_checks.sync_teardown(build_id)

    def recover_cleanups(self) -> dict[str, int]:
        from orchestrator.build_resources import BuildResourceService

        service = BuildResourceService(self.repository, self.builds.dispatcher, self.workspace, jenkins_factory=self._jenkins_adapter)
        return {"cleanup_scheduled": service.recover()}

    @staticmethod
    def _utc_aware_datetime(value: datetime) -> datetime:
        """Normalize repository timestamps before comparing them with UTC now."""

        if value.tzinfo is None or value.utcoffset() is None:
            # PyMongo returns naive datetimes unless tz_aware is enabled; the
            # repository contract stores those values as UTC.
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    def _application(self, build: BuildJob) -> UserAppRecord:
        app = self.repository.get_app(build.appid)
        if app is None:
            raise NotFoundError("Application for build was not found")
        manifest = self.repository.get_build_resources(build.build_id)
        if manifest is not None and manifest.ownership_version == 1:
            return app.model_copy(update={"repository_url": manifest.repository_url or "", "environment_ciphertext": manifest.environment_ciphertext})
        return app

    def _isolated(self, build: BuildJob) -> bool:
        manifest = self.repository.get_build_resources(build.build_id)
        return manifest is not None and manifest.ownership_version == 1

    def _docker_validation_adapter(self) -> DockerSwarmAdapter:
        return DockerSwarmAdapter.from_settings(self.settings)

    def _complete_deployment(self, build: BuildJob, build_number: int) -> dict[str, str]:
        artifact = self._jenkins_adapter().get_result_artifact(build_number)
        app = self._application(build)
        source = build.compose_snapshot if build.compose_snapshot is not None else app.compose
        self._validate_artifact_topology(source, artifact.compose)
        deployment_compose = self._workspace_compose(build, artifact.compose)
        application_environment = self.builds.application_service.secret_box.decrypt_environment(app.environment_ciphertext)
        deployment_compose = self._resolve_application_environment(deployment_compose, application_environment)
        self._validate_deployment_compose(deployment_compose)
        tracker = self._operation_tracker.get()
        tracker.guard()
        if self._isolated(build):
            if artifact.get("build_id") != build.build_id:
                raise BuildInputError("Jenkins artifact does not match the isolated build; upgrade the pipeline contract")
            if self.workspace.build_source(source) != "workspace" and any(service.get("build") is not None for service in source["services"].values()):
                actual_commit = artifact.get("source", {}).get("actual_commit")
                if not isinstance(actual_commit, str) or not re.fullmatch(r"[a-f0-9]{40}", actual_commit):
                    raise BuildInputError("Jenkins artifact is missing its immutable checkout commit")
                if build.git_commit_sha and build.git_commit_sha != actual_commit:
                    raise BuildInputError("Jenkins checkout commit does not match the frozen build input")
                tracker.guard()
                build = self.repository.update_build(build.build_id, {"git_commit_sha": actual_commit, "updated_at": utc_now()}) or build
            for name, service in deployment_compose["services"].items():
                if service["image"] != f"{self._image_repository(build.appid)}:{build.build_id}-{name}":
                    raise BuildInputError("Jenkins service image does not match its build-exclusive reference")
            for reference in artifact.images:
                if not reference.startswith(self._image_repository(build.appid) + ":" + build.build_id + "-"):
                    raise BuildInputError("Jenkins artifact contains a non-build-exclusive image reference")
                digest = artifact.get("image_digests", {}).get(reference)
                if not isinstance(digest, str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", digest):
                    raise BuildInputError("Jenkins artifact is missing a verified build image digest")
            if set(artifact.images) != {service["image"] for service in deployment_compose["services"].values()}:
                raise BuildInputError("Jenkins artifact image inventory does not match deployment services")
        for reference in artifact.images:
            if self._isolated(build):
                tracker.record("registry_image", reference, target="harbor", state=ResourceState.PRESENT,
                               metadata={"build_id": build.build_id, "digest": artifact.get("image_digests", {}).get(reference)})
            self.repository.save_user_image(
                UserImage(
                    image_id=_image_id(build.build_id, reference),
                    appid=build.appid,
                    build_id=build.build_id,
                    reference=reference,
                )
            )
        if build.status is BuildStatus.BUILDING:
            build = self.builds.transition(build.build_id, BuildStatus.DEPLOYING, images=list(artifact.images))
            self.builds.record_event(
                build.appid,
                build.build_id,
                "build.images_registered",
                "Jenkins build images registered",
                image_count=len(artifact.images),
            )
        elif build.status is not BuildStatus.DEPLOYING:
            return _result(self.builds.get_build(build.build_id))

        adapter = self._docker_services_adapter()
        if self._isolated(build):
            deployment = adapter.deploy_build(build.appid, build.build_id, deployment_compose, tracker)
        else:
            deployment = adapter.deploy(build.appid, deployment_compose)
        tracker.guard()
        records = deployment.to_models(build.build_id)
        for record in records:
            tracker.guard()
            self.repository.save_service(record)
        tracker.guard()
        build = self.repository.update_build(build.build_id, {
            "service_ids": [record.service_id for record in records], "updated_at": utc_now(),
        }) or build
        self._probe_public_ports(deployment)
        return self._complete_dynamic_deployment(build)

    def _complete_dynamic_deployment(self, build: BuildJob) -> dict[str, str]:
        self._guard_operation()
        checked = self.dynamic_checks.execute(build.build_id, guard=self._guard_operation)
        self._guard_operation()
        current = self.builds.get_build(build.build_id)
        if current.status in _TERMINAL_STATUSES or checked.status in _TERMINAL_STATUSES:
            return _result(current)
        if (current.dynamic_check_passed is not True or current.dynamic_status != "succeeded"
                or current.teardown_required):
            return _result(current)
        succeeded = self.builds.transition(build.build_id, BuildStatus.SUCCEEDED)
        self.builds.record_event(
            succeeded.appid,
            succeeded.build_id,
            "build.deployed",
            "Docker Services deployment completed",
            service_count=len(succeeded.service_ids),
        )
        return _result(succeeded)

    def _probe_public_ports(self, deployment: Any) -> None:
        """Confirm configured published TCP ports accept connections.

        This is deliberately enabled only when the test/production settings
        advertise a public host. Internal-only Compose services remain valid,
        while a service that claims an external port cannot be marked
        successful before that port is reachable from the worker network.
        """

        raw_host = self.settings.public_host
        if not isinstance(raw_host, str) or not raw_host.strip():
            return
        host = raw_host.strip().rstrip("/")
        if "://" in host:
            parsed = urlsplit(host)
            host = parsed.hostname or ""
        else:
            host = host.strip("[]")
        if not host:
            raise DockerServiceError("Public host is invalid for deployment readiness checks")

        timeout = float(getattr(self.settings, "deployment_readiness_timeout_seconds", 60))
        interval = float(getattr(self.settings, "deployment_readiness_poll_interval_seconds", 1.0))
        for service in getattr(deployment, "services", ()):
            for port in getattr(service, "ports", ()):
                published = getattr(port, "published_port", None)
                protocol = getattr(port, "protocol", None)
                if published is None or protocol != "tcp":
                    continue
                deadline = time.monotonic() + timeout
                last_error: OSError | None = None
                while True:
                    try:
                        with socket.create_connection((host, int(published)), timeout=min(5.0, max(0.1, timeout))):
                            break
                    except OSError as exc:
                        last_error = exc
                    if time.monotonic() >= deadline:
                        detail = type(last_error).__name__ if last_error is not None else "connection failed"
                        raise DockerServiceError(
                            f"Published port {service.service_name}:{published} is not reachable ({detail})"
                        )
                    time.sleep(min(interval, max(0.01, deadline - time.monotonic())))

    def _resume_deployment(self, build: BuildJob) -> dict[str, str]:
        records = [record for record in self.repository.list_services(build.appid)
                   if record.build_id == build.build_id]
        if build.service_ids or records or build.dynamic_status in {"queued", "running", "succeeded", "failed"}:
            if not build.service_ids and records:
                self._guard_operation()
                build = self.repository.update_build(build.build_id, {
                    "service_ids": [record.service_id for record in records], "updated_at": utc_now(),
                }) or build
            return self._complete_dynamic_deployment(build)
        if build.jenkins_build_number is None:
            raise JenkinsError("Jenkins build number is missing for deployment recovery")
        return self._complete_deployment(build, build.jenkins_build_number)

    def _save_base_image_failure(self, source: str, exc: Exception, fallback: str, task_id: str | None) -> None:
        safe_error = _safe_error(exc, fallback)
        existing_getter = getattr(self.repository, "get_base_image", None)
        existing = existing_getter(source) if callable(existing_getter) else None
        if existing is not None and existing.status == "synced" and existing.harbor_reference:
            outcome = existing.model_copy(
                update={
                    "error": None,
                    "last_sync_error": safe_error,
                    "updated_at": utc_now(),
                }
            )
            self.repository.save_base_image(outcome)
            self.builds.record_event(
                _SYSTEM_APPID,
                None,
                "base_image.sync_degraded",
                "Base image refresh failed; preserved existing Harbor mirror",
                EventLevel.WARNING,
                source_image=source,
                harbor_reference=existing.harbor_reference,
                task_id=task_id,
            )
            return
        outcome = BaseImage(
            source_image=source,
            harbor_reference="",
            status="failed",
            error=safe_error,
            last_sync_error=safe_error,
            synced_at=utc_now(),
        )
        self.repository.save_base_image(outcome)
        self.builds.record_event(
            _SYSTEM_APPID,
            None,
            "base_image.failed",
            "Base image synchronization failed",
            EventLevel.ERROR,
            source_image=source,
            task_id=task_id,
        )

    def _schedule_poll(self, build_id: str, attempt: int) -> None:
        self._guard_operation()
        if self._poll_scheduler is not None:
            self._poll_scheduler(build_id, attempt, self.settings.celery_poll_interval_seconds)
            return
        from orchestrator.celery_app import create_celery_app

        create_celery_app(self.settings).send_task(
            "orchestrator.pipeline.poll_build",
            args=[build_id, attempt],
            queue=self.settings.celery_build_queue,
            countdown=self.settings.celery_poll_interval_seconds,
        )

    def _schedule_start(self, build_id: str) -> None:
        self._guard_operation()
        if self._start_scheduler is not None:
            self._start_scheduler(build_id)
            return
        from orchestrator.celery_app import create_celery_app

        create_celery_app(self.settings).send_task(
            "orchestrator.pipeline.start_build",
            args=[build_id],
            queue=self.settings.celery_build_queue,
        )

    def _image_repository(self, appid: str) -> str:
        if not self.settings.harbor_url:
            raise BuildInputError("Harbor registry URL is required for builds")
        raw = self.settings.harbor_url.strip()
        try:
            parsed = urlsplit(raw if "://" in raw else f"//{raw}")
            # Accessing ``port`` makes urlsplit reject malformed ports such as
            # ``harbor.example:bad`` instead of allowing them to reach Docker.
            parsed.port
        except ValueError as exc:
            raise BuildInputError("Harbor registry URL is invalid") from exc
        if (
            not parsed.netloc
            or parsed.username
            or parsed.password
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
            or "?" in raw
            or "#" in raw
            or (parsed.scheme and parsed.scheme not in {"http", "https"})
        ):
            raise BuildInputError("Harbor registry URL is invalid")
        if not is_docker_repository_component(self.settings.harbor_project):
            raise BuildInputError("Harbor project must be a lowercase Docker repository component")
        try:
            repository = f"{parsed.netloc}/{self.settings.harbor_project}/{external_namespace(appid)}"
            return validate_image_repository(repository)
        except NamingError as exc:
            raise BuildInputError(str(exc)) from exc

    def _workspace_compose(self, build: BuildJob, compose: Any) -> Any:
        self._validate_compose_structure(compose)
        if build.workspace_snapshot is None:
            return compose
        if self._isolated(build):
            return self.workspace.resolve_build_compose(build.appid, build.workspace_snapshot, compose)
        return self.workspace.resolve_compose(build.appid, build.workspace_snapshot, compose)

    def _workspace_archive_url(self, build: BuildJob, compose: Any) -> str:
        if self.workspace.build_source(compose) == "workspace" and not build.workspace_file_count:
            raise BuildInputError("Workspace build source is empty; upload files before creating the build")
        if not build.workspace_file_count and self.workspace.build_source(compose) != "workspace":
            return ""
        base = self.settings.workspace_download_base_url
        if not base or urlsplit(base).scheme not in ("http", "https"):
            raise BuildInputError("ORCHESTRATOR_WORKSPACE_DOWNLOAD_BASE_URL must be reachable from the Jenkins builder")
        if not build.workspace_snapshot:
            raise BuildInputError("Workspace build snapshot is missing; create a new build")
        return f"{base.rstrip('/')}/api/v1/workspace/{build.appid}/builds/{build.build_id}/archive"

    def _workspace_archive_token(self, build: BuildJob) -> str:
        return jwt.encode(
            {"scope": "workspace-download", "appid": build.appid, "build_id": build.build_id,
             "exp": datetime.now(timezone.utc) + timedelta(hours=24)},
            self.settings.jwt_secret, algorithm="HS256",
        )

    @staticmethod
    def _validate_source_compose(compose: Any) -> None:
        """Check delivery fields before contacting GitLab or Jenkins.

        Jenkins consumes ``build`` and produces the final service images.
        Validate the remaining runtime fields without mutating the saved
        source document or requiring those images to exist yet.
        """

        WorkerRuntime._validate_compose_structure(compose)
        runtime_compose = dict(compose)
        runtime_compose["services"] = {
            name: {key: value for key, value in service.items() if key != "build"}
            for name, service in compose["services"].items()
        }
        try:
            DockerSwarmAdapter.validate_compose(runtime_compose, require_images=False)
        except DockerServiceError as exc:
            error_detail = getattr(exc, "error_detail", None)
            if isinstance(error_detail, dict):
                error_detail = {**error_detail, "failure_site": "validating"}
            raise BuildInputError(
                str(exc),
                error_detail=error_detail,
                raw_log_excerpt=getattr(exc, "raw_log_excerpt", None),
            ) from exc

    @staticmethod
    def _validate_compose_structure(compose: Any) -> None:
        if not isinstance(compose, Mapping):
            msg = "Build compose document must be a mapping"
            raise BuildInputError(
                msg,
                error_detail={"code": "COMPOSE_CONFIG_ERROR", "subcode": "INVALID_COMPOSE_CONFIG", "config_path": "compose"},
                raw_log_excerpt=f"[validating] compose: {msg}",
            )
        services = compose.get("services")
        if not isinstance(services, Mapping) or not services:
            msg = "Build compose document must contain services"
            raise BuildInputError(
                msg,
                error_detail={"code": "COMPOSE_CONFIG_ERROR", "subcode": "INVALID_COMPOSE_CONFIG", "config_path": "services"},
                raw_log_excerpt=f"[validating] services: {msg}",
            )
        if not all(isinstance(name, str) and isinstance(service, Mapping) for name, service in services.items()):
            msg = "Build compose services must be named mappings"
            raise BuildInputError(
                msg,
                error_detail={"code": "COMPOSE_CONFIG_ERROR", "subcode": "INVALID_COMPOSE_CONFIG", "config_path": "services"},
                raw_log_excerpt=f"[validating] services: {msg}",
            )

    @staticmethod
    def _validate_deployment_compose(compose: Any, *, source_compose: Any | None = None) -> None:
        try:
            WorkerRuntime._validate_compose_structure(compose)
        except BuildInputError as exc:
            raise BuildInputError(str(exc), raw_log_excerpt=getattr(exc, "raw_log_excerpt", None)) from exc
        services = compose["services"]
        if not all(isinstance(service.get("image"), str) and service["image"].strip() for service in services.values()):
            msg = "Jenkins deployment compose services must define images"
            raise BuildInputError(
                msg,
                raw_log_excerpt=f"[validating] services: {msg}",
            )
        try:
            DockerSwarmAdapter.validate_compose(compose)
            if source_compose is not None:
                WorkerRuntime._validate_artifact_topology(source_compose, compose)
        except DockerServiceError as exc:
            raise BuildInputError(
                str(exc),
                raw_log_excerpt=getattr(exc, "raw_log_excerpt", None) or f"[validating] {exc}",
            ) from exc

    @staticmethod
    def _resolve_application_environment(compose: Any, environment: Mapping[str, str]) -> dict[str, Any]:
        """Expand Compose `${VAR}` placeholders from decrypted app environment.

        Never interpolates secret values into error strings — only variable
        names and optional Compose-authored `${VAR:?hint}` messages appear.
        """

        resolved = deepcopy(compose)
        services = resolved.get("services") if isinstance(resolved, Mapping) else None
        if not isinstance(services, Mapping):
            return resolved

        for service_name, service in services.items():
            if not isinstance(service, Mapping):
                continue
            raw_environment = service.get("environment")
            if raw_environment is None:
                continue
            try:
                entries = DockerSwarmAdapter._environment(raw_environment)
            except DockerServiceError as exc:
                safe_service = service_name if isinstance(service_name, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", service_name) else None
                config_path = f"services.{safe_service}.environment" if safe_service else "environment"
                detail: dict[str, Any] = {
                    "code": "COMPOSE_CONFIG_ERROR",
                    "subcode": "INVALID_COMPOSE_CONFIG",
                    "config_path": config_path,
                }
                if safe_service:
                    detail["service"] = safe_service
                raise BuildInputError(
                    str(exc),
                    error_detail=detail,
                    raw_log_excerpt=f"[validating] {config_path}: {exc}",
                ) from exc
            service_environment: dict[str, str] = {}
            for entry in entries:
                key, value = entry.split("=", 1)

                def replace(match: re.Match[str], *, _service=service_name, _key=key) -> str:
                    if match.group(0) == "$$":
                        return "$"
                    variable = match.group("braced") or match.group("bare")
                    operator = match.group("operator")
                    default = match.group("default") or ""

                    def required_error(*, empty: bool, include_hint: bool = True) -> None:
                        reason = "requires a non-empty" if empty else "references missing"
                        message = (
                            f"Compose service {_service} environment {_key} "
                            f"{reason} application variable {variable}"
                        )
                        # Compose-authored hint only; never append decrypted values.
                        if include_hint and operator in {"?", ":?"} and default.strip():
                            hint = default.strip()
                            if len(hint) > 200:
                                hint = hint[:200] + "…"
                            message = f"{message}: {hint}"
                        safe_svc = _service if isinstance(_service, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", _service) else "service"
                        raise BuildInputError(
                            message,
                            error_detail={
                                "code": "COMPOSE_CONFIG_ERROR",
                                "subcode": "MISSING_ENVIRONMENT_VARIABLES",
                                "missing_variables": [
                                    {
                                        "name": variable,
                                        "reason": "empty" if empty else "missing",
                                        "operator": operator,
                                        "locations": [
                                            {
                                                "service": _service,
                                                "environment_key": _key,
                                                "config_path": f"services.{_service}.environment",
                                            }
                                        ],
                                    }
                                ],
                                "check_scope": "services.environment",
                            },
                            raw_log_excerpt=f"[validating] services.{safe_svc}.environment: {variable} is {'empty' if empty else 'missing'}",
                        )

                    if variable not in environment:
                        if operator in {"-", ":-"}:
                            return default
                        required_error(empty=False, include_hint=operator in {"?", ":?"})
                    value_from_app = environment[variable]
                    if operator in {":-", ":?"} and not value_from_app:
                        if operator == ":-":
                            return default
                        required_error(empty=True)
                    return value_from_app

                service_environment[key] = _COMPOSE_VARIABLE.sub(replace, value)
            service["environment"] = service_environment
        return resolved

    @staticmethod
    def _validate_artifact_topology(source_compose: Any, artifact_compose: Any) -> None:
        """Ensure Jenkins preserves service, port, and persistence contracts.

        Jenkins is allowed to replace images and normalize other build-time
        fields, but the final deployment contract must retain the user-facing
        service topology, every declared port mapping, and the original volume
        declarations. Losing a volume's explicit name/external metadata would
        otherwise silently switch an existing database to a new empty volume.
        """

        WorkerRuntime._validate_compose_structure(source_compose)
        WorkerRuntime._validate_compose_structure(artifact_compose)
        source_services = source_compose["services"]
        artifact_services = artifact_compose["services"]
        if set(source_services) != set(artifact_services):
            msg = "Jenkins deployment artifact changed the Compose service topology"
            raise BuildInputError(msg, raw_log_excerpt=f"[validating] {msg}")
        source_volumes = source_compose.get("volumes")
        artifact_volumes = artifact_compose.get("volumes")
        if ({} if source_volumes is None else source_volumes) != (
            {} if artifact_volumes is None else artifact_volumes
        ):
            msg = (
                "Jenkins deployment artifact changed top-level volumes; "
                "the final artifact must preserve the source Compose volume declarations"
            )
            raise BuildInputError(msg, raw_log_excerpt=f"[validating] {msg}")
        for name, source_service in source_services.items():
            source_ports = DockerSwarmAdapter._ports(source_service.get("ports"))
            artifact_ports = DockerSwarmAdapter._ports(artifact_services[name].get("ports"))
            if source_ports != artifact_ports:
                msg = (
                    f"Jenkins deployment artifact changed ports for service {name}; "
                    "the final artifact must preserve the source Compose port mappings"
                )
                raise BuildInputError(msg, raw_log_excerpt=f"[validating] {msg}")
            source_mounts = source_service.get("volumes")
            artifact_mounts = artifact_services[name].get("volumes")
            if ([] if source_mounts is None else source_mounts) != (
                [] if artifact_mounts is None else artifact_mounts
            ):
                msg = (
                    f"Jenkins deployment artifact changed volumes for service {name}; "
                    "the final artifact must preserve the source Compose mount definitions"
                )
                raise BuildInputError(msg, raw_log_excerpt=f"[validating] {msg}")

    def _jenkins_sensitive_values(self, build: BuildJob) -> list[str]:
        app = self._application(build)
        environment = self.builds.application_service.secret_box.decrypt_environment(app.environment_ciphertext)
        sensitive_values = list(environment.values())
        sensitive_values.extend(
            value for key, value in self.settings.model_dump().items()
            if isinstance(value, str) and re.search(r"password|secret|token|encryption_key", key, re.IGNORECASE)
        )
        compose = build.compose_snapshot if build.compose_snapshot is not None else app.compose
        for service in compose.get("services", {}).values():
            inputs = [service.get("environment", {})]
            if isinstance(service.get("build"), Mapping):
                inputs.append(service["build"].get("args", {}))
            for values in inputs:
                if isinstance(values, Mapping):
                    sensitive_values.extend(value for value in values.values() if isinstance(value, str))
                elif isinstance(values, list):
                    sensitive_values.extend(
                        value.split("=", 1)[1] for value in values if isinstance(value, str) and "=" in value
                    )
        return sensitive_values

    def _harbor_registry_host(self) -> str | None:
        raw = getattr(self.settings, "harbor_url", None)
        if not isinstance(raw, str) or not raw.strip():
            return None
        value = raw.strip().rstrip("/")
        parsed = urlsplit(value if "://" in value else f"//{value}")
        return parsed.netloc.lower() or None

    @staticmethod
    def _extract_external_base_images(dockerfile_text: str, harbor_host: str) -> list[str]:
        stages: set[str] = set()
        args: dict[str, str] = {}
        seen: set[str] = set()
        external: list[str] = []
        for raw_line in dockerfile_text.splitlines():
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            arg_match = re.match(r"^ARG\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.+)$", stripped, re.IGNORECASE)
            if arg_match:
                val = arg_match.group(2).strip()
                if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
                    val = val[1:-1]
                args[arg_match.group(1)] = val
                continue
            from_match = re.match(r"^FROM\s+(.+)$", stripped, re.IGNORECASE)
            if not from_match:
                continue
            tokens = from_match.group(1).split()
            idx = 0
            while idx < len(tokens) and tokens[idx].startswith("--"):
                idx += 1
            if idx >= len(tokens):
                continue
            image_ref = tokens[idx].strip("'\"")
            if idx + 2 < len(tokens) and tokens[idx + 1].upper() == "AS":
                stages.add(tokens[idx + 2].lower())
            image_ref = re.sub(
                r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-[^}]*)?\}",
                lambda m: args.get(m.group(1), m.group(0)),
                image_ref,
            )
            image_ref = re.sub(
                r"\$([A-Za-z_][A-Za-z0-9_]*)",
                lambda m: args.get(m.group(1), m.group(0)),
                image_ref,
            )
            if "$" in image_ref:
                continue
            image_base = image_ref.split("@", 1)[0].lower()
            if image_base == "scratch" or image_base in stages:
                continue
            if image_base.startswith(harbor_host + "/"):
                continue
            if image_ref not in seen:
                seen.add(image_ref)
                external.append(image_ref)
        return external

    def _workspace_dockerfile_warnings(self, build: BuildJob, compose: Mapping[str, Any]) -> list[dict[str, Any]]:
        harbor_host = self._harbor_registry_host()
        if not harbor_host or not build.workspace_snapshot or not build.workspace_file_count:
            return []
        snapshot_fn = getattr(self.workspace, "snapshot_path", None)
        if not callable(snapshot_fn):
            return []
        snapshot_dir = snapshot_fn(build.appid, build.workspace_snapshot)
        if not isinstance(snapshot_dir, Path):
            return []
        files_root = snapshot_dir / "files"
        if not files_root.is_dir():
            return []
        services = compose.get("services") if isinstance(compose, Mapping) else None
        if not isinstance(services, Mapping):
            return []
        resolved_root = files_root.resolve()
        warnings: list[dict[str, Any]] = []
        for service_name, service in services.items():
            if not isinstance(service, Mapping):
                continue
            build_cfg = service.get("build")
            if isinstance(build_cfg, str):
                context_rel, dockerfile_rel = build_cfg, "Dockerfile"
            elif isinstance(build_cfg, Mapping):
                context_rel = build_cfg.get("context", ".")
                dockerfile_rel = build_cfg.get("dockerfile", "Dockerfile")
            else:
                continue
            try:
                ctx_rel_path = WorkspaceStore.relative_path(str(context_rel), allow_root=True)
                df_rel_path = WorkspaceStore.relative_path(str(dockerfile_rel))
                df_path = files_root / ctx_rel_path / df_rel_path
                resolved_df = df_path.resolve()
            except (WorkspaceError, OSError, ValueError):
                continue
            if not resolved_df.is_relative_to(resolved_root) or df_path.is_symlink() or not df_path.is_file():
                continue
            try:
                content = df_path.read_text(encoding="utf-8", errors="replace")[:262144]
            except OSError:
                continue
            for base_image in self._extract_external_base_images(content, harbor_host):
                warnings.append(
                    {
                        "code": "EXTERNAL_BASE_IMAGE_DETECTED",
                        "severity": "warning",
                        "blocking": False,
                        "message": "检测到 Dockerfile 使用外部基础镜像，可能受外网或代理波动影响，建议改用平台 Harbor boot-images 基础镜像",
                        "service": service_name,
                        "base_image": base_image,
                        "dockerfile": df_rel_path.as_posix(),
                    }
                )
        return warnings

    def _suggested_base_images(
        self,
        *,
        base_image: str | None = None,
        arg_name: str | None = None,
    ) -> list[str]:
        list_fn = getattr(self.repository, "list_base_images", None)
        if not callable(list_fn):
            return []
        try:
            synced = sorted(
                {
                    img.harbor_reference
                    for img in list_fn()
                    if getattr(img, "status", None) == "synced"
                    and isinstance(getattr(img, "harbor_reference", None), str)
                    and "/boot-images/" in img.harbor_reference
                }
            )
        except Exception:
            return []
        if not synced:
            return []

        family = ""
        preferred_mm = ""
        if isinstance(base_image, str) and base_image.strip():
            repo_part, _, tag_part = base_image.strip().split("@", 1)[0].rpartition(":")
            if not repo_part:
                repo_part, tag_part = base_image.strip().split("@", 1)[0], ""
            family = repo_part.rsplit("/", 1)[-1].lower()
            mm_match = re.match(r"^(\d+\.\d+)", tag_part)
            if mm_match:
                preferred_mm = mm_match.group(1)
        elif isinstance(arg_name, str) and arg_name.strip():
            lowered = arg_name.lower()
            for token, mapped in (
                ("python", "python"),
                ("node", "node"),
                ("golang", "golang"),
                ("nginx", "nginx"),
                ("redis", "redis"),
                ("mysql", "mysql"),
                ("postgres", "postgres"),
                ("mongo", "mongo"),
                ("java", "eclipse-temurin"),
                ("jdk", "eclipse-temurin"),
            ):
                if token in lowered:
                    family = mapped
                    break

        if family:
            matched = []
            for ref in synced:
                repo_part = ref.split("@", 1)[0].rpartition(":")[0] or ref
                ref_name = repo_part.rsplit("/", 1)[-1].lower()
                if ref_name == family or family in ref_name:
                    matched.append(ref)
            if matched:
                if preferred_mm:
                    matched.sort(
                        key=lambda r: (
                            0 if f":{preferred_mm}" in r else 1,
                            r,
                        )
                    )
                else:
                    matched.sort()
                return matched[:5]
        return sorted(set(synced))[:5]

    def _jenkins_failure_diagnostic(self, build: BuildJob, number: int, result: str | None):
        """Return (message, error_detail, raw_log_excerpt, failure_logs) for a Jenkins failure."""
        message = f"Jenkins build finished with {result or 'unknown result'}；Jenkins #{number}"
        summary_limit = int(getattr(self.settings, "failure_summary_max_chars", DEFAULT_SUMMARY_MAX_CHARS))
        excerpt_limit = int(getattr(self.settings, "failure_log_excerpt_max_chars", DEFAULT_EXCERPT_MAX_CHARS))
        window = int(getattr(self.settings, "jenkins_console_window_bytes", 256 * 1024))
        try:
            sensitive_values = self._jenkins_sensitive_values(build)
            adapter = self._jenkins_adapter()
            if hasattr(adapter, "get_failure_diagnostic"):
                diagnostic = adapter.get_failure_diagnostic(
                    number,
                    sensitive_values=sensitive_values,
                    summary_max_chars=summary_limit,
                    excerpt_max_chars=excerpt_limit,
                    window_bytes=window,
                )
            else:
                summary = adapter.get_failure_summary(number, sensitive_values=sensitive_values)
                from orchestrator.jenkins_diagnostics import FailureDiagnostic
                diagnostic = FailureDiagnostic(summary=summary, recognized=bool(summary))
            detail = diagnostic.to_error_detail(
                build_id=build.build_id,
                jenkins_build_number=number,
                jenkins_job=getattr(self.settings, "jenkins_job_name", None),
                result=result,
            )
            detail["failure_site"] = FAILURE_SITE_JENKINS
            harbor_host = self._harbor_registry_host()
            if harbor_host:
                detail["harbor_registry"] = harbor_host
            from orchestrator.error_classification import infer_error_from_evidence

            inferred = infer_error_from_evidence(
                diagnostic.reason,
                diagnostic.raw_log_excerpt,
                harbor_registry=harbor_host,
            )
            if isinstance(inferred, dict) and inferred.get("subcode") in {"EMPTY_BASE_IMAGE_ARG", "BASE_IMAGE_PULL_FAILED"}:
                suggestions = self._suggested_base_images(
                    base_image=inferred.get("base_image"),
                    arg_name=inferred.get("base_image_arg"),
                )
                if suggestions:
                    detail["suggested_base_images"] = suggestions
            logs = failure_logs_payload(
                source="jenkins_console",
                raw_log_excerpt=diagnostic.raw_log_excerpt,
                max_chars=excerpt_limit,
            )
            return f"{message}；{diagnostic.summary}", detail, diagnostic.raw_log_excerpt or None, logs
        except Exception:
            summary = "错误详情暂不可用（无法读取或解析 Jenkins 控制台日志）；请查看该 Jenkins 构建的控制台"
            detail = {
                "build_id": build.build_id,
                "jenkins_build_number": number,
                "jenkins_result": result,
                "recognized": False,
                "summary": summary,
                "failure_site": FAILURE_SITE_JENKINS,
            }
            return f"{message}；{summary}", detail, None, {"source": "jenkins_console", "unavailable": True}

    def _jenkins_failure_message(self, build: BuildJob, number: int, result: str | None) -> str:
        message, _, _, _ = self._jenkins_failure_diagnostic(build, number, result)
        return message
    def _infer_failure_site(self, build: BuildJob, exc: Exception) -> str:
        site = getattr(exc, "failure_site", None)
        if isinstance(site, str) and site:
            return site
        detail = getattr(exc, "error_detail", None)
        if isinstance(detail, dict) and detail.get("failure_site"):
            return str(detail["failure_site"])
        if isinstance(exc, BuildInputError):
            if build.status in {BuildStatus.QUEUED, BuildStatus.VALIDATING}:
                return FAILURE_SITE_PRECHECK
            if build.status is BuildStatus.TRIGGERING:
                return FAILURE_SITE_TRIGGERING
            return FAILURE_SITE_VALIDATING
        if isinstance(exc, JenkinsError):
            return FAILURE_SITE_JENKINS
        if build.status is BuildStatus.DEPLOYING:
            return FAILURE_SITE_DEPLOY
        if build.status is BuildStatus.BUILDING:
            return FAILURE_SITE_JENKINS
        if build.status is BuildStatus.VALIDATING:
            return FAILURE_SITE_VALIDATING
        if build.status is BuildStatus.TRIGGERING:
            return FAILURE_SITE_TRIGGERING
        return FAILURE_SITE_WORKER

    def _fail(self, build: BuildJob, exc: Exception, fallback: str) -> BuildJob:
        self._guard_operation()
        current = self.builds.get_build(build.build_id)
        summary_limit = int(getattr(self.settings, "failure_summary_max_chars", DEFAULT_SUMMARY_MAX_CHARS))
        report = _safe_error(exc, fallback, summary_limit=summary_limit)
        error_detail = getattr(exc, "error_detail", None)
        raw_log_excerpt = getattr(exc, "raw_log_excerpt", None)
        failure_logs = getattr(exc, "failure_logs", None)
        failure_site = self._infer_failure_site(current, exc)
        fail_kwargs = {"failure_site": failure_site, "exception": exc}
        if isinstance(error_detail, dict):
            detail_payload = {
                **error_detail,
                "failure_site": error_detail.get("failure_site") or failure_site,
            }
            detail_payload.setdefault("build_id", current.build_id)
            detail_payload.setdefault("source", detail_payload["failure_site"])
            if current.status is not None:
                detail_payload.setdefault("stage", current.status.value)
            fail_kwargs["error_detail"] = detail_payload
            # Use Chinese summary from error_detail as top-level error message if available
            if "summary" in error_detail and error_detail["summary"]:
                report = error_detail["summary"]
        else:
            detail, _, logs, _ = structured_failure(
                failure_site=failure_site,
                summary=report,
                build_id=current.build_id,
                stage=current.status.value if current.status else None,
                extra={"source": failure_site, "exception_type": type(exc).__name__},
            )
            fail_kwargs["error_detail"] = detail
            if logs and failure_logs is None:
                fail_kwargs["failure_logs"] = logs
        if isinstance(raw_log_excerpt, str) and raw_log_excerpt:
            fail_kwargs["raw_log_excerpt"] = raw_log_excerpt
        if isinstance(failure_logs, dict):
            fail_kwargs["failure_logs"] = failure_logs
        if current.status is BuildStatus.DEPLOYING:
            # Deployment adapters may already have created tracked resources
            # before readiness or route probing raises. Those failures must
            # follow the same immediate, build-owned teardown path.
            update_fields = {"dynamic_check_passed": False,
                "dynamic_status": "failed", "dynamic_report_text": report,
                "teardown_required": True, "teardown_status": "pending", "updated_at": utc_now()}
            if fail_kwargs.get("error_detail") is not None:
                update_fields["error_detail"] = fail_kwargs["error_detail"]
            if fail_kwargs.get("raw_log_excerpt") is not None:
                update_fields["raw_log_excerpt"] = fail_kwargs["raw_log_excerpt"]
            if fail_kwargs.get("failure_logs") is not None:
                update_fields["failure_logs"] = fail_kwargs["failure_logs"]
            self.repository.update_build(build.build_id, update_fields)
            failed = self.builds.fail(build.build_id, report, **fail_kwargs)
            check = self.repository.get_route_check(current.route_check_id) if current.route_check_id else None
            if check is not None and check.generation == current.route_check_generation:
                self._guard_operation()
                # Readiness or transport failures can occur before the
                # dynamic service claims its aggregate row. Expose those
                # failures there too without changing a forced generation.
                self.repository.update_route_check(check.check_id, {
                    "dynamic_build_id": current.build_id, "dynamic_run_id": current.dynamic_run_id,
                    "dynamic_agent_role_version": current.dynamic_agent_role_version,
                    "dynamic_role_snapshot": current.route_dynamic_role_snapshot or {},
                    "dynamic_status": "failed", "dynamic_check_passed": False,
                    "dynamic_report_text": report, "probe_result": current.probe_result, "updated_at": utc_now(),
                }, {"generation": check.generation, "dynamic_build_id": check.dynamic_build_id,
                    "dynamic_run_id": check.dynamic_run_id})
            return failed
        return self.builds.fail(build.build_id, report, **fail_kwargs)
def _image_id(build_id: str, reference: str) -> str:
    return hashlib.sha256(f"{build_id}:{reference}".encode()).hexdigest()[:32]


def _result(build: BuildJob) -> dict[str, str]:
    return {"build_id": build.build_id, "status": build.status.value}


def _safe_error(exc: Exception, fallback: str, *, summary_limit: int = DEFAULT_SUMMARY_MAX_CHARS) -> str:
    """
    获取异常的安全摘要（不泄露密码、凭据等）
    
    仅使用固定中文模板，不信任exc.error_detail.summary或str(exc)
    """
    from orchestrator.error_classification import get_safe_summary_from_template
    
    # 检查是否有明确的code/subcode（已识别错误）
    error_detail = getattr(exc, "error_detail", None)
    if error_detail and isinstance(error_detail, dict):
        code = error_detail.get("code")
        subcode = error_detail.get("subcode")
        if code and subcode:
            # 从模板生成安全summary
            safe_summary = get_safe_summary_from_template(code, subcode, error_detail)
            return safe_summary[:summary_limit]
    
    # 未识别错误，使用固定中文模板（不返回str(exc)）
    return fallback[:summary_limit]

def get_worker_runtime() -> WorkerRuntime:
    return WorkerRuntime(get_settings())
