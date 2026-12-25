(() => {
  "use strict";

  const $ = (selector) => document.querySelector(selector);
  const state = { config: null, configLoading: false, testLoading: false };
  const routeLabels = {
    custom: "커스텀 백엔드",
    runpod_proxy: "RunPod Proxy",
    unavailable: "사용 불가",
  };
  const podStateLabels = {
    RUNNING: "실행 중",
    STARTING: "시작 중",
    STOPPED: "중지됨",
    EXITED: "종료됨",
    CREATED: "생성됨",
    TERMINATED: "종료됨",
    REQUESTED: "요청 접수",
  };

  function setClock() {
    const now = new Date();
    $("#local-clock").textContent = new Intl.DateTimeFormat("ko-KR", {
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hour12: false,
    }).format(now);
  }

  function setChecklistStatus(selector, configured) {
    const element = $(selector);
    element.textContent = configured ? "설정됨" : "미설정";
    element.dataset.state = configured ? "ready" : "missing";
  }

  function renderConfig(config) {
    state.config = config;
    $("#config-loading").hidden = true;
    $("#config-error").hidden = true;
    $("#config-checklist").hidden = false;
    setChecklistStatus("#api-key-state", config.api_key_configured === true);
    setChecklistStatus("#pod-id-state", config.pod_id_configured === true);
    setChecklistStatus("#auth-state", config.auth_configured === true);

    const configured = config.configured === true;
    const status = $("#config-state");
    status.dataset.state = configured ? "ready" : "missing";
    status.textContent = configured ? "필수 설정 완료" : "설정 확인 필요";
    $("#rail-status-dot").classList.toggle("online", configured);
    $("#rail-status-dot").classList.toggle("offline", !configured);
    $("#rail-status-text").textContent = configured ? "RunPod 설정 완료" : "설정 확인 필요";

    const route = routeLabels[config.backend_route] || "상태 미확인";
    const port = Number.isSafeInteger(config.backend_port) ? `:${config.backend_port}` : "";
    $("#route-value").textContent = `${route}${port}`;
  }

  async function loadConfig() {
    if (state.configLoading) return;
    state.configLoading = true;
    $("#retry-config").disabled = true;
    $("#config-error").hidden = true;
    if (!state.config) {
      $("#config-loading").hidden = false;
      $("#config-checklist").hidden = true;
      $("#config-state").dataset.state = "loading";
      $("#config-state").textContent = "상태 확인 중";
    }
    try {
      const response = await fetch("/api/admin/runpod/config", {
        cache: "no-store",
        headers: { Accept: "application/json" },
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      renderConfig(payload);
    } catch {
      $("#config-loading").hidden = true;
      $("#config-checklist").hidden = true;
      $("#config-error").hidden = false;
      $("#config-state").dataset.state = "error";
      $("#config-state").textContent = "조회 실패";
      $("#route-value").textContent = "조회할 수 없음";
      $("#rail-status-dot").classList.remove("online");
      $("#rail-status-dot").classList.add("offline");
      $("#rail-status-text").textContent = "상태 조회 실패";
      $("#config-error-message").textContent = "관리자 서버에 연결할 수 없습니다. 잠시 후 다시 시도하세요.";
    } finally {
      state.configLoading = false;
      $("#retry-config").disabled = false;
    }
  }

  function setConnectionView(view) {
    $("#connection-idle").hidden = view !== "idle";
    $("#connection-loading").hidden = view !== "loading";
    $("#connection-result").hidden = view !== "result";
    $("#connection-error").hidden = view !== "error";
    $("#test-connection").disabled = view === "loading";
    $("#test-connection").textContent = view === "loading" ? "테스트 진행 중…" : "연결 테스트 실행";
  }

  function podLabel(pod) {
    if (!pod) return "Pod 정보 없음";
    const label = podStateLabels[pod.state] || (typeof pod.state === "string" ? pod.state : "상태 미확인");
    return pod.name ? `${pod.name} · ${label}` : label;
  }

  function renderStatus(status) {
    const apiConnected = status.api_status === "connected";
    const backendHealthy = status.backend?.healthy === true;
    const pod = status.pod;

    $("#api-result").textContent = apiConnected
      ? "연결됨"
      : status.api_status === "error" ? "응답 오류" : "연결되지 않음";
    $("#api-result-tile").dataset.tone = apiConnected ? "good" : "bad";
    $("#pod-result").textContent = podLabel(pod);
    $("#pod-result-tile").dataset.tone = pod?.state === "RUNNING" ? "good" : pod ? "bad" : "";
    $("#backend-result").textContent = backendHealthy ? "정상" : "응답 없음";
    $("#backend-result-tile").dataset.tone = backendHealthy ? "good" : "bad";

    let message;
    if (!status.configured) {
      message = "필수 RunPod 설정이 완료되지 않았습니다. 서버 호스트 환경에 RUNPOD_API_KEY secret과 RUNPOD_POD_ID를 설정한 뒤 관리자 서비스를 재시작하세요.";
    } else if (!apiConnected) {
      message = "RunPod API에 연결되지 않았습니다. 호스트 환경 설정과 RunPod API 상태를 확인하세요.";
    } else if (!pod) {
      message = "RunPod API는 응답했지만 Pod 정보를 확인하지 못했습니다. Pod ID 설정과 Pod 상태를 확인하세요.";
    } else if (!backendHealthy) {
      message = pod.state === "RUNNING"
        ? "Pod는 실행 중이지만 백엔드 Health Check가 통과하지 않았습니다. 백엔드 서비스와 포트를 확인하세요."
        : "Pod가 실행 중이 아니므로 백엔드 Health Check가 통과하지 않았습니다.";
    } else {
      message = "RunPod API와 백엔드 Health Check가 모두 정상입니다. 연결 상태만 확인했으며 리소스는 변경하지 않았습니다.";
    }
    $("#result-message").textContent = message;
    $("#result-note").dataset.tone = apiConnected && backendHealthy ? "good" : "bad";
    $("#pipeline-result").textContent = status.pipeline_active === null
      ? "파이프라인 실행 상태: 확인 불가"
      : `파이프라인 실행 상태: ${status.pipeline_active ? "실행 중" : "유휴"}`;
    $("#checked-at").textContent = `확인 시각 ${new Intl.DateTimeFormat("ko-KR", {
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hour12: false,
    }).format(new Date())}`;
    setConnectionView("result");
  }

  async function testConnection() {
    if (state.testLoading) return;
    state.testLoading = true;
    setConnectionView("loading");
    try {
      const response = await fetch("/api/admin/runpod/status", {
        cache: "no-store",
        headers: { Accept: "application/json" },
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      renderStatus(payload);
      void loadConfig();
    } catch {
      $("#connection-error-message").textContent = "관리자 상태 API에 연결하지 못했습니다. 설정과 서버 연결을 확인한 뒤 다시 시도하세요.";
      setConnectionView("error");
    } finally {
      state.testLoading = false;
      $("#test-connection").disabled = false;
    }
  }

  $("#retry-config").addEventListener("click", loadConfig);
  $("#test-connection").addEventListener("click", testConnection);
  setClock();
  window.setInterval(setClock, 1000);
  void loadConfig();
})();
