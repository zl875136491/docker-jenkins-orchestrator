"""统一构建错误分类契约

为APPS提供稳定的机器字段判断错误类别、责任方、是否需要用户操作、是否可重试等。
不依赖英文summary、exception_type或failure_site做分类。
"""

from __future__ import annotations

import re
from enum import Enum
from typing import Any


class ErrorCategory(str, Enum):
    """错误类别枚举"""
    CONFIGURATION_ERROR = "configuration_error"  # 配置错误（需修改应用配置）
    INFRASTRUCTURE_ERROR = "infrastructure_error"  # 基础设施错误（Jenkins/Docker/网络不可达）
    APPLICATION_BUILD_ERROR = "application_build_error"  # 应用构建失败（Jenkins构建失败）
    APPLICATION_RUNTIME_ERROR = "application_runtime_error"  # 应用运行失败（部署后服务启动失败）
    TIMEOUT_ERROR = "timeout_error"  # 超时错误
    UNKNOWN_ERROR = "unknown_error"  # 未知错误


class ResponsibleParty(str, Enum):
    """责任方枚举"""
    APPLICATION_DEVELOPER = "application_developer"  # 应用开发者（需修改代码/配置）
    PLATFORM = "platform"  # 平台（需平台处理）
    UNKNOWN = "unknown"  # 未知（需排查）


_SAFE_SERVICE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_SAFE_CONFIG_PATH_RE = re.compile(r"[A-Za-z0-9_.-]+(?:\.[A-Za-z0-9_.-]+)*")
_SAFE_COMPOSE_FIELD_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_SAFE_ARG_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_SAFE_BOOT_IMAGE_RE = re.compile(r"[A-Za-z0-9._-]+(?::\d+)?/boot-images/[A-Za-z0-9._/-]+:[A-Za-z0-9._-]+")

_COMPOSE_INVALID_FIELD_LABELS = {
    "ports": "端口（ports）",
    "working_dir": "工作目录（working_dir）",
    "environment": "环境变量（environment）",
    "volumes": "卷挂载（volumes）",
    "healthcheck": "健康检查（healthcheck）",
    "deploy": "部署（deploy）",
    "resources": "资源限制（resources）",
    "depends_on": "服务依赖（depends_on）",
    "command": "启动命令（command）",
    "labels": "标签（labels）",
    "shm_size": "共享内存（shm_size）",
    "restart": "重启策略（restart）",
    "image": "镜像（image）",
    "build": "构建（build）",
    "x-orchestrator-build-source": "构建来源（x-orchestrator-build-source）",
}


def _safe_identifier(value: Any, pattern: re.Pattern[str]) -> str:
    if isinstance(value, str) and pattern.fullmatch(value):
        return value
    return ""


def _sanitize_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    """验证并清理metadata，保留完整结构但验证类型和格式，不能夹带secret"""
    if not isinstance(metadata, dict):
        return {}
    
    safe = {}
    
    # endpoint_variable: 必须是合法标识符
    if "endpoint_variable" in metadata:
        var = metadata["endpoint_variable"]
        if isinstance(var, str) and var and var.replace("_", "").isalnum():
            safe["endpoint_variable"] = var
    
    # missing_variables: 保留完整结构 name/reason/operator/locations
    # 契约: name(str), reason(missing|empty), operator(允许列表), locations([{service, environment_key, config_path}])
    # 白名单：只保留这4个顶层字段，删除任何未知字段（如value等）
    if "missing_variables" in metadata:
        missing = metadata["missing_variables"]
        if isinstance(missing, list):
            safe_vars = []
            # 不截断：用户目标是全部
            for item in missing:
                if isinstance(item, dict):
                    safe_item = {}
                    # name: 必须是合法标识符
                    name = item.get("name", "")
                    if isinstance(name, str) and name and name.replace("_", "").isalnum():
                        safe_item["name"] = name
                    else:
                        continue  # 无效name，跳过整个item
                    
                    # reason: 允许值 missing|empty
                    reason = item.get("reason", "missing")
                    if reason in ("missing", "empty"):
                        safe_item["reason"] = reason
                    
                    # operator: 保留允许的值（None或操作符字符串）
                    if "operator" in item:
                        operator = item["operator"]
                        if operator is None:
                            safe_item["operator"] = None
                        elif isinstance(operator, str) and len(operator) < 10:
                            safe_item["operator"] = operator
                    
                    # locations: 验证数组，只保留合法字段（service, environment_key, config_path）
                    if "locations" in item and isinstance(item["locations"], list):
                        safe_locations = []
                        # 不截断：用户目标是全部位置
                        for loc in item["locations"]:
                            if isinstance(loc, dict):
                                # 只保留白名单字段，删除所有未知字段
                                safe_loc = {}
                                # service: 合法服务名
                                if "service" in loc and isinstance(loc["service"], str) and len(loc["service"]) < 100:
                                    safe_loc["service"] = loc["service"]
                                # environment_key: 合法标识符
                                if "environment_key" in loc and isinstance(loc["environment_key"], str):
                                    if loc["environment_key"].replace("_", "").isalnum():
                                        safe_loc["environment_key"] = loc["environment_key"]
                                # config_path: 路径格式
                                if "config_path" in loc and isinstance(loc["config_path"], str):
                                    if len(loc["config_path"]) < 200:
                                        safe_loc["config_path"] = loc["config_path"]
                                # 至少有一个字段才保留
                                if safe_loc:
                                    safe_locations.append(safe_loc)
                        if safe_locations:
                            safe_item["locations"] = safe_locations
                    
                    # 只保留白名单的4个字段：name, reason, operator, locations
                    # 删除任何其他字段如value, hint等
                    safe_vars.append(safe_item)
                elif isinstance(item, str) and item and item.replace("_", "").isalnum():
                    # 兼容旧格式：纯字符串变量名
                    safe_vars.append({"name": item, "reason": "missing"})
            
            if safe_vars:
                safe["missing_variables"] = safe_vars
    
    # config_path / build paths / base_image: 只保留相对路径或镜像引用形态（不含凭据或查询参数）
    for field in ("config_path", "build_context_path", "dockerfile_path"):
        if field in metadata:
            path = metadata[field]
            if isinstance(path, str) and 0 < len(path) < 200 and "://" not in path and "@" not in path:
                safe[field] = path

    if "compose_fields" in metadata and isinstance(metadata["compose_fields"], list):
        safe_compose_fields = [
            item
            for item in metadata["compose_fields"][:10]
            if isinstance(item, str) and _SAFE_COMPOSE_FIELD_RE.fullmatch(item)
        ]
        if safe_compose_fields:
            safe["compose_fields"] = safe_compose_fields

    if "base_image" in metadata:
        base_image = metadata["base_image"]
        if (
            isinstance(base_image, str)
            and 0 < len(base_image) < 200
            and "://" not in base_image
            and "?" not in base_image
            and "#" not in base_image
            and not any(ch.isspace() for ch in base_image)
            and re.fullmatch(r"[A-Za-z0-9._:/-]+(?:@sha256:[a-fA-F0-9]{64})?", base_image)
        ):
            safe["base_image"] = base_image

    if "base_image_arg" in metadata:
        arg_name = metadata["base_image_arg"]
        if isinstance(arg_name, str) and _SAFE_ARG_NAME_RE.fullmatch(arg_name):
            safe["base_image_arg"] = arg_name

    if "suggested_base_images" in metadata and isinstance(metadata["suggested_base_images"], list):
        safe_suggestions = [
            item
            for item in metadata["suggested_base_images"][:5]
            if isinstance(item, str)
            and 0 < len(item) < 200
            and "://" not in item
            and "?" not in item
            and "#" not in item
            and "@" not in item
            and not any(ch.isspace() for ch in item)
            and _SAFE_BOOT_IMAGE_RE.fullmatch(item)
        ]
        if safe_suggestions:
            safe["suggested_base_images"] = safe_suggestions
    
    # check_scope, failure_site, stage, source: 保留已有上下文字段
    for field in ("check_scope", "failure_site", "stage", "source", "service", "cause", "location"):
        if field in metadata and isinstance(metadata[field], str) and len(metadata[field]) < 100:
            safe[field] = metadata[field]
    if "jenkins_build_number" in metadata and isinstance(metadata["jenkins_build_number"], int):
        safe["jenkins_build_number"] = metadata["jenkins_build_number"]
    if "console_line" in metadata and isinstance(metadata["console_line"], int):
        safe["console_line"] = metadata["console_line"]

    if "route_path" in metadata:
        route_path = metadata["route_path"]
        if (
            isinstance(route_path, str)
            and route_path.startswith("/")
            and 0 < len(route_path) < 200
            and "://" not in route_path
            and "?" not in route_path
            and "#" not in route_path
            and not any(ch.isspace() for ch in route_path)
        ):
            safe["route_path"] = route_path
    if "http_status" in metadata:
        http_status = metadata["http_status"]
        if isinstance(http_status, int) and not isinstance(http_status, bool) and 100 <= http_status <= 599:
            safe["http_status"] = http_status
    if "probe_error_type" in metadata:
        probe_error_type = metadata["probe_error_type"]
        if probe_error_type in {
            "assertion_failed", "response_too_large", "timeout", "transport_error",
            "no_endpoint", "invalid_response", "invalid_payload", "dependencies_unavailable",
        }:
            safe["probe_error_type"] = probe_error_type
    
    # exception_type: 保留类型名（但不信任）
    if "exception_type" in metadata and isinstance(metadata["exception_type"], str):
        safe["exception_type"] = metadata["exception_type"]
    
    return safe


def get_safe_summary_from_template(code: str | None, subcode: str | None, metadata: dict[str, Any] | None = None) -> str:
    """
    从code/subcode生成安全的中文摘要（仅使用明确白名单元数据）
    
    Args:
        code: 错误代码
        subcode: 错误子代码
        metadata: 明确白名单元数据（变量名、compose位置等）
    
    Returns:
        安全的中文错误摘要
    """
    metadata = _sanitize_metadata(metadata or {})
    
    # 明确code/subcode对应的安全模板
    if code == "COMPOSE_CONFIG_ERROR":
        if subcode == "MISSING_ENVIRONMENT_VARIABLES":
            missing_vars = metadata.get("missing_variables", [])
            if missing_vars:
                # 从完整结构中提取name字段
                var_names = []
                for item in missing_vars[:5]:
                    if isinstance(item, dict):
                        var_names.append(item.get("name", ""))
                    elif isinstance(item, str):
                        var_names.append(item)
                var_names = [v for v in var_names if v]
                if var_names:
                    return f"缺少必需的环境变量：{', '.join(var_names)}"
            return "缺少必需的环境变量"
        elif subcode == "EXTERNAL_STATEFUL_ENDPOINT":
            var = metadata.get("endpoint_variable", "")
            if var:
                return f"环境变量 {var} 指向外部有状态端点，无法保证构建隔离"
            return "构建配置包含外部有状态端点"
        elif subcode == "INVALID_STATEFUL_ENDPOINT":
            var = metadata.get("endpoint_variable", "")
            if var:
                return f"环境变量 {var} 配置的有状态端点格式无效"
            return "有状态端点配置格式无效"
        elif subcode == "UNSUPPORTED_GIT_BIND_MOUNT":
            return "不支持将Git仓库目录绑定到容器（构建隔离要求）"
        elif subcode == "MISSING_BUILD_CONTEXT":
            service = metadata.get("service", "")
            path = metadata.get("build_context_path", "")
            if service and path:
                return f"服务 {service} 的构建上下文不存在：{path}"
            if service:
                return f"服务 {service} 的构建上下文目录不存在"
            return "Compose 声明的 build.context 目录在源码中不存在"
        elif subcode == "MISSING_DOCKERFILE":
            service = metadata.get("service", "")
            path = metadata.get("dockerfile_path", "")
            if service and path:
                return f"服务 {service} 的 Dockerfile 不存在：{path}"
            if service:
                return f"服务 {service} 的 Dockerfile 不存在"
            return "Compose 声明的 Dockerfile 在源码中不存在"
        elif subcode == "EMPTY_BASE_IMAGE_ARG":
            arg_name = metadata.get("base_image_arg", "")
            if arg_name:
                return f"Dockerfile 基础镜像参数 {arg_name} 为空"
            return "Dockerfile 基础镜像构建参数为空"
        elif subcode == "BASE_IMAGE_PULL_FAILED":
            base_image = metadata.get("base_image", "")
            if base_image:
                return f"基础镜像拉取失败：{base_image}"
            return "Dockerfile 声明的基础镜像拉取失败"
        elif subcode == "UNSUPPORTED_PORT_BINDING":
            service = _safe_identifier(metadata.get("service"), _SAFE_SERVICE_RE)
            if service:
                return f"服务 {service} 的端口绑定不受支持（Swarm 模式不支持宿主机 IP 绑定或端口范围）"
            return "Compose 端口绑定不受支持（Swarm 模式不支持宿主机 IP 绑定或端口范围）"
        elif subcode == "UNSUPPORTED_COMPOSE_FIELD":
            service = _safe_identifier(metadata.get("service"), _SAFE_SERVICE_RE)
            config_path = _safe_identifier(metadata.get("config_path"), _SAFE_CONFIG_PATH_RE)
            compose_fields = metadata.get("compose_fields") or []
            if service and compose_fields:
                return f"服务 {service} 使用了不支持的 Compose 字段：{', '.join(compose_fields)}"
            if compose_fields:
                return f"Compose 使用了不支持的字段：{', '.join(compose_fields)}"
            if service and config_path:
                return f"服务 {service} 的配置 {config_path} 使用了不支持的 Compose 特性"
            if service:
                return f"服务 {service} 使用了不支持的 Compose 字段或特性"
            return "Compose 使用了不支持的字段或构建隔离不允许的配置"
        elif subcode == "INVALID_COMPOSE_CONFIG":
            service = _safe_identifier(metadata.get("service"), _SAFE_SERVICE_RE)
            config_path = _safe_identifier(metadata.get("config_path"), _SAFE_CONFIG_PATH_RE)
            leaf = config_path.rsplit(".", 1)[-1] if config_path else ""
            label = _COMPOSE_INVALID_FIELD_LABELS.get(leaf)
            if service and label:
                return f"服务 {service} 的 {label} 配置无效"
            if service:
                return f"服务 {service} 的 Compose 配置格式无效"
            if label:
                return f"Compose {label} 配置或构建输入无效"
            return "Compose 配置格式或构建输入无效"
    elif code == "INFRASTRUCTURE_ERROR":
        if subcode == "BUILDER_PROXY_UNREACHABLE":
            return "构建机网络代理不可达，平台需排查构建环境"
        elif subcode == "REGISTRY_UNREACHABLE":
            return "平台镜像仓库（Harbor）不可达或访问失败，请联系平台排查"
    elif code == "DYNAMIC_ROUTE_ERROR":
        route_path = metadata.get("route_path", "")
        http_status = metadata.get("http_status")
        path_hint = f"（路径 {route_path}" if route_path else ""
        status_hint = f"，HTTP {http_status}" if http_status is not None else ""
        suffix = f"{path_hint}{status_hint}）" if path_hint else (f"（HTTP {http_status}）" if http_status is not None else "")
        if subcode == "PROBE_RESPONSE_TOO_LARGE":
            return f"动态路由响应体超出探针校验限制{suffix}"
        elif subcode == "PROBE_TIMEOUT":
            return f"动态路由探测超时{suffix}"
        elif subcode == "SERVICE_UNREACHABLE":
            return f"动态路由检查时服务不可达{suffix}"
        elif subcode == "ROUTE_ASSERTION_FAILED":
            return f"动态路由检查未通过{suffix}"
    
    # 未知或无模板，返回通用中文摘要
    return "构建失败，请联系平台排查"


def get_safe_remediation_from_template(code: str | None, subcode: str | None, metadata: dict[str, Any] | None = None) -> str:
    """从code/subcode生成安全的remediation"""
    metadata = _sanitize_metadata(metadata or {})
    
    if code == "COMPOSE_CONFIG_ERROR":
        if subcode == "MISSING_ENVIRONMENT_VARIABLES":
            missing_vars = metadata.get("missing_variables", [])
            if missing_vars:
                # 从完整结构中提取name字段
                var_names = []
                for item in missing_vars[:5]:
                    if isinstance(item, dict):
                        var_names.append(item.get("name", ""))
                    elif isinstance(item, str):
                        var_names.append(item)
                var_names = [v for v in var_names if v]
                if var_names:
                    return f"在应用配置或构建参数中补充：{', '.join(var_names)}"
            return "补充缺失的环境变量"
        elif subcode == "EXTERNAL_STATEFUL_ENDPOINT":
            # 外部端点错误：不猜测协议或造空库，提供安全引导
            return "外部有状态服务不能在构建隔离环境中访问。如需数据库，请在 services 中定义并使用服务名连接"
        elif subcode == "INVALID_STATEFUL_ENDPOINT":
            return "端点配置格式无效。请检查连接字符串的主机名和端口格式是否正确"
        elif subcode == "UNSUPPORTED_GIT_BIND_MOUNT":
            return "移除Compose中的Git仓库目录绑定，在Dockerfile中使用COPY指令或使用命名卷"
        elif subcode == "MISSING_BUILD_CONTEXT":
            service = metadata.get("service", "")
            path = metadata.get("build_context_path", "")
            target = f"服务 {service} 的 build.context" if service else "build.context"
            hint = f"（当前为 {path}）" if path else ""
            return (
                f"请检查 {target}{hint} 是否指向仓库或 workspace 内真实存在的目录；"
                "修正 Compose 路径或补齐缺失目录后重新构建。"
            )
        elif subcode == "MISSING_DOCKERFILE":
            service = metadata.get("service", "")
            path = metadata.get("dockerfile_path", "")
            target = f"服务 {service} 的 build.dockerfile" if service else "build.dockerfile"
            hint = f"（当前为 {path}）" if path else ""
            return f"请确认 {target}{hint} 相对 build.context 真实存在，并注意文件名大小写。"
        elif subcode == "EMPTY_BASE_IMAGE_ARG":
            arg_name = metadata.get("base_image_arg", "")
            suggestions = metadata.get("suggested_base_images") or []
            arg_label = f"ARG {arg_name}" if arg_name else "FROM 引用的 ARG"
            example_target = suggestions[0] if suggestions else "harbor.1oa.com.cn/boot-images/<语言镜像>:<已同步标签>"
            example_line = f"ARG {arg_name}={example_target}" if arg_name else f"FROM {example_target}"
            suggestion_hint = (
                f"当前已同步参考镜像：{', '.join(suggestions)}。"
                if suggestions
                else "请通过 GET /api/v1/docker/base_image_list 查询已同步的 Harbor boot-images 镜像。"
            )
            return (
                f"Dockerfile 中 {arg_label} 未设置默认值，导致 FROM 展开为空。"
                "注意：当前 Jenkins 流水线不会将 docker-compose.yml 的 build.args 作为 --build-arg 透传给 docker build，"
                "请勿只在 Compose 中填写 build.args。"
                f"请直接在 Dockerfile 中设置默认值或写死镜像（例如：{example_line}），"
                f"{suggestion_hint}修改提交后重新构建。"
            )
        elif subcode == "BASE_IMAGE_PULL_FAILED":
            base_image = metadata.get("base_image", "")
            image_hint = f" {base_image}" if base_image else ""
            suggestions = metadata.get("suggested_base_images") or []
            replace_hint = (
                f"请直接在 Dockerfile 中改用平台已同步的 Harbor boot-images 基础镜像（例如：{', '.join(suggestions)}）后重新构建；"
                if suggestions
                else "请直接在 Dockerfile 中改用平台 Harbor boot-images 基础镜像（可通过 GET /api/v1/docker/base_image_list 查询已同步标签）后重新构建；"
            )
            return (
                f"无法拉取基础镜像{image_hint}（外部镜像未在平台 boot-images 预置，或经 dockerhub-proxy 代理缓存未命中/首次解析失败返回 not found，不一定代表上游标签不存在）。"
                f"{replace_hint}"
                "注意：请直接修改 Dockerfile 的 FROM 行或 ARG 默认值，不要只在 docker-compose.yml 中配置 build.args（当前流水线不会透传 --build-arg）。"
            )
        elif subcode == "UNSUPPORTED_PORT_BINDING":
            return (
                "请检查 Compose 中所有服务的 ports 配置，移除宿主机 IP 前缀（如 127.0.0.1:）和端口范围语法，"
                "改为仅声明容器端口（如 \"3306\"）或单端口映射（如 \"18080:8080\"）；"
                "数据库等内部依赖服务建议仅使用服务名内网通信，不暴露宿主机端口。"
            )
        elif subcode == "UNSUPPORTED_COMPOSE_FIELD":
            compose_fields = metadata.get("compose_fields") or []
            if "env_file" in compose_fields:
                return (
                    "请移除 Compose 中的 env_file 配置，将变量显式声明在 services.<service>.environment 中"
                    "（敏感值使用 ${VAR:?...} 占位符并通过应用配置注入）后重新构建。"
                )
            return (
                "请移除或改写不受 Swarm / 构建隔离支持的 Compose 字段"
                "（如 network_mode、container_name、init、privileged、外部 networks/secrets/configs、"
                "非本地卷驱动或相对路径绑定卷等）后重新构建。"
            )
        elif subcode == "INVALID_COMPOSE_CONFIG":
            return (
                "请检查 Compose 配置格式与必填字段（如端口范围 1-65535、以 / 开头的 working_dir、"
                "合法的 healthcheck/depends_on/volumes 定义或 git/workspace 构建源）后重新构建；"
                "详细报错见 raw_log_excerpt。"
            )
    elif code == "INFRASTRUCTURE_ERROR":
        if subcode == "BUILDER_PROXY_UNREACHABLE":
            base_image = metadata.get("base_image", "")
            image_hint = f"（当前拉取镜像：{base_image}）" if base_image else ""
            return (
                f"构建机连接网络代理失败{image_hint}，请联系平台检查构建机 Docker 代理配置与代理服务状态。"
                "若 Dockerfile 引用了外部基础镜像，也建议改用平台 Harbor boot-images 镜像。"
            )
        elif subcode == "REGISTRY_UNREACHABLE":
            return "构建机连接平台 Harbor 镜像仓库失败或 TLS 证书校验失败，请联系平台排查 Harbor 服务与构建机证书配置。"
    elif code == "DYNAMIC_ROUTE_ERROR":
        if subcode == "PROBE_RESPONSE_TOO_LARGE":
            return "目标路由已返回响应，但响应体积超过探针字节限制且存在正文/JSON 断言；请缩减响应体积或改用仅校验状态码/头部的路由后重试。"
        elif subcode == "PROBE_TIMEOUT":
            return "服务在探针超时时间内未返回目标路由响应；请查看 container_logs 与 dynamic_report_text 排查启动阻塞或接口耗时。"
        elif subcode == "SERVICE_UNREACHABLE":
            return "部署后探针无法连接到应用服务端口；请查看 container_logs 确认进程正常启动、监听 0.0.0.0 且与 Compose 端口一致。"
        elif subcode == "ROUTE_ASSERTION_FAILED":
            return "目标路由返回状态码或内容未满足探针断言；请在 build_info 中查看 probe_result、dynamic_report_text 与 container_logs 修复后重新构建。"
    
    return "联系平台排查具体原因"


_BUILD_CONTEXT_MISSING_RE = re.compile(
    r"service\s+(?P<service>[A-Za-z0-9._-]+)\s+build context does not exist:\s*(?P<path>\./[^\s\"']+|/[^\s\"']+|[A-Za-z0-9._/-]+)",
    re.IGNORECASE,
)
_DOCKERFILE_MISSING_RE = re.compile(
    r"service\s+(?P<service>[A-Za-z0-9._-]+)\s+Dockerfile does not exist:\s*(?P<path>\./[^\s\"']+|/[^\s\"']+|[A-Za-z0-9._/-]+)",
    re.IGNORECASE,
)
_PROXY_CONNECT_RE = re.compile(
    r"proxyconnect\s+tcp:|unable\s+to\s+tunnel\s+through\s+proxy|received\s+http\s+code\s+\d{3}\s+from\s+proxy",
    re.IGNORECASE,
)
_REGISTRY_PULL_ERROR_RE = re.compile(
    r"failed\s+to\s+resolve\s+source\s+metadata\s+for\s+|"
    r"load\s+metadata\s+for\s+\S+[\r\n]+[^\r\n]*ERROR:|"
    r"failed\s+to\s+fetch\s+anonymous\s+token|"
    r"failed\s+to\s+do\s+request:\s*(?:Head|Get|Post)\s+\"https?://[^\"\s]+/v2/|"
    r"(?:Head|Get|Post)\s+\"https?://[^\"\s]+/v2/[^\"]*\"|"
    r"pull\s+access\s+denied\s+for\s+|"
    r"manifest\s+for\s+\S+\s+not\s+found|"
    r"manifest\s+unknown|"
    r"error\s+pulling\s+image\s+configuration|"
    r"toomanyrequests",
    re.IGNORECASE,
)
_DOCKERFILE_SNIPPET_FROM_RE = re.compile(
    r"^\s*\d+\s*\|\s*>>>\s*FROM\s+(?:--platform=\S+\s+)?(?P<image>[A-Za-z0-9._:/-]+(?:@sha256:[a-fA-F0-9]{64})?)",
    re.IGNORECASE | re.MULTILINE,
)
_METADATA_IMAGE_RE = re.compile(
    r"(?:failed\s+to\s+resolve\s+source\s+metadata\s+for|load\s+metadata\s+for|pull\s+access\s+denied\s+for|manifest\s+for)\s+(?P<image>[A-Za-z0-9._:/-]+(?:@sha256:[a-fA-F0-9]{64})?)",
    re.IGNORECASE,
)
_REGISTRY_URL_HOST_RE = re.compile(
    r"\"https?://(?P<host>[A-Za-z0-9._-]+(?::\d+)?)/(?:v2|auth/token|service/token)",
    re.IGNORECASE,
)
_HOST_IP_PORT_BINDING_RE = re.compile(
    r"Compose host-IP(?: and port-range)? bindings are not supported for Swarm services",
    re.IGNORECASE,
)
_SERVICE_PORT_CONTEXT_RE = re.compile(
    r"\bservices\.(?P<service>[A-Za-z0-9][A-Za-z0-9_.-]{0,63})\.ports\b"
)
_EMPTY_BASE_IMAGE_ARG_RE = re.compile(
    r"base\s+name\s+\(\s*(?:\$\{(?P<arg>[A-Za-z_][A-Za-z0-9_]*)\}|\$(?P<arg_bare>[A-Za-z_][A-Za-z0-9_]*))?\s*\)\s+should\s+not\s+be\s+blank|"
    r"InvalidDefaultArgInFrom:\s*Default\s+value\s+for\s+ARG\s+\$\{(?P<warn_arg>[A-Za-z_][A-Za-z0-9_]*)\}\s+results\s+in\s+empty",
    re.IGNORECASE,
)


def _extract_failed_base_image(blob: str) -> str | None:
    snippet_match = _DOCKERFILE_SNIPPET_FROM_RE.search(blob)
    if snippet_match:
        candidate = snippet_match.group("image").rstrip(":")
        if candidate and candidate.lower() != "scratch":
            return candidate
    meta_match = _METADATA_IMAGE_RE.search(blob)
    if meta_match:
        candidate = meta_match.group("image").rstrip(":")
        if candidate and candidate.lower() != "scratch":
            return candidate
    return None


def _matches_harbor_host(blob: str, harbor_registry: str | None, base_image: str | None) -> bool:
    hosts_to_match: set[str] = set()
    if isinstance(harbor_registry, str) and harbor_registry.strip():
        normalized = harbor_registry.strip().lower()
        hosts_to_match.add(normalized)
        hosts_to_match.add(normalized.split(":", 1)[0])
    if not hosts_to_match:
        return False
    if isinstance(base_image, str) and "/" in base_image:
        first_segment = base_image.split("/", 1)[0].lower()
        if first_segment in hosts_to_match or first_segment.split(":", 1)[0] in hosts_to_match:
            return True
    for match in _REGISTRY_URL_HOST_RE.finditer(blob):
        host = match.group("host").lower()
        if host in hosts_to_match or host.split(":", 1)[0] in hosts_to_match:
            return True
    return False


def infer_error_from_evidence(*texts: str | None, harbor_registry: str | None = None) -> dict[str, Any] | None:
    """从 Jenkins/控制台证据推断高置信的稳定 code/subcode（不含 secret 地址类字段）。"""

    blob = "\n".join(text for text in texts if isinstance(text, str) and text.strip())
    if not blob:
        return None
    match = _BUILD_CONTEXT_MISSING_RE.search(blob)
    if match:
        service = match.group("service")
        path = match.group("path")
        return {
            "code": "COMPOSE_CONFIG_ERROR",
            "subcode": "MISSING_BUILD_CONTEXT",
            "service": service,
            "config_path": f"services.{service}.build.context",
            "build_context_path": path,
        }
    match = _DOCKERFILE_MISSING_RE.search(blob)
    if match:
        service = match.group("service")
        path = match.group("path")
        return {
            "code": "COMPOSE_CONFIG_ERROR",
            "subcode": "MISSING_DOCKERFILE",
            "service": service,
            "config_path": f"services.{service}.build.dockerfile",
            "dockerfile_path": path,
        }
    if _HOST_IP_PORT_BINDING_RE.search(blob):
        inferred_port: dict[str, Any] = {
            "code": "COMPOSE_CONFIG_ERROR",
            "subcode": "UNSUPPORTED_PORT_BINDING",
        }
        svc_match = _SERVICE_PORT_CONTEXT_RE.search(blob)
        if svc_match:
            service = svc_match.group("service")
            inferred_port["service"] = service
            inferred_port["config_path"] = f"services.{service}.ports"
        return inferred_port
    match = _EMPTY_BASE_IMAGE_ARG_RE.search(blob)
    if match:
        inferred_arg: dict[str, Any] = {
            "code": "COMPOSE_CONFIG_ERROR",
            "subcode": "EMPTY_BASE_IMAGE_ARG",
        }
        arg_name = match.group("arg") or match.group("arg_bare") or match.group("warn_arg")
        if arg_name:
            inferred_arg["base_image_arg"] = arg_name
        return inferred_arg
    base_image = _extract_failed_base_image(blob)
    if _PROXY_CONNECT_RE.search(blob):
        inferred: dict[str, Any] = {
            "code": "INFRASTRUCTURE_ERROR",
            "subcode": "BUILDER_PROXY_UNREACHABLE",
        }
        if base_image:
            inferred["base_image"] = base_image
        return inferred
    if _REGISTRY_PULL_ERROR_RE.search(blob):
        if _matches_harbor_host(blob, harbor_registry, base_image):
            inferred = {
                "code": "INFRASTRUCTURE_ERROR",
                "subcode": "REGISTRY_UNREACHABLE",
            }
        else:
            inferred = {
                "code": "COMPOSE_CONFIG_ERROR",
                "subcode": "BASE_IMAGE_PULL_FAILED",
            }
        if base_image:
            inferred["base_image"] = base_image
        return inferred
    return None


def classify_error(
    *,
    exception: Exception | None = None,
    error_code: str | None = None,
    error_subcode: str | None = None,
    failure_site: str | None = None,
    exception_type: str | None = None,
    summary: str | None = None,
) -> dict[str, Any]:
    """根据异常类型和上下文分类错误
    
    Args:
        exception: 原始异常对象（优先级最高）
        error_code: 错误代码
        error_subcode: 错误子代码
        failure_site: 失败阶段
        exception_type: 异常类型名称
        summary: 错误摘要
        
    Returns:
        包含category, responsible_party, retryable, user_action_required的字典
    """
    from orchestrator.services import BuildInputError
    from orchestrator.docker_services import DockerServiceError
    from orchestrator.jenkins import JenkinsError
    from orchestrator.workspaces import ComposeConfigError
    
    # 优先使用已有的code/subcode（明确分类）
    if error_code == "COMPOSE_CONFIG_ERROR":
        if error_subcode == "MISSING_ENVIRONMENT_VARIABLES":
            return {
                "category": ErrorCategory.CONFIGURATION_ERROR,
                "responsible_party": ResponsibleParty.APPLICATION_DEVELOPER,
                "retryable": False,
                "user_action_required": True,
                "action_guidance": "补充缺失的环境变量后重新创建构建",
            }
        elif error_subcode == "UNSUPPORTED_GIT_BIND_MOUNT":
            return {
                "category": ErrorCategory.CONFIGURATION_ERROR,
                "responsible_party": ResponsibleParty.APPLICATION_DEVELOPER,
                "retryable": False,
                "user_action_required": True,
                "action_guidance": "修改Compose配置，使用Dockerfile COPY或命名卷",
            }
        elif error_subcode == "EXTERNAL_STATEFUL_ENDPOINT":
            return {
                "category": ErrorCategory.CONFIGURATION_ERROR,
                "responsible_party": ResponsibleParty.APPLICATION_DEVELOPER,
                "retryable": False,
                "user_action_required": True,
                "action_guidance": "在同一构建中定义数据库服务，使用服务名连接",
            }
        elif error_subcode == "INVALID_STATEFUL_ENDPOINT":
            return {
                "category": ErrorCategory.CONFIGURATION_ERROR,
                "responsible_party": ResponsibleParty.APPLICATION_DEVELOPER,
                "retryable": False,
                "user_action_required": True,
                "action_guidance": "检查数据库连接字符串格式",
            }
        elif error_subcode == "MISSING_BUILD_CONTEXT":
            return {
                "category": ErrorCategory.CONFIGURATION_ERROR,
                "responsible_party": ResponsibleParty.APPLICATION_DEVELOPER,
                "retryable": False,
                "user_action_required": True,
                "action_guidance": "修正 Compose build.context 路径或补齐缺失目录后重新构建",
            }
        elif error_subcode == "MISSING_DOCKERFILE":
            return {
                "category": ErrorCategory.CONFIGURATION_ERROR,
                "responsible_party": ResponsibleParty.APPLICATION_DEVELOPER,
                "retryable": False,
                "user_action_required": True,
                "action_guidance": "修正 Compose build.dockerfile 路径或补齐 Dockerfile 后重新构建",
            }
        elif error_subcode == "EMPTY_BASE_IMAGE_ARG":
            return {
                "category": ErrorCategory.CONFIGURATION_ERROR,
                "responsible_party": ResponsibleParty.APPLICATION_DEVELOPER,
                "retryable": False,
                "user_action_required": True,
                "action_guidance": "请在 Dockerfile 中直接为该 ARG 设置平台 Harbor boot-images 默认值（勿仅配置 build.args）后重新构建",
            }
        elif error_subcode == "BASE_IMAGE_PULL_FAILED":
            return {
                "category": ErrorCategory.CONFIGURATION_ERROR,
                "responsible_party": ResponsibleParty.APPLICATION_DEVELOPER,
                "retryable": False,
                "user_action_required": True,
                "action_guidance": "请直接在 Dockerfile 中改用平台 Harbor boot-images 已同步镜像（勿仅配置 build.args）后重新构建",
            }
        elif error_subcode == "UNSUPPORTED_PORT_BINDING":
            return {
                "category": ErrorCategory.CONFIGURATION_ERROR,
                "responsible_party": ResponsibleParty.APPLICATION_DEVELOPER,
                "retryable": False,
                "user_action_required": True,
                "action_guidance": "修改 Compose ports 配置（移除宿主机 IP 绑定或端口范围）后重新创建构建",
            }
        elif error_subcode == "UNSUPPORTED_COMPOSE_FIELD":
            return {
                "category": ErrorCategory.CONFIGURATION_ERROR,
                "responsible_party": ResponsibleParty.APPLICATION_DEVELOPER,
                "retryable": False,
                "user_action_required": True,
                "action_guidance": "移除或替换不受支持的 Compose 字段或特性后重新创建构建",
            }
        elif error_subcode == "INVALID_COMPOSE_CONFIG":
            return {
                "category": ErrorCategory.CONFIGURATION_ERROR,
                "responsible_party": ResponsibleParty.APPLICATION_DEVELOPER,
                "retryable": False,
                "user_action_required": True,
                "action_guidance": "修正 Compose 配置格式错误后重新创建构建",
            }
    elif error_code == "INFRASTRUCTURE_ERROR":
        if error_subcode == "BUILDER_PROXY_UNREACHABLE":
            return {
                "category": ErrorCategory.INFRASTRUCTURE_ERROR,
                "responsible_party": ResponsibleParty.PLATFORM,
                "retryable": False,
                "user_action_required": False,
                "action_guidance": "请联系平台检查构建机代理配置或代理服务状态",
            }
        elif error_subcode == "REGISTRY_UNREACHABLE":
            return {
                "category": ErrorCategory.INFRASTRUCTURE_ERROR,
                "responsible_party": ResponsibleParty.PLATFORM,
                "retryable": False,
                "user_action_required": False,
                "action_guidance": "请联系平台检查 Harbor 镜像仓库连通性与证书配置",
            }
    elif error_code == "DYNAMIC_ROUTE_ERROR":
        if error_subcode == "PROBE_TIMEOUT":
            return {
                "category": ErrorCategory.TIMEOUT_ERROR,
                "responsible_party": ResponsibleParty.APPLICATION_DEVELOPER,
                "retryable": False,
                "user_action_required": True,
                "action_guidance": "请排查服务启动或目标路由响应超时问题后重新构建",
            }
        elif error_subcode in {"PROBE_RESPONSE_TOO_LARGE", "SERVICE_UNREACHABLE", "ROUTE_ASSERTION_FAILED"}:
            return {
                "category": ErrorCategory.APPLICATION_RUNTIME_ERROR,
                "responsible_party": ResponsibleParty.APPLICATION_DEVELOPER,
                "retryable": False,
                "user_action_required": True,
                "action_guidance": "请查看 probe_result、dynamic_report_text 与容器日志修复应用路由后重新构建",
            }
    
    # 使用异常类型判断
    if exception is not None:
        exception_type = type(exception).__name__
        
        if isinstance(exception, ComposeConfigError):
            return {
                "category": ErrorCategory.CONFIGURATION_ERROR,
                "responsible_party": ResponsibleParty.APPLICATION_DEVELOPER,
                "retryable": False,
                "user_action_required": True,
                "action_guidance": "修改Compose配置后重新创建构建",
            }
        
        if isinstance(exception, BuildInputError):
            # BuildInputError without explicit code/subcode → unknown_error/unknown
            # Only BuildInputError with explicit code/subcode (from typed source) is configuration_error
            # 这里是fallback，保守分类为unknown
            return {
                "category": ErrorCategory.UNKNOWN_ERROR,
                "responsible_party": ResponsibleParty.UNKNOWN,
                "retryable": False,
                "user_action_required": False,
                "action_guidance": "构建输入验证失败，请联系平台排查具体原因",
            }
        
        if isinstance(exception, JenkinsError):
            # Jenkins错误可能是基础设施或应用构建失败
            # 仅failure_site不足以证明责任方（可能是节点离线/推镜像/平台凭据等）
            # 保守分类为未知，需要查看日志判断
            return {
                "category": ErrorCategory.UNKNOWN_ERROR,
                "responsible_party": ResponsibleParty.UNKNOWN,
                "retryable": False,
                "user_action_required": True,
                "action_guidance": "查看构建日志判断失败原因，或联系平台排查",
            }
        
        if isinstance(exception, DockerServiceError):
            # DockerServiceError可能是基础设施或应用运行时错误
            # 仅exception类型和failure_site不足以证明责任方
            # （可能是Docker API不可达/平台资源不足）
            # 保守分类为未知，不要求用户操作
            return {
                "category": ErrorCategory.UNKNOWN_ERROR,
                "responsible_party": ResponsibleParty.UNKNOWN,
                "retryable": False,
                "user_action_required": False,
                "action_guidance": "构建失败，请联系平台排查",
            }
    
    # 使用failure_site判断（次优）
    if failure_site == "poll_timeout":
        return {
            "category": ErrorCategory.TIMEOUT_ERROR,
            "responsible_party": ResponsibleParty.UNKNOWN,
            "retryable": False,
            "user_action_required": True,
            "action_guidance": "检查是否有正在运行的构建，避免重复创建",
        }
    
    # 未知错误（保守分类）
    return {
        "category": ErrorCategory.UNKNOWN_ERROR,
        "responsible_party": ResponsibleParty.UNKNOWN,
        "retryable": False,
        "user_action_required": False,  # 未知错误不要求用户操作
        "action_guidance": "构建失败，请联系平台排查",
    }


def enrich_error_detail(
    error_detail: dict[str, Any] | None,
    exception: Exception | None = None,
    *,
    evidence_texts: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """enrichment existing error_detail with classification fields
    
    Args:
        error_detail: 现有的error_detail字典
        exception: 原始异常对象
        evidence_texts: 额外证据文本（如 raw_log_excerpt），用于高置信识别
        
    Returns:
        增强后的error_detail，包含category, responsible_party, retryable等字段和安全summary
    """
    if error_detail is None:
        error_detail = {}
    
    # 不能提前返回：即使已有分类字段，也必须安全规范化summary/remediation
    # 已有的category/responsible_party可能来自不可信源，summary也可能含secret

    harbor_registry = error_detail.get("harbor_registry") if isinstance(error_detail.get("harbor_registry"), str) else None
    code = error_detail.get("code")
    subcode = error_detail.get("subcode")
    needs_inference = (not code or code == "UNKNOWN_CODE") or (not subcode or subcode == "UNKNOWN_SUBCODE")
    if needs_inference:
        inferred = infer_error_from_evidence(
            error_detail.get("reason"),
            error_detail.get("cause"),
            error_detail.get("summary"),
            error_detail.get("location"),
            *(evidence_texts or ()),
            str(exception) if exception is not None else None,
            harbor_registry=harbor_registry,
        )
        if inferred:
            error_detail = {**error_detail, **inferred}
    
    # 提取现有字段用于分类
    classification = classify_error(
        exception=exception,
        error_code=error_detail.get("code"),
        error_subcode=error_detail.get("subcode"),
        failure_site=error_detail.get("failure_site"),
        exception_type=error_detail.get("exception_type"),
        summary=error_detail.get("summary"),
    )
    
    # 强制覆盖所有分类字段（不信任来路不明的已有值）
    result = {**error_detail}
    for key, value in classification.items():
        # 将枚举值转换为字符串（.value）
        if isinstance(value, (ErrorCategory, ResponsibleParty)):
            result[key] = value.value
        else:
            result[key] = value
    
    # 确保summary和remediation字段存在且安全（从模板生成）
    # 不信任任何传入的summary/remediation/error字段
    if result.get("code") and result.get("subcode"):
        # 从模板生成summary和remediation
        result["summary"] = get_safe_summary_from_template(
            result["code"],
            result["subcode"],
            result  # 传入整个result作为metadata（包含白名单字段）
        )
        result["remediation"] = get_safe_remediation_from_template(
            result["code"],
            result["subcode"],
            result
        )
    else:
        # 无code/subcode：仅允许精确匹配的受控平台常量消息表
        # 任何任意异常消息不能因短/中文/不含关键词而原样公开
        # 不能使用任意已有action_guidance作模板（可能含注入）
        SAFE_PLATFORM_MESSAGES = {
            "未进行路由静态检查, 无法交付构建任务",
            "Route check service is not configured",
        }
        if exception:
            exc_msg = str(exception)
            # 只保留精确匹配的受控平台常量
            if exc_msg in SAFE_PLATFORM_MESSAGES:
                result["summary"] = exc_msg
            else:
                # 其他任意消息，使用固定中文模板（不信任action_guidance）
                result["summary"] = "构建失败，请联系平台排查"
        else:
            result["summary"] = "构建失败，请联系平台排查"
        result["remediation"] = "联系平台排查具体原因"
    
    # 确保code和subcode字段存在且不为null
    # code/subcode缺失时必须明确设置，不允许null
    if not result.get("code"):
        result["code"] = "UNKNOWN_CODE"
    if not result.get("subcode"):
        result["subcode"] = "UNKNOWN_SUBCODE"
    
    # 确保recognized字段存在且正确
    # 只有白名单组合才算recognized（不能仅判断code/subcode非UNKNOWN占位）
    RECOGNIZED_COMBINATIONS = {
        ("COMPOSE_CONFIG_ERROR", "MISSING_ENVIRONMENT_VARIABLES"),
        ("COMPOSE_CONFIG_ERROR", "EXTERNAL_STATEFUL_ENDPOINT"),
        ("COMPOSE_CONFIG_ERROR", "INVALID_STATEFUL_ENDPOINT"),
        ("COMPOSE_CONFIG_ERROR", "UNSUPPORTED_GIT_BIND_MOUNT"),
        ("COMPOSE_CONFIG_ERROR", "MISSING_BUILD_CONTEXT"),
        ("COMPOSE_CONFIG_ERROR", "MISSING_DOCKERFILE"),
        ("COMPOSE_CONFIG_ERROR", "EMPTY_BASE_IMAGE_ARG"),
        ("COMPOSE_CONFIG_ERROR", "BASE_IMAGE_PULL_FAILED"),
        ("COMPOSE_CONFIG_ERROR", "UNSUPPORTED_PORT_BINDING"),
        ("COMPOSE_CONFIG_ERROR", "UNSUPPORTED_COMPOSE_FIELD"),
        ("COMPOSE_CONFIG_ERROR", "INVALID_COMPOSE_CONFIG"),
        ("INFRASTRUCTURE_ERROR", "BUILDER_PROXY_UNREACHABLE"),
        ("INFRASTRUCTURE_ERROR", "REGISTRY_UNREACHABLE"),
        ("DYNAMIC_ROUTE_ERROR", "ROUTE_ASSERTION_FAILED"),
        ("DYNAMIC_ROUTE_ERROR", "PROBE_RESPONSE_TOO_LARGE"),
        ("DYNAMIC_ROUTE_ERROR", "PROBE_TIMEOUT"),
        ("DYNAMIC_ROUTE_ERROR", "SERVICE_UNREACHABLE"),
    }
    code = result.get("code")
    subcode = result.get("subcode")
    if (code, subcode) in RECOGNIZED_COMBINATIONS:
        result["recognized"] = True
    else:
        result["recognized"] = False
    
    # 生成summary前需要先过滤字段，但summary生成需要missing_variables
    # 所以在生成summary后再过滤
    
    # 深层清理不安全的字段：只保留白名单字段
    # 安全白名单字段：code, subcode, category, responsible_party, retryable, user_action_required,
    #                 action_guidance, summary, remediation（从模板生成）, recognized, failure_site, build_id,
    #                 endpoint_variable, missing_variables（需深层验证）, config_path, check_scope, service（合法元数据）
    safe_fields = {
        "code", "subcode", "category", "responsible_party", "retryable",
        "user_action_required", "action_guidance", "summary", "remediation", "recognized",
        "failure_site", "build_id", "stage", "source",
        # 白名单元数据（已通过_sanitize_metadata验证或为合法技术字段）
        "endpoint_variable", "missing_variables", "config_path", "check_scope", "service",
        "compose_fields",
        "build_context_path", "dockerfile_path", "base_image",
        "base_image_arg", "suggested_base_images",
        "route_path", "http_status", "probe_error_type",
        "cause", "location", "jenkins_build_number", "console_line",
        "exception_type",  # 保留但不信任
    }
    
    # 移除不在白名单的字段（如error, detail等可能含secret）
    result = {k: v for k, v in result.items() if k in safe_fields}
    
    # 对missing_variables与白名单上下文元数据做深层过滤（删除value或非法输入）
    if "missing_variables" in result:
        result = dict(result)  # 确保是可变dict
        result["missing_variables"] = _sanitize_metadata({"missing_variables": result["missing_variables"]}).get("missing_variables", [])
    for field in ("base_image", "base_image_arg", "suggested_base_images", "route_path", "http_status", "probe_error_type", "compose_fields"):
        if field in result:
            result = dict(result)
            sanitized_value = _sanitize_metadata({field: result[field]}).get(field)
            if sanitized_value is not None:
                result[field] = sanitized_value
            else:
                result.pop(field, None)
    
    return result
