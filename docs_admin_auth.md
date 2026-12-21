# GeoPulse 관리자 인증

Cloud Run에서는 `mcp_server.py`가 `/mcp`와 웹 화면을 같은 호스트에서 제공합니다. 공개 메인 페이지(`/`)는 정적 데모이며 파이프라인 API를 호출하지 않습니다. 관리자 화면(`/admin`, `/files`, `/logs`, `/code`)과 `/api/admin/*` 요청만 Auth0로 보호합니다.

## Auth0 설정

MCP API와 관리자 API는 분리된 audience를 사용합니다. 기존 `AUTH0_AUDIENCE` 값은 `/mcp`용으로 그대로 두고 아래 작업을 별도로 진행합니다.

1. Auth0에서 관리자 API를 만들고, MCP API와 다른 Identifier를 지정합니다.
2. `geopulse:admin` 권한을 관리자 API에 추가하고, RBAC와 access token의 permissions 포함을 활성화합니다.
3. 관리자 계정에만 해당 권한을 부여합니다.
4. Auth0의 SPA 애플리케이션을 설정하고, 허용된 Callback URL에 `https://<공개-호스트>/admin-auth/callback`, Logout URL과 Web Origin에 `https://<공개-호스트>/`를 등록합니다. Replit 미리보기에서 로그인도 시험한다면 그 미리보기 origin도 각 허용 목록에 추가합니다.
5. Replit Secrets에서 다음 변수를 설정합니다.

| 변수 | 용도 |
| --- | --- |
| `AUTH0_ISSUER_URL` | 기존 Auth0 issuer 주소. 끝에 `/`를 포함합니다. |
| `GEOPULSE_ADMIN_AUDIENCE` | 관리자 API Identifier |
| `GEOPULSE_ADMIN_CLIENT_ID` | Auth0 SPA 애플리케이션 Client ID |
| `GEOPULSE_ADMIN_SUBJECTS` | 관리자 허용 목록. Auth0 사용자 `sub` 값들을 쉼표로 구분합니다. |

Client ID와 audience는 로그인 구성에 필요한 공개 식별자이며 비밀 키가 아닙니다. 서버는 서명, issuer, audience, 승인된 client, `geopulse:admin` 권한, `sub` 허용 목록을 확인합니다. 설정이 빠지면 공개 서비스는 동작할 수 있지만 관리자 API는 닫힌 상태로 응답합니다.

## 경로와 배포

- `/` — 로컬 예시 사건만 표시하는 공개 데모
- `/admin`, `/files`, `/logs`, `/code` — 로그인 뒤 사용하는 관리자 페이지
- `/api/admin/*` — Auth0 access token과 관리자 권한이 필요한 API
- `/mcp` 및 `/.well-known/*` — 기존 MCP 서비스 경로

Cloud Run은 기존 `python mcp_server.py` 실행 명령을 유지합니다. MCP 서버는 관리자 HTTP 서버를 loopback 인터페이스에만 띄우고, 외부 요청 중 MCP 경로가 아닌 요청만 내부로 전달합니다. `python admin_server.py` 개발 workflow는 기존 관리자 화면 점검용으로 유지됩니다. 개발 미리보기에서 로그인 보호를 강제하려면 `GEOPULSE_ADMIN_AUTH_REQUIRED=1`로 설정합니다.

OpenStreetMap 지도 타일, Leaflet 및 웹 폰트만 공개 데모에서 외부로 불러옵니다. 사건 목록과 위치는 모두 소스 안에 둔 가상 예시이며 백엔드와 동기화되지 않습니다.
