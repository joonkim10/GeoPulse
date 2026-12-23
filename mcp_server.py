"""Standalone authenticated Streamable HTTP MCP server for GeoPulse."""

# ── 표준 라이브러리 임포트 ──────────────────────────────────────────────
import logging  # 로깅 프레임워크
from logging.handlers import RotatingFileHandler  # 크기 기반 로그 로테이션 핸들러
import os  # 환경변수 읽기용
from pathlib import Path  # 파일 경로 조작용
from threading import Thread  # 백그라운드 스레드 실행용
from http.server import ThreadingHTTPServer  # 멀티스레드 HTTP 서버 (관리자 UI용)

# ── 서드파티 임포트 ─────────────────────────────────────────────────────
from mcp.server.transport_security import (
    TransportSecuritySettings,
)  # MCP 전송 보안 설정 (DNS rebinding 방어 등)
import uvicorn  # ASGI 서버 실행기

# ── GeoPulse MCP 내부 모듈 임포트 ───────────────────────────────────────
from geopulse_mcp.admin_proxy import AdminProxyMiddleware  # 관리자 프록시 미들웨어
from geopulse_mcp.config import (
    MCPConfig,
    MCPConfigurationError,
    MCP_PATH,
)  # MCP 설정/예외/경로 상수
from geopulse_mcp.controls import (
    RequestGuardMiddleware,
)  # 요청 가드 미들웨어 (속도 제한/타임아웃)
from geopulse_mcp.tools import build_server  # MCP 서버 빌더


# ── 모듈 상수 ───────────────────────────────────────────────────────────
# 이 파일이 위치한 디렉토리를 프로젝트 루트로 사용
ROOT_DIR = Path(__file__).resolve().parent
# 로그 디렉토리 경로: <루트>/data/logs
LOG_DIR = ROOT_DIR / "data" / "logs"
# MCP 서버 전용 로거
LOGGER = logging.getLogger("geopulse.mcp")


def _configure_logging():
    """MCP 서버 로깅을 설정한다. 로테이션 파일 핸들러를 1회만 부착한다."""
    # 로그 디렉토리가 없으면 생성 (중간 디렉토리 포함)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    # 이미 RotatingFileHandler가 부착되어 있지 않은 경우에만 추가 (중복 방지)
    if not any(isinstance(handler, RotatingFileHandler) for handler in LOGGER.handlers):
        # 로테이션 파일 핸들러 생성: 2MB × 3개 백업
        handler = RotatingFileHandler(
            LOG_DIR / "mcp-server.log",
            maxBytes=2 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        # 로그 포맷 설정: ISO 타임스탬프 + 레벨 + 로거명 + 메시지
        handler.setFormatter(
            logging.Formatter(
                "%(asctime)sZ %(levelname)s %(name)s %(message)s",
                datefmt="%Y-%m-%dT%H:%M:%S",
            )
        )
        # ── 40행: 타임스탬프 변환기를 UTC(gmtime)로 설정 ──────────────
        # __import__("time")로 time 모듈을 동적으로 임포트한 뒤 gmtime 함수를
        # formatter.converter에 할당한다. (접미사 'Z'와 일관된 UTC 시각 출력)
        handler.formatter.converter = __import__("time").gmtime
        # 로거에 핸들러 부착
        LOGGER.addHandler(handler)
    # 로거 레벨을 INFO로 설정
    LOGGER.setLevel(logging.INFO)
    # 루트 로거로 전파하지 않음 (중복 출력 방지)
    LOGGER.propagate = False

    # 자식 로거들 설정 (인증/HTTP 관련)
    for name in ("geopulse.mcp.auth", "geopulse.mcp.http"):
        child = logging.getLogger(name)
        # 자식 로거 레벨을 INFO로 설정
        child.setLevel(logging.INFO)
        # 부모(geopulse.mcp)로 전파 허용 → 파일 핸들러로 기록됨
        child.propagate = True


def create_app(config=None, token_verifier=None):
    """Build the SDK's Streamable HTTP ASGI app with Auth0 and request limits."""
    # 설정이 없으면 환경변수에서 로드
    config = config or MCPConfig.from_env()
    # MCP 서버 인스턴스 생성 (토큰 검증기 전달)
    server = build_server(config, token_verifier=token_verifier)
    # SDK의 Streamable HTTP ASGI 앱 생성
    app = server.streamable_http_app(
        streamable_http_path=MCP_PATH,  # MCP 엔드포인트 경로
        json_response=True,  # JSON 응답 사용
        stateless_http=True,  # 무상태 HTTP 모드 (세션 유지 안 함)
        max_request_body_size=256 * 1024,  # 요청 본문 최대 256KB
        # 전송 보안 설정: DNS 리바인딩 공격 방어
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,  # DNS 리바인딩 보호 활성화
            allowed_hosts=list(config.allowed_hosts),  # 허용 호스트 목록
            allowed_origins=list(config.allowed_origins),  # 허용 Origin 목록
            validate_host=True,  # Host 헤더 검증
            validate_origin=True,  # Origin 헤더 검증
        ),
        host=config.host,  # 바인딩 호스트
    )
    # 요청 가드 미들웨어 추가 (속도 제한 + 타임아웃)
    app.add_middleware(
        RequestGuardMiddleware,
        rate_limit_per_minute=config.rate_limit_per_minute,  # 분당 요청 제한
        timeout_seconds=config.request_timeout_seconds,  # 요청 타임아웃
    )
    # 관리자 프록시 미들웨어 추가 (내부 관리자 서버로 프록시)
    app.add_middleware(
        AdminProxyMiddleware,
        host="127.0.0.1",  # 로컬호스트 바인딩
        port=int(
            os.environ.get("GEOPULSE_ADMIN_INTERNAL_PORT", "5001")
        ),  # 내부 관리자 포트
    )
    # 앱과 서버 인스턴스 반환
    return app, server


def _start_admin_http_server():
    """내부 관리자 HTTP 서버를 백그라운드 스레드로 시작한다."""
    # admin_server 모듈을 함수 내에서 임포트 (순환 임포트 방지)
    import admin_server

    try:
        # 내부 관리자 포트 읽기 (기본 5001)
        internal_port = int(os.environ.get("GEOPULSE_ADMIN_INTERNAL_PORT", "5001"))
    except ValueError:
        # 정수가 아니면 즉시 종료
        raise SystemExit("GEOPULSE_ADMIN_INTERNAL_PORT must be an integer") from None
    # 포트 범위 검증 (1~65535)
    if not 1 <= internal_port <= 65_535:
        raise SystemExit("GEOPULSE_ADMIN_INTERNAL_PORT must be between 1 and 65535")

    # admin_server의 로깅 설정 호출
    admin_server._setup_server_logger()
    # 멀티스레드 HTTP 서버 생성 (로컬호스트 바인딩, AdminHandler 사용)
    server = ThreadingHTTPServer(
        ("127.0.0.1", internal_port),
        admin_server.AdminHandler,
    )
    # 데몬 스레드로 설정 (메인 프로세스 종료 시 함께 종료)
    server.daemon_threads = True
    # 백그라운드 스레드로 serve_forever 실행
    Thread(
        target=server.serve_forever,
        name="geopulse-admin-internal",
        daemon=True,
    ).start()
    # 서버 인스턴스 반환 (종료 시 shutdown용)
    return server


def main():
    """MCP 서버 + 관리자 UI + 정적 데모를 하나의 프로세스로 실행한다."""
    # 로깅 설정
    _configure_logging()
    try:
        # 환경변수에서 MCP 설정 로드
        config = MCPConfig.from_env()
    except MCPConfigurationError as error:
        # 설정 오류 시 로그 기록 후 종료 코드 2로 종료
        LOGGER.error("MCP server configuration is incomplete: %s", error)
        raise SystemExit(2) from None

    # 배포 프로세스는 MCP + 정적 데모 + 보호된 관리자 UI를 모두 서빙
    # 관리자 UI 인증 필수로 설정
    os.environ["GEOPULSE_ADMIN_AUTH_REQUIRED"] = "1"
    # 내부 관리자 HTTP 서버 시작
    admin_server = _start_admin_http_server()
    # MCP ASGI 앱 생성
    app, _server = create_app(config)
    # 시작 로그 기록
    LOGGER.info(
        "Starting GeoPulse web and MCP service host=%s port=%s path=%s",
        config.host,
        config.port,
        MCP_PATH,
    )
    try:
        # uvicorn으로 ASGI 앱 서빙
        uvicorn.run(
            app,
            host=config.host,  # 바인딩 호스트
            port=config.port,  # 바인딩 포트
            access_log=False,  # 액세스 로그 비활성화 (별도 로깅 사용)
            log_level=os.environ.get(
                "MCP_LOG_LEVEL", "info"
            ).lower(),  # 로그 레벨 (환경변수)
            server_header=False,  # Server 헤더 노출 비활성화
        )
    finally:
        # 종료 시 관리자 서버 정리
        admin_server.shutdown()
        admin_server.server_close()


# 스크립트로 직접 실행될 때만 main() 호출
if __name__ == "__main__":
    main()
