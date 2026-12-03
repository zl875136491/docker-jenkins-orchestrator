"""Tests for unified error classification contract.

Verifies that error classification correctly categorizes errors and provides
stable machine-readable fields for APPS.
"""

import pytest

from orchestrator.error_classification import (
    ErrorCategory,
    ResponsibleParty,
    classify_error,
    enrich_error_detail,
)
from orchestrator.services import BuildInputError
from orchestrator.docker_services import DockerServiceError
from orchestrator.jenkins import JenkinsError
from orchestrator.workspaces import ComposeConfigError


def test_classify_missing_environment_variables():
    """Missing environment variables are configuration errors requiring user action."""
    result = classify_error(
        error_code="COMPOSE_CONFIG_ERROR",
        error_subcode="MISSING_ENVIRONMENT_VARIABLES",
    )
    
    assert result["category"] == ErrorCategory.CONFIGURATION_ERROR
    assert result["responsible_party"] == ResponsibleParty.APPLICATION_DEVELOPER
    assert result["retryable"] is False
    assert result["user_action_required"] is True
    assert "补充缺失的环境变量" in result["action_guidance"]


def test_classify_unsupported_git_bind_mount():
    """Unsupported Git bind mounts are configuration errors."""
    result = classify_error(
        error_code="COMPOSE_CONFIG_ERROR",
        error_subcode="UNSUPPORTED_GIT_BIND_MOUNT",
    )
    
    assert result["category"] == ErrorCategory.CONFIGURATION_ERROR
    assert result["responsible_party"] == ResponsibleParty.APPLICATION_DEVELOPER
    assert result["retryable"] is False
    assert result["user_action_required"] is True
    assert "COPY" in result["action_guidance"] or "命名卷" in result["action_guidance"]


def test_classify_external_stateful_endpoint_via_code():
    """External stateful endpoint with explicit code/subcode is configuration error."""
    result = classify_error(
        error_code="COMPOSE_CONFIG_ERROR",
        error_subcode="EXTERNAL_STATEFUL_ENDPOINT",
    )
    
    assert result["category"] == ErrorCategory.CONFIGURATION_ERROR
    assert result["responsible_party"] == ResponsibleParty.APPLICATION_DEVELOPER
    assert result["retryable"] is False
    assert result["user_action_required"] is True
    assert "数据库服务" in result["action_guidance"]


def test_classify_external_stateful_endpoint_without_code_is_unknown():
    """DockerServiceError without explicit code/subcode is conservatively classified as unknown."""
    exc = DockerServiceError("External stateful endpoint MONGO_URI cannot be proven build-private")
    
    result = classify_error(exception=exc)
    
    # Without explicit code/subcode, conservatively classified as unknown
    assert result["category"] == ErrorCategory.UNKNOWN_ERROR
    assert result["responsible_party"] == ResponsibleParty.UNKNOWN


def test_classify_buildinputerror_without_code_is_unknown_unknown():
    """BuildInputError without explicit code/subcode → unknown_error/unknown (保守)."""
    exc = BuildInputError("Some configuration error")
    
    result = classify_error(exception=exc)
    
    assert result["category"] == ErrorCategory.UNKNOWN_ERROR
    assert result["responsible_party"] == ResponsibleParty.UNKNOWN
    assert result["retryable"] is False
    assert result["user_action_required"] is False


def test_classify_compose_config_error():
    """ComposeConfigError is configuration error."""
    exc = ComposeConfigError(
        "Invalid Compose configuration",
        code="COMPOSE_CONFIG_ERROR",
        subcode="INVALID_FORMAT",
    )
    
    result = classify_error(exception=exc)
    
    assert result["category"] == ErrorCategory.CONFIGURATION_ERROR
    assert result["responsible_party"] == ResponsibleParty.APPLICATION_DEVELOPER
    assert result["retryable"] is False
    assert result["user_action_required"] is True


def test_classify_build_gate_error_without_code_is_unknown():
    """Build gate error without explicit code is conservatively classified as unknown."""
    exc = BuildInputError("未进行路由静态检查, 无法交付构建任务")
    
    result = classify_error(exception=exc)
    
    # Without explicit code/subcode, conservatively classified as unknown
    assert result["category"] == ErrorCategory.UNKNOWN_ERROR
    assert result["responsible_party"] == ResponsibleParty.UNKNOWN


def test_classify_jenkins_error_is_conservatively_unknown():
    """Jenkins errors are conservatively classified as unknown (may be node offline/platform credentials)."""
    exc = JenkinsError("Failed to trigger Jenkins build")
    
    result = classify_error(exception=exc, failure_site="triggering")
    
    # Conservatively classified - could be platform issue
    assert result["category"] == ErrorCategory.UNKNOWN_ERROR
    assert result["responsible_party"] == ResponsibleParty.UNKNOWN
    assert result["retryable"] is False
    assert result["user_action_required"] is True


def test_classify_jenkins_build_failure_also_unknown():
    """Jenkins build failure without explicit diagnosis is conservatively unknown."""
    exc = JenkinsError("Jenkins build #123 failed")
    
    result = classify_error(exception=exc, failure_site="jenkins")
    
    # Conservatively classified - need to check logs
    assert result["category"] == ErrorCategory.UNKNOWN_ERROR
    assert result["responsible_party"] == ResponsibleParty.UNKNOWN
    assert result["retryable"] is False
    assert result["user_action_required"] is True


def test_classify_docker_deploy_error_is_conservatively_unknown():
    """DockerServiceError during deploy is conservatively unknown (may be Docker API/platform resources)."""
    exc = DockerServiceError("Service failed to start")
    
    result = classify_error(exception=exc, failure_site="deploy")
    
    # Conservatively classified - could be Docker API unreachable or platform resource shortage
    assert result["category"] == ErrorCategory.UNKNOWN_ERROR
    assert result["responsible_party"] == ResponsibleParty.UNKNOWN
    assert result["retryable"] is False
    # 未知错误不要求用户操作
    assert result["user_action_required"] is False


def test_classify_poll_timeout():
    """Poll timeout is timeout error with unknown responsibility."""
    result = classify_error(failure_site="poll_timeout")
    
    assert result["category"] == ErrorCategory.TIMEOUT_ERROR
    assert result["responsible_party"] == ResponsibleParty.UNKNOWN
    assert result["retryable"] is False
    assert result["user_action_required"] is True
    assert "正在运行的构建" in result["action_guidance"]


def test_classify_unknown_error():
    """Unknown errors are classified conservatively."""
    exc = Exception("Unknown error")
    
    result = classify_error(exception=exc)
    
    assert result["category"] == ErrorCategory.UNKNOWN_ERROR
    assert result["responsible_party"] == ResponsibleParty.UNKNOWN
    assert result["retryable"] is False
    # 未知错误不要求用户操作
    assert result["user_action_required"] is False
    assert "平台排查" in result["action_guidance"]


def test_enrich_error_detail_adds_classification():
    """enrich_error_detail adds classification fields to existing error_detail."""
    error_detail = {
        "code": "COMPOSE_CONFIG_ERROR",
        "subcode": "MISSING_ENVIRONMENT_VARIABLES",
        "summary": "Missing variables",  # 旧summary会被模板覆盖
    }
    
    enriched = enrich_error_detail(error_detail)
    
    assert enriched["code"] == "COMPOSE_CONFIG_ERROR"
    assert enriched["subcode"] == "MISSING_ENVIRONMENT_VARIABLES"
    # summary从模板生成，不保留原始"Missing variables"
    assert "环境变量" in enriched["summary"]
    assert enriched["category"] == ErrorCategory.CONFIGURATION_ERROR
    assert enriched["responsible_party"] == ResponsibleParty.APPLICATION_DEVELOPER
    assert enriched["retryable"] is False
    assert enriched["user_action_required"] is True


def test_enrich_error_detail_覆盖不可信分类():
    """enrich_error_detail强制覆盖来路不明的分类字段（新安全要求）"""
    error_detail = {
        "code": "CUSTOM_ERROR",  # 未知code
        "category": "custom_category",  # 不可信
        "responsible_party": "custom_party",  # 不可信
        "retryable": True,
    }
    
    enriched = enrich_error_detail(error_detail)
    
    # 必须覆盖为安全分类（不信任已有值）
    assert enriched["category"] == "unknown_error"
    assert enriched["responsible_party"] == "unknown"
    # summary和remediation从安全模板生成
    assert "构建失败" in enriched["summary"]
    assert "排查" in enriched["remediation"]


def test_enrich_error_detail_handles_none():
    """enrich_error_detail handles None error_detail."""
    enriched = enrich_error_detail(None)
    
    assert isinstance(enriched, dict)
    assert enriched["category"] == ErrorCategory.UNKNOWN_ERROR
    assert enriched["responsible_party"] == ResponsibleParty.UNKNOWN


def test_enrich_infers_missing_build_context_from_raw_log_evidence():
    """Jenkins build-context evidence yields stable COMPOSE_CONFIG_ERROR / MISSING_BUILD_CONTEXT."""
    raw = "ERROR: service ai-worker build context does not exist: ./backend"
    enriched = enrich_error_detail(
        {"failure_site": "jenkins", "stage": "Validate Compose"},
        evidence_texts=[raw],
    )
    assert enriched["code"] == "COMPOSE_CONFIG_ERROR"
    assert enriched["subcode"] == "MISSING_BUILD_CONTEXT"
    assert enriched["recognized"] is True
    assert enriched["service"] == "ai-worker"
    assert enriched["build_context_path"] == "./backend"
    assert enriched["responsible_party"] == "application_developer"
    assert "ai-worker" in enriched["summary"]
    assert "./backend" in enriched["summary"]
    assert "build.context" in enriched["remediation"]


def test_classify_other_buildinputerror_is_unknown_unknown():
    """Other BuildInputError defaults to unknown_error/unknown (保守)."""
    exc = BuildInputError("Invalid configuration parameter")
    
    result = classify_error(exception=exc)
    
    assert result["category"] == ErrorCategory.UNKNOWN_ERROR
    assert result["responsible_party"] == ResponsibleParty.UNKNOWN
    assert result["retryable"] is False
    assert result["user_action_required"] is False


def test_classify_docker_error_non_deploy_is_also_unknown():
    """DockerServiceError outside deploy is also conservatively unknown."""
    exc = DockerServiceError("Docker daemon not responding")
    
    result = classify_error(exception=exc, failure_site="validating")
    
    # Conservatively classified - could be platform issue or config issue
    assert result["category"] == ErrorCategory.UNKNOWN_ERROR
    assert result["responsible_party"] == ResponsibleParty.UNKNOWN
    assert result["retryable"] is False
    # 未知错误不要求用户操作（新安全要求）
    assert result["user_action_required"] is False


def test_enrich_infers_builder_proxy_unreachable_from_proxyconnect_log():
    raw = (
        '#2 [internal] load metadata for docker.io/library/python:3.11-slim\n'
        '>> L73: #2 ERROR: failed to do request: Head "https://docker.m.daocloud.io/v2/library/python/manifests/3.11-slim?***": '
        'proxyconnect tcp: dial tcp 10.32.12.110:7890: connect: connection refused\n'
        '13 | >>> FROM python:3.11-slim\n'
    )
    enriched = enrich_error_detail(
        {"failure_site": "jenkins", "stage": "Build And Push", "harbor_registry": "harbor.1oa.com.cn"},
        evidence_texts=[raw],
    )
    assert enriched["code"] == "INFRASTRUCTURE_ERROR"
    assert enriched["subcode"] == "BUILDER_PROXY_UNREACHABLE"
    assert enriched["category"] == "infrastructure_error"
    assert enriched["responsible_party"] == "platform"
    assert enriched["user_action_required"] is False
    assert enriched["recognized"] is True
    assert enriched["base_image"] == "python:3.11-slim"
    assert "harbor_registry" not in enriched
    assert "10.32.12.110" not in enriched["summary"]
    assert "10.32.12.110" not in enriched["remediation"]


def test_enrich_infers_base_image_pull_failed_for_external_registry():
    raw = (
        '#2 [internal] load metadata for docker.io/library/python:3.11-slim\n'
        '>> L73: #2 ERROR: failed to authorize: failed to fetch anonymous token: *** "https://m.daocloud.io/auth/token?***": '
        'dial tcp 139.224.10.160:443: connect: connection refused\n'
        '13 | >>> FROM python:3.11-slim\n'
        'ERROR: failed to build: failed to solve: python:3.11-slim: failed to resolve source metadata for docker.io/library/python:3.11-slim:\n'
    )
    enriched = enrich_error_detail(
        {"failure_site": "jenkins", "stage": "Build And Push", "harbor_registry": "harbor.1oa.com.cn"},
        evidence_texts=[raw],
    )
    assert enriched["code"] == "COMPOSE_CONFIG_ERROR"
    assert enriched["subcode"] == "BASE_IMAGE_PULL_FAILED"
    assert enriched["category"] == "configuration_error"
    assert enriched["responsible_party"] == "application_developer"
    assert enriched["user_action_required"] is True
    assert enriched["recognized"] is True
    assert enriched["base_image"] == "python:3.11-slim"
    assert "harbor_registry" not in enriched
    assert "139.224.10.160" not in enriched["summary"]
    assert "boot-images" in enriched["remediation"]


def test_enrich_infers_registry_unreachable_for_harbor_host():
    raw = (
        '#2 [internal] load metadata for harbor.1oa.com.cn/boot-images/python:3.11.11-slim-bookworm\n'
        '>> L73: #2 ERROR: failed to do request: Head "https://harbor.1oa.com.cn/v2/boot-images/python/manifests/3.11.11-slim-bookworm": '
        'tls: failed to verify certificate: x509: certificate signed by unknown authority\n'
    )
    enriched = enrich_error_detail(
        {"failure_site": "jenkins", "harbor_registry": "harbor.1oa.com.cn"},
        evidence_texts=[raw],
    )
    assert enriched["code"] == "INFRASTRUCTURE_ERROR"
    assert enriched["subcode"] == "REGISTRY_UNREACHABLE"
    assert enriched["category"] == "infrastructure_error"
    assert enriched["responsible_party"] == "platform"
    assert enriched["user_action_required"] is False
    assert enriched["recognized"] is True
    assert "harbor_registry" not in enriched


def test_enrich_sanitizes_unsafe_base_image_metadata():
    enriched = enrich_error_detail(
        {
            "code": "COMPOSE_CONFIG_ERROR",
            "subcode": "BASE_IMAGE_PULL_FAILED",
            "base_image": "https://user:secret@evil.example/python?token=abc",
        }
    )
    assert "base_image" not in enriched
    assert "secret" not in enriched["summary"]
    assert "secret" not in enriched["remediation"]


@pytest.mark.parametrize(
    ("subcode", "expected_category"),
    [
        ("ROUTE_ASSERTION_FAILED", "application_runtime_error"),
        ("PROBE_RESPONSE_TOO_LARGE", "application_runtime_error"),
        ("SERVICE_UNREACHABLE", "application_runtime_error"),
        ("PROBE_TIMEOUT", "timeout_error"),
    ],
)
def test_enrich_dynamic_route_error_codes_and_sanitization(subcode: str, expected_category: str):
    enriched = enrich_error_detail(
        {
            "code": "DYNAMIC_ROUTE_ERROR",
            "subcode": subcode,
            "route_path": "/NPI_KPI/",
            "http_status": 501,
            "probe_error_type": "assertion_failed",
        }
    )
    assert enriched["code"] == "DYNAMIC_ROUTE_ERROR"
    assert enriched["subcode"] == subcode
    assert enriched["category"] == expected_category
    assert enriched["responsible_party"] == "application_developer"
    assert enriched["recognized"] is True
    assert enriched["user_action_required"] is True
    assert enriched["route_path"] == "/NPI_KPI/"

    unsafe = enrich_error_detail(
        {
            "code": "DYNAMIC_ROUTE_ERROR",
            "subcode": "ROUTE_ASSERTION_FAILED",
            "route_path": "https://evil.example/a?token=secret",
            "http_status": 9999,
            "probe_error_type": "injected_raw_text",
        }
    )
    assert "route_path" not in unsafe
    assert "http_status" not in unsafe
    assert "probe_error_type" not in unsafe
    assert "secret" not in unsafe["summary"]
