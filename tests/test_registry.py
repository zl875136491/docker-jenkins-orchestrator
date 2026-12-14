import json
import sys
from types import SimpleNamespace

import pytest

from orchestrator.gitlab import HttpResponse
from orchestrator.registry import DockerRegistrySynchronizer, RegistrySyncError


class FakeImage:
    def __init__(self) -> None:
        self.tags: list[tuple[str, str | None]] = []
        self.attrs = {}

    def tag(self, repository: str, tag: str | None = None) -> bool:
        self.tags.append((repository, tag))
        return True


class FakeImages:
    def __init__(self, events) -> None:
        self.events = events
        self.image = FakeImage()
        self.pull_calls: list[str] = []
        self.push_calls: list[tuple[str, str | None, bool, bool]] = []

    def pull(self, reference: str) -> FakeImage:
        self.pull_calls.append(reference)
        return self.image

    def push(self, repository: str, tag: str | None = None, stream: bool = False, decode: bool = False):
        self.push_calls.append((repository, tag, stream, decode))
        return iter(self.events)


class FakeDocker:
    def __init__(self, events) -> None:
        self.images = FakeImages(events)
        self.login_calls: list[dict[str, str | None]] = []

    def login(self, **kwargs) -> None:
        self.login_calls.append(kwargs)


def test_registry_sync_pulls_tags_pushes_and_returns_harbor_reference() -> None:
    docker = FakeDocker([{"status": "Pushed"}, {"aux": {"Digest": "sha256:abcdef123456"}}])
    synchronizer = DockerRegistrySynchronizer(
        "https://harbor.example/",
        "robot$orchestrator",
        "secret-value",
        docker_client=docker,
    )

    result = synchronizer.sync("python:3.12")

    assert result.source_image == "python:3.12"
    assert result.harbor_reference == "harbor.example/boot-images/python:3.12"
    assert result.digest == "sha256:abcdef123456"
    assert result.status == "synced"
    assert result.synced_at is not None
    assert docker.login_calls == [
        {"username": "robot$orchestrator", "password": "secret-value", "registry": "harbor.example"}
    ]
    assert docker.images.pull_calls == ["python:3.12"]
    assert docker.images.image.tags == [("harbor.example/boot-images/python", "3.12")]
    assert docker.images.push_calls == [("harbor.example/boot-images/python", "3.12", True, True)]
    assert "secret-value" not in repr(synchronizer)


def test_registry_sync_rejects_latest_before_contacting_docker() -> None:
    docker = FakeDocker([])
    synchronizer = DockerRegistrySynchronizer("harbor.example", docker_client=docker)

    with pytest.raises(RegistrySyncError, match="stable tag"):
        synchronizer.sync("redis:latest")

    assert docker.images.pull_calls == []
    assert docker.login_calls == []


def test_registry_sync_hides_registry_error_details_and_sync_many_keeps_failure_record() -> None:
    docker = FakeDocker([{"error": "denied: password=secret-value"}])
    synchronizer = DockerRegistrySynchronizer("harbor.example", "user", "secret-value", docker_client=docker)

    with pytest.raises(RegistrySyncError) as raised:
        synchronizer.sync("redis:7.4")
    assert "secret-value" not in str(raised.value)

    results = synchronizer.sync_many(["redis:latest"])
    assert len(results) == 1
    assert results[0].status == "failed"
    assert results[0].digest is None
    assert results[0].error == "Base image must use an explicit stable tag"


def test_registry_uses_docker_environment_defaults_without_an_explicit_endpoint(monkeypatch) -> None:
    expected_client = object()
    docker_module = SimpleNamespace(
        from_env=lambda: expected_client,
        DockerClient=lambda **_: pytest.fail("DockerClient should not be called without an endpoint"),
    )
    monkeypatch.setitem(sys.modules, "docker", docker_module)

    assert DockerRegistrySynchronizer._create_client(None) is expected_client


def test_registry_sync_recovers_from_harbor_probe_when_pull_fails() -> None:
    docker = FakeDocker([])

    def fail_pull(_reference: str):
        raise RuntimeError("proxyconnect tcp: dial tcp 10.32.12.110:7890: connect: connection refused")

    docker.images.pull = fail_pull  # type: ignore[method-assign]
    expected_digest = "sha256:" + "a" * 64
    seen_targets: list[str] = []

    def probe(target) -> str | None:
        seen_targets.append(target.value)
        return expected_digest

    synchronizer = DockerRegistrySynchronizer(
        "https://harbor.example/",
        docker_client=docker,
        harbor_probe=probe,
    )

    result = synchronizer.sync("python:3.11.11-slim-bookworm")

    assert seen_targets == ["harbor.example/boot-images/python:3.11.11-slim-bookworm"]
    assert result.status == "synced"
    assert result.harbor_reference == "harbor.example/boot-images/python:3.11.11-slim-bookworm"
    assert result.digest == expected_digest
    assert result.error is None


def test_registry_sync_probes_harbor_http_api_with_double_encoded_repo() -> None:
    docker = FakeDocker([])

    def fail_pull(_reference: str):
        raise RuntimeError("upstream reset")

    docker.images.pull = fail_pull  # type: ignore[method-assign]
    calls: list[tuple[str, str]] = []
    expected_digest = "sha256:" + "b" * 64

    class FakeTransport:
        def request(self, method: str, url: str, *, headers, body=None, max_bytes=None):
            calls.append((method, url))
            return HttpResponse(
                status_code=200,
                body=json.dumps({"digest": expected_digest}).encode("utf-8"),
            )

    synchronizer = DockerRegistrySynchronizer(
        "https://harbor.example/",
        "robot$orc",
        "pw",
        docker_client=docker,
        harbor_transport=FakeTransport(),
        enable_harbor_probe=True,
    )

    result = synchronizer.sync("minio/minio:RELEASE.2024-06-13T22-53-53Z")

    assert result.status == "synced"
    assert result.digest == expected_digest
    assert calls == [
        (
            "GET",
            "https://harbor.example/api/v2.0/projects/boot-images/repositories/minio%252Fminio/artifacts/RELEASE.2024-06-13T22-53-53Z",
        )
    ]


def test_registry_sync_push_failure_does_not_recover_from_harbor_probe() -> None:
    docker = FakeDocker([{"error": "denied: secret-value"}])
    synchronizer = DockerRegistrySynchronizer(
        "https://harbor.example/",
        docker_client=docker,
        harbor_probe=lambda _target: "sha256:" + "c" * 64,
    )

    with pytest.raises(RegistrySyncError, match="Harbor rejected"):
        synchronizer.sync("redis:7.4.2-alpine3.21")
