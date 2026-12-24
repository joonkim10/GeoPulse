# GeoPulse 관리자 인증

관리자 화면과 분석 백엔드는 별도 서비스로 실행할 수 있습니다.
`admin_dashboard/server.py`는 기존 관리자 HTML/CSS/JS를 제공하고
`GEOPULSE_BACKEND_URL`에 설정된 백엔드로 `/api/admin/*` 요청을 프록시합니다.
이 서버는 파이프라인 코드나 산출물에 접근하지 않습니다. 백엔드가 중지되어도
관리자 화면은 열리며 API 요청은 연결 오류를 반환합니다.

## Auth0 설정

1. Auth0에서 관리자 API를 만들고, 그 API 전용 Identifier를 지정합니다.
2. `geopulse:admin` 권한을 관리자 API에 추가하고, RBAC와 access token의 permissions 포함을 활성화합니다.
3. 관리자 계정에만 해당 권한을 부여합니다.
4. Auth0 SPA 애플리케이션에 관리자 대시보드의 callback, logout URL, Web Origin을 등록합니다.
   Callback URL은 `https://<dashboard-host>/admin-auth/callback`이며,
   Logout URL과 Web Origin은 `https://<dashboard-host>/`입니다.
5. Auth0 설정값은 분석 백엔드와 독립 관리자 서버 양쪽에 설정합니다.

| 변수 | 용도 |
| --- | --- |
| `AUTH0_ISSUER_URL` | Auth0 tenant issuer 주소. 끝에 `/`를 포함합니다. |
| `GEOPULSE_ADMIN_AUDIENCE` | 관리자 API Identifier |
| `GEOPULSE_ADMIN_CLIENT_ID` | Auth0 SPA 애플리케이션 Client ID |
| `GEOPULSE_ADMIN_SUBJECTS` | 관리자 허용 목록. Auth0 사용자 `sub` 값들을 쉼표로 구분합니다. |
| `GEOPULSE_ADMIN_AUTH_REQUIRED` | `1`; 인증을 강제로 활성화합니다. |
| `GEOPULSE_BACKEND_API_ONLY` | `1`; 백엔드가 관리자·사용자 페이지를 제공하지 않게 합니다. |
| `PORT` | 백엔드가 수신할 포트입니다. |

Client ID와 audience는 로그인 구성에 필요한 공개 식별자이며 비밀 키가 아닙니다. 서버는 서명, issuer, audience, 승인된 client, `geopulse:admin` 권한, `sub` 허용 목록을 확인합니다. 설정이 빠지면 공개 서비스는 동작할 수 있지만 관리자 API는 닫힌 상태로 응답합니다.

## Replit 통합 관리자용 공용 비밀번호

Replit 통합 서버(`admin_server.py`)의 `/admin` 화면은 공용 비밀번호를
사용합니다. 인증은 기본적으로 필요하며, 인증이 활성화된 상태에서 해시나
서명 키가 빠지면 로그인 화면에 설정 안내가 표시되고 관리자 API는 차단됩니다.
관리 비밀번호 원문을 보내거나 로그에 남기지 말고, Replit Secrets에 다음 값을
설정하세요.

| 변수 | 용도 |
| --- | --- |
| `GEOPULSE_ADMIN_PASSWORD_HASH` | `vercel-admin-dashboard/README.md` 절차로 생성한 scrypt 해시 |
| `GEOPULSE_ADMIN_PASSWORD_SESSION_SECRET` | 32바이트 이상의 비밀 세션 서명 키 |
| `GEOPULSE_ADMIN_AUTH_REQUIRED` | 기본 활성화. 신뢰할 수 있는 로컬 개발에서만 `0`으로 끌 수 있습니다. |

로그인 세션은 HttpOnly, SameSite 쿠키로 발급하며 8시간 후 만료됩니다.
로그인 시도는 출처 검증과 IP별 실패 횟수 제한을 적용합니다. 로그인 API는
비밀번호나 해시를 로그에 쓰지 않습니다. Replit 미리보기 화면에서 로그인하려면
두 비밀값을 모두 설정한 뒤 관리자 서버를 재시작해야 합니다.

## Vercel 관리자용 공용 비밀번호

독립 Vercel 관리자 대시보드는 공용 비밀번호만 사용하며 Auth0 설정을
요구하지 않습니다. `admin_dashboard/server.py`의 독립 Python 관리자 화면은
Auth0를 계속 사용합니다. 비밀번호 원문과 scrypt 해시는 Vercel에 두고,
GeoPulse 백엔드는 같은
`GEOPULSE_ADMIN_PASSWORD_SESSION_SECRET`으로 Vercel이 발급한 60초 서명
assertion만 검증합니다. 이 흐름은 백엔드 API에서 Auth0 권한 검사를 우회하지
않으며, pipeline 처리 코드는 변경하지 않습니다.

백엔드 환경변수:

| 변수 | 용도 |
| --- | --- |
| `GEOPULSE_ADMIN_PASSWORD_SESSION_SECRET` | Vercel과 백엔드에 동일하게 설정하는 32바이트 이상의 비밀 서명 키 |
| `GEOPULSE_ADMIN_AUTH_REQUIRED` | `1`; Auth0 bearer 또는 유효한 Vercel 서명 assertion을 요구합니다. |

Vercel만 사용하는 경우 `GEOPULSE_ADMIN_PASSWORD_HASH`는 Vercel 서버 환경변수에
추가하고 백엔드에는 해시를 두지 않습니다. Replit 통합 `/admin`에도 같은
비밀번호 로그인을 사용할 경우에만 같은 해시를 Replit Secrets에도 추가합니다.
해시 생성 방법과 Vercel 설정 절차는 `vercel-admin-dashboard/README.md`를
참고하세요. 실제 비밀번호, 해시, 서명 키를 GitHub나 로그에 넣지 마세요.

## RunPod Pod 관리

RunPod 제어 요청은 분석 백엔드가 아니라 독립 관리자 서버가 RunPod REST API에 직접 보냅니다. 다음 값은 관리자 서버의 환경변수로만 설정합니다.

| 변수 | 용도 |
| --- | --- |
| `RUNPOD_API_KEY` | RunPod REST API 인증용 비밀 키 |
| `RUNPOD_POD_ID` | 시작·중지·재시작을 허용할 기존 Pod ID |
| `RUNPOD_BACKEND_PORT` | Pod 안의 GeoPulse HTTP 포트, 기본값 `8000` |
| `RUNPOD_BACKEND_URL` | Pod proxy를 쓰지 않을 때 사용할 HTTPS 주소 |

API 키를 브라우저, 백엔드, 소스 코드, 요청 로그에 전달하지 않습니다. 관리 API는 `GET /v1/pods/{podId}`와 `POST /v1/pods/{podId}/start|stop|restart`만 사용합니다. Pod 삭제/Terminate 경로는 제공하지 않습니다. 중지와 재시작은 대문자 `STOP` 확인이 필요합니다.

Pod 상태와 백엔드 Health Check는 별도로 표시합니다. RunPod Pod proxy를 사용하는 기본 주소는 `https://{RUNPOD_POD_ID}-{RUNPOD_BACKEND_PORT}.proxy.runpod.net`이며, 파이프라인 실행은 `/healthz`가 GeoPulse 백엔드임을 확인한 뒤에만 활성화됩니다.

## 별도 서비스 실행

RunPod 또는 분석 백엔드 호스트에서:

```bash
PORT=8000 GEOPULSE_BACKEND_API_ONLY=1 GEOPULSE_ADMIN_AUTH_REQUIRED=1 \
  python admin_server.py
```

관리자 전용 호스트에서, 기존 `web/` 디렉터리와 함께:

```bash
PORT=8080 RUNPOD_BACKEND_PORT=8000 \
  python admin_dashboard/server.py
```

대시보드 서버는 HTTPS 백엔드 주소를 요구합니다. 로컬 개발을 위해
`http://localhost` 또는 loopback 주소만 예외로 허용합니다. 대시보드와
백엔드 사이의 API 인증은 Auth0 bearer token으로 백엔드가 매 요청마다
검증합니다. 사용자가 API를 직접 호출해도 인증 및 관리자 권한 검증을 우회할
수 없습니다. 자세한 실행, 배포, API 경로는 루트 `README.md`를 참고하세요.

기존 통합 개발 서버는 Replit 미리보기 호환성을 위해 유지되며, 해당 서버의
`/admin`은 위 Replit 통합 관리자용 공용 비밀번호 인증을 사용합니다.
