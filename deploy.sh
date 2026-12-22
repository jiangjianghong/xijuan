#!/bin/bash

# 文档解析系统 Docker 部署脚本
# 用法: ./deploy.sh [--no-cache] [--prune-own] | --restart

set -euo pipefail

# 颜色定义
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

# 项目配置
PROJECT_NAME="wanz-prase2-001"
SERVICE_NAME="wanz-prase2"
CONTAINER_NAME="xijuan"
COMPOSE_FILE="docker-compose.yaml"
APP_PORT="${APP_PORT:-5019}"
HEALTH_URL="http://localhost:${APP_PORT}/health"
HEALTH_TIMEOUT=60
HEALTH_INTERVAL=2
STOP_TIMEOUT=45

LATEST_IMAGE="${PROJECT_NAME}:latest"
PREV_IMAGE="${PROJECT_NAME}:prev"
NEXT_IMAGE="${PROJECT_NAME}:next"
DOCKER_COMPOSE_CMD=()
HAS_PREV_IMAGE="false"

# 日志函数
log_info() {
    echo -e "${GREEN}[INFO]${NC} $1"
}

log_warn() {
    echo -e "${YELLOW}[WARN]${NC} $1"
}

log_error() {
    echo -e "${RED}[ERROR]${NC} $1"
}

# 检测 docker compose 命令
detect_compose_command() {
    if docker compose version > /dev/null 2>&1; then
        DOCKER_COMPOSE_CMD=(docker compose)
    elif command -v docker-compose > /dev/null 2>&1; then
        DOCKER_COMPOSE_CMD=(docker-compose)
    else
        log_error "未找到 docker compose 或 docker-compose 命令"
        exit 1
    fi
    log_info "使用命令: ${DOCKER_COMPOSE_CMD[*]}"
}

# 检查 Docker 是否运行
check_docker() {
    if ! docker info > /dev/null 2>&1; then
        log_error "Docker 未运行，请先启动 Docker"
        exit 1
    fi
    log_info "Docker 运行正常"
}

# 检查 docker-compose 文件是否存在
check_compose_file() {
    if [ ! -f "$COMPOSE_FILE" ]; then
        log_error "找不到 $COMPOSE_FILE 文件"
        exit 1
    fi
}

# 检查配置文件是否存在
check_config() {
    if [ ! -f "configs/config.yaml" ]; then
        log_error "找不到 configs/config.yaml 配置文件"
        exit 1
    fi
    log_info "配置文件检查通过"
}

# 将当前 :latest 镜像标记为 :prev 以便失败回滚（不停止运行中的旧容器）
backup_current_image() {
    if docker image inspect "$LATEST_IMAGE" > /dev/null 2>&1; then
        log_info "标记当前镜像 ${LATEST_IMAGE} -> ${PREV_IMAGE}"
        docker tag "$LATEST_IMAGE" "$PREV_IMAGE"
        HAS_PREV_IMAGE="true"
    else
        log_warn "未发现现有 ${LATEST_IMAGE}，首次部署无 :prev 回滚镜像"
        HAS_PREV_IMAGE="false"
    fi
}

# 构建新镜像到临时标签 :next（构建期间旧容器持续在线提供服务）
build_next_image() {
    local no_cache="$1"
    local build_args=(-f Dockerfile -t "$NEXT_IMAGE")

    log_info "开始构建新镜像 ${NEXT_IMAGE}（旧容器保持在线）..."
    if [ "$no_cache" = "true" ]; then
        log_info "使用 --no-cache 模式构建"
        build_args+=(--no-cache)
    fi

    if ! docker build "${build_args[@]}" .; then
        log_error "新镜像构建失败，旧容器仍在正常运行，未中断服务"
        exit 1
    fi
    log_info "新镜像构建完成: ${NEXT_IMAGE}"
}

# 优雅停止并删除现有应用容器
stop_existing_container() {
    log_info "检查现有容器..."

    if docker ps -a --format '{{.Names}}' | grep -qx "${CONTAINER_NAME}"; then
        log_warn "发现已存在的应用容器: ${CONTAINER_NAME}"
        log_info "正在优雅停止应用容器（超时 ${STOP_TIMEOUT}s）..."
        docker stop -t "${STOP_TIMEOUT}" "${CONTAINER_NAME}" > /dev/null 2>&1 || true
        docker rm "${CONTAINER_NAME}" > /dev/null 2>&1 || true
        log_info "应用容器已停止并移除"
    else
        log_info "未发现现有应用容器"
    fi
}

# 启动容器（不再触发构建，使用已切换好的 :latest）
start_container() {
    log_info "启动应用容器..."
    "${DOCKER_COMPOSE_CMD[@]}" -f "$COMPOSE_FILE" up -d --no-build
}

# 探测 /health 接口是否就绪
probe_health() {
    if command -v curl > /dev/null 2>&1; then
        curl -sf --max-time 3 "$HEALTH_URL" > /dev/null 2>&1
    elif command -v python3 > /dev/null 2>&1; then
        python3 -c "import urllib.request; urllib.request.urlopen('${HEALTH_URL}', timeout=3).close()" > /dev/null 2>&1
    elif command -v python > /dev/null 2>&1; then
        python -c "import urllib.request; urllib.request.urlopen('${HEALTH_URL}', timeout=3).close()" > /dev/null 2>&1
    else
        log_error "未找到 curl / python3 / python，无法执行健康探活"
        return 1
    fi
}

# 循环探活 /health，最长等待 timeout 秒
wait_for_health() {
    local timeout_sec="$1"
    local elapsed=0

    log_info "开始探活 ${HEALTH_URL}（最长等待 ${timeout_sec}s）..."
    while [ "$elapsed" -lt "$timeout_sec" ]; do
        if ! docker ps --format '{{.Names}}' | grep -qx "${CONTAINER_NAME}"; then
            log_error "容器 ${CONTAINER_NAME} 未处于运行状态，提前结束探活"
            return 1
        fi
        if probe_health; then
            log_info "健康检查通过（耗时 ${elapsed}s）"
            return 0
        fi
        sleep "$HEALTH_INTERVAL"
        elapsed=$((elapsed + HEALTH_INTERVAL))
    done

    log_error "健康检查超时（${timeout_sec}s）：${HEALTH_URL}"
    return 1
}

# 探活失败后自动回滚至 :prev
rollback_to_prev() {
    log_warn "注意：因宿主机挂载 .:/app:ro，如需回滚代码请同步回退宿主机 git commit"
    if [ "$HAS_PREV_IMAGE" != "true" ]; then
        log_error "无可用回滚镜像 ${PREV_IMAGE}，请检查日志: docker logs ${CONTAINER_NAME}"
        exit 1
    fi

    log_error "新镜像探活失败，正在自动回滚至 ${PREV_IMAGE} ..."
    stop_existing_container
    docker tag "$PREV_IMAGE" "$LATEST_IMAGE"
    start_container
    if ! wait_for_health "$HEALTH_TIMEOUT"; then
        log_warn "回滚后的容器未在 ${HEALTH_TIMEOUT}s 内通过探活，请检查日志: docker logs ${CONTAINER_NAME}"
    else
        log_info "已成功回滚至 ${PREV_IMAGE}"
    fi
    log_warn "因宿主机挂载 .:/app:ro，如需回滚代码请同步回退宿主机 git commit"
    exit 1
}

# 仅清理本项目除 :latest 外的历史 tag（绝不全局清理其他项目或悬空镜像）
prune_own_images() {
    log_info "清理本项目历史镜像 tag（保留 ${LATEST_IMAGE}）..."
    local tag
    while IFS= read -r tag; do
        [ -z "$tag" ] && continue
        if [ "$tag" = "$LATEST_IMAGE" ] || [ "$tag" = "${PROJECT_NAME}:<none>" ]; then
            continue
        fi
        log_info "移除本项目历史 tag: ${tag}"
        docker rmi "$tag" > /dev/null 2>&1 || true
    done < <(docker images --format '{{.Repository}}:{{.Tag}}' "$PROJECT_NAME" 2>/dev/null || true)
    log_info "本项目历史 tag 清理完成"
}

# 显示容器状态
show_status() {
    echo ""
    log_info "容器状态:"
    "${DOCKER_COMPOSE_CMD[@]}" -f "$COMPOSE_FILE" ps
}

# 主函数
main() {
    local no_cache="false"
    local restart_only="false"
    local prune_own="false"

    # 解析参数
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --restart)
                restart_only="true"
                shift
                ;;
            --no-cache)
                no_cache="true"
                shift
                ;;
            --prune-own)
                prune_own="true"
                shift
                ;;
            -h|--help)
                echo "用法: $0 [选项]"
                echo ""
                echo "选项:"
                echo "  --restart     仅重启现有服务，使挂载的代码生效（不构建、不删除容器）"
                echo "  --no-cache    构建镜像时禁用缓存（旧容器保持在线直到新镜像构建成功）"
                echo "  --prune-own   部署探活成功后，仅清理本项目除 :latest 外的历史 tag"
                echo "  -h, --help    显示帮助信息"
                exit 0
                ;;
            *)
                log_error "未知参数: $1"
                echo "使用 -h 或 --help 查看帮助"
                exit 1
                ;;
        esac
    done

    if [ "$restart_only" = "true" ] && [ "$no_cache" = "true" ]; then
        log_error "--restart 与 --no-cache 不能同时使用"
        exit 1
    fi

    echo "=========================================="
    echo "  文档解析系统 Docker 部署"
    echo "=========================================="
    echo ""

    # 执行前置检查
    check_docker
    detect_compose_command
    check_compose_file
    check_config

    if [ "$restart_only" = "true" ]; then
        if [ -z "$("${DOCKER_COMPOSE_CMD[@]}" -f "$COMPOSE_FILE" ps -a -q "$SERVICE_NAME")" ]; then
            log_error "服务容器不存在，请先运行 ./deploy.sh 完成首次部署"
            exit 1
        fi
        log_info "重启应用服务，加载宿主机最新代码..."
        "${DOCKER_COMPOSE_CMD[@]}" -f "$COMPOSE_FILE" restart "$SERVICE_NAME"
        if ! wait_for_health "$HEALTH_TIMEOUT"; then
            log_error "重启后健康检查未通过，请检查日志: docker logs ${CONTAINER_NAME}"
            exit 1
        fi
        show_status
        log_info "已执行重启并通过探活，服务地址: http://localhost:${APP_PORT}"
        return
    fi

    # ① 标记当前镜像为 :prev（不断服）
    backup_current_image

    # ② 构建新镜像为 :next（此时旧容器仍在线提供服务）
    build_next_image "$no_cache"

    # ③ 构建成功后，优雅停止旧容器并切 tag 启动 :latest
    stop_existing_container
    docker tag "$NEXT_IMAGE" "$LATEST_IMAGE"
    start_container

    # ④ 循环探活 /health 最长 60s；⑤ 失败自动回滚 :prev
    if ! wait_for_health "$HEALTH_TIMEOUT"; then
        rollback_to_prev
    fi

    # 部署成功，移除临时 :next tag（不影响 :latest）
    docker rmi "$NEXT_IMAGE" > /dev/null 2>&1 || true

    # 可选清理本项目历史 tag
    if [ "$prune_own" = "true" ]; then
        prune_own_images
    fi

    show_status

    echo ""
    log_info "部署完成! 服务地址: http://localhost:${APP_PORT}  API 文档: http://localhost:${APP_PORT}/docs"
}

# 执行主函数
main "$@"
