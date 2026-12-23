(() => {
  "use strict";

  const $ = (selector) => document.querySelector(selector);
  const state = {
    data: null,
    loading: false,
    pending: false,
    action: null,
  };
  const labels = {
    RUNNING: "실행 중",
    STARTING: "시작 중",
    STOPPED: "중지됨",
    EXITED: "종료됨",
    CREATED: "생성됨",
    TERMINATED: "종료됨",
    REQUESTED: "요청 접수",
    UNKNOWN: "확인 불가",
  };
  const actionLabels = {
    start: "시작",
    stop: "중지",
    restart: "재시작",
  };

  function setBackendReady(healthy) {
    const ready = healthy === true;
    window.GeoPulseRunPod = {
      backendReady: ready,
      refresh: loadStatus,
    };
    document.dispatchEvent(new CustomEvent("geopulse-backend-health", {
      detail: { healthy: ready },
    }));
  }

  function formatUptime(seconds) {
    if (!Number.isSafeInteger(seconds) || seconds < 0) return "—";
    const days = Math.floor(seconds / 86400);
    const hours = Math.floor((seconds % 86400) / 3600);
    const minutes = Math.floor((seconds % 3600) / 60);
    const parts = [];
    if (days) parts.push(`${days}일`);
    if (hours || days) parts.push(`${hours}시간`);
    parts.push(`${minutes}분`);
    return parts.join(" ");
  }

  function notify(message, tone = "") {
    $("#runpod-message").textContent = message;
    $("#runpod-message").dataset.tone = tone;
  }

  function render() {
    const data = state.data;
    const pod = data?.pod;
    const backend = data?.backend || {};
    const running = pod?.state === "RUNNING";
    const configured = data?.configured === true;
    const healthLabel = backend.healthy
      ? "정상"
      : backend.status === "pod_stopped" ? "Pod 중지됨"
        : backend.status === "not_configured" ? "주소 미설정"
          : "연결 안 됨";
    const statusLabel = data?.api_status === "connected"
      ? (labels[pod?.state] || pod?.state || "상태 확인")
      : data?.api_status === "error" ? "RunPod API 오류"
        : "설정 필요";

    $("#runpod-status-label").textContent = statusLabel;
    $("#runpod-status-dot").classList.toggle("online", data?.api_status === "connected");
    $("#runpod-status-dot").classList.toggle("offline", data?.api_status !== "connected");
    $("#runpod-state").textContent = labels[pod?.state] || pod?.state || "확인 불가";
    const names = Array.isArray(pod?.gpu_names) ? pod.gpu_names : [];
    const gpuCount = Number.isSafeInteger(pod?.gpu_count) ? pod.gpu_count : 0;
    $("#runpod-gpu").textContent = names.length
      ? `${names.join(", ")}${gpuCount > 1 ? ` · ${gpuCount}개` : ""}`
      : gpuCount ? `GPU ${gpuCount}개` : "—";
    $("#runpod-uptime").textContent = formatUptime(pod?.uptime_seconds);
    $("#runpod-backend").textContent = healthLabel;
    $("#runpod-start").disabled = !configured || state.pending
      || !["STOPPED", "EXITED", "CREATED"].includes(pod?.state);
    $("#runpod-stop").disabled = !configured || state.pending || !running;
    $("#runpod-restart").disabled = !configured || state.pending || !running;
    $("#runpod-start").textContent = state.pending && state.action === "start"
      ? "시작 요청 중…" : "Pod 시작";
    $("#runpod-stop").textContent = state.pending && state.action === "stop"
      ? "중지 요청 중…" : "Pod 중지";
    $("#runpod-restart").textContent = state.pending && state.action === "restart"
      ? "재시작 요청 중…" : "Pod 재시작";

    if (!configured) {
      notify("관리자 서버에 RUNPOD_API_KEY와 RUNPOD_POD_ID를 설정하세요.");
    } else if (data?.error) {
      notify(data.error, "error");
    } else if (data?.api_status !== "connected") {
      notify("RunPod API에 연결되지 않았습니다. 키, Pod ID, API 상태를 확인하세요.", "error");
    } else if (!backend.healthy && running) {
      notify("Pod는 실행 중이지만 백엔드 Health Check가 통과하지 않았습니다.");
    } else if (backend.healthy) {
      notify("백엔드 Health Check가 통과했습니다. 파이프라인 실행을 사용할 수 있습니다.");
    } else {
      notify("Pod가 중지 상태입니다. 시작하면 컨테이너 시작 명령이 백엔드를 실행합니다.");
    }
    setBackendReady(backend.healthy);
  }

  async function loadStatus() {
    if (state.loading) return;
    state.loading = true;
    try {
      const response = await fetch("/api/admin/runpod/status", {
        cache: "no-store",
        headers: { Accept: "application/json" },
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) {
        throw new Error(payload.error || `상태 조회 실패 (${response.status})`);
      }
      state.data = payload;
      render();
    } catch (error) {
      state.data = {
        configured: false,
        api_status: "error",
        backend: { healthy: false, status: "unavailable" },
        error: error instanceof Error ? error.message : "RunPod 상태 조회 실패",
      };
      render();
    } finally {
      state.loading = false;
    }
  }

  function openAction(action) {
    if (!["start", "stop", "restart"].includes(action) || state.pending) return;
    state.action = action;
    const disruptive = action !== "start";
    const active = state.data?.pipeline_active === true;
    const unknown = state.data?.pipeline_active === null
      || state.data?.pipeline_active === undefined;
    $("#runpod-dialog-title").textContent = `RunPod Pod를 ${actionLabels[action]}할까요?`;
    $("#runpod-dialog-description").textContent = action === "start"
      ? "중지된 Pod를 시작합니다. Pod 컨테이너 시작 명령이 GeoPulse 백엔드를 자동으로 실행합니다."
      : action === "stop"
        ? "Pod를 중지합니다. Pod는 삭제되지 않으며 영구 볼륨은 유지됩니다."
        : "실행 중인 Pod를 재시작합니다. Pod는 삭제되지 않으며 영구 볼륨은 유지됩니다.";
    $("#runpod-dialog-warning").textContent = active
      ? "파이프라인이 실행 중입니다. 중지 또는 재시작하면 현재 실행이 중단되고 미완료 결과는 게시되지 않습니다."
      : unknown && disruptive
        ? "백엔드에서 파이프라인 상태를 확인할 수 없습니다. 실행 중인 작업이 있을 수 있습니다."
        : disruptive
          ? "실행 중인 작업이 없음을 확인했습니다. 이 동작은 Pod를 삭제하지 않습니다."
          : "Pod 시작은 사용 가능한 GPU 용량에 따라 지연되거나 실패할 수 있습니다.";
    $("#runpod-confirm-label").hidden = !disruptive;
    $("#runpod-confirm-word").hidden = !disruptive;
    $("#runpod-confirm-help").hidden = !disruptive;
    $("#runpod-confirm-word").value = "";
    $("#runpod-action-confirm").disabled = disruptive;
    $("#runpod-action-confirm").textContent = `${actionLabels[action]} 요청`;
    $("#runpod-action-dialog").showModal();
    if (disruptive) $("#runpod-confirm-word").focus();
  }

  async function submitAction() {
    const action = state.action;
    if (!action || state.pending) return;
    const confirmation = action === "start" ? null : $("#runpod-confirm-word").value;
    if (action !== "start" && confirmation !== "STOP") return;
    state.pending = true;
    render();
    try {
      const response = await fetch(`/api/admin/runpod/${action}`, {
        method: "POST",
        cache: "no-store",
        headers: { "Accept": "application/json", "Content-Type": "application/json" },
        body: JSON.stringify({ confirmation }),
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) {
        throw new Error(payload.error || `RunPod 요청 실패 (${response.status})`);
      }
      $("#runpod-action-dialog").close();
      notify(`RunPod Pod ${actionLabels[action]} 요청을 접수했습니다.`);
      await loadStatus();
    } catch (error) {
      notify(error instanceof Error ? error.message : "RunPod 요청에 실패했습니다.", "error");
    } finally {
      state.pending = false;
      state.action = null;
      render();
    }
  }

  $("#runpod-refresh").addEventListener("click", loadStatus);
  $("#runpod-start").addEventListener("click", () => openAction("start"));
  $("#runpod-stop").addEventListener("click", () => openAction("stop"));
  $("#runpod-restart").addEventListener("click", () => openAction("restart"));
  $("#runpod-confirm-word").addEventListener("input", (event) => {
    $("#runpod-action-confirm").disabled = event.target.value !== "STOP";
  });
  $("#runpod-action-form").addEventListener("submit", (event) => {
    if (event.submitter?.id !== "runpod-action-confirm") return;
    event.preventDefault();
    submitAction();
  });
  $("#runpod-action-dialog").addEventListener("close", () => {
    $("#runpod-confirm-word").value = "";
    $("#runpod-action-confirm").disabled = true;
    state.action = null;
  });

  void loadStatus();
  window.setInterval(loadStatus, 15000);
})();
