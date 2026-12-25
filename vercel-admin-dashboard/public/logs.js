(() => {
  "use strict";

  const $ = (selector) => document.querySelector(selector);
  const numberFormat = new Intl.NumberFormat("ko-KR");
  const state = { files: [], loading: false, selectedRunId: "__all__" };

  function formatNumber(value) {
    return typeof value === "number" && Number.isFinite(value)
      ? numberFormat.format(value)
      : "—";
  }

  function formatDate(value) {
    if (!value) return "—";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return String(value);
    return new Intl.DateTimeFormat("ko-KR", {
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
    }).format(date);
  }

  async function loadRunHistory() {
    const selector = $("#logs-run-selector");
    const previous = state.selectedRunId;
    const response = await fetch("/api/admin/runs/history?limit=100", {
      cache: "no-store",
      headers: { Accept: "application/json" },
    });
    const body = await response.json();
    if (!response.ok) throw new Error(body.error || `요청 실패 (${response.status})`);

    const runs = Array.isArray(body.runs)
      ? body.runs.filter((run) => run && run.id)
      : [];
    selector.replaceChildren();
    const allOption = document.createElement("option");
    allOption.value = "__all__";
    allOption.textContent = "전체 로그 파일";
    selector.append(allOption);

    for (const run of runs) {
      const option = document.createElement("option");
      option.value = String(run.id);
      const date = formatDate(run.started_at || run.published_at || run.finished_at);
      option.textContent = `${date} · ${run.id} · ${run.status || "상태 미상"}`;
      selector.append(option);
    }

    state.selectedRunId = runs.some((run) => run.id === previous)
      ? previous
      : runs.length ? String(runs[0].id) : "__all__";
    selector.value = state.selectedRunId;
  }

  async function loadRunLog() {
    const runId = state.selectedRunId;
    const panel = $("#run-log-panel");
    panel.hidden = runId === "__all__";
    $("#logs-run-meta").textContent = runId === "__all__"
      ? "전체 로그 묶음에서 파일을 선택하거나 실행 기록을 고르세요."
      : `선택된 실행: ${runId}`;
    if (runId === "__all__") return;

    $("#run-log-id").textContent = runId;
    $("#run-log-content").textContent = "해당 실행의 로그를 불러오는 중…";
    $("#run-log-empty").hidden = true;
    $("#run-log-analysis").hidden = true;
    $("#download-run-log").disabled = true;
    $("#download-run-log-zip").disabled = true;

    try {
      const response = await fetch(
        `/api/admin/runs/${encodeURIComponent(runId)}/logs?limit=500`,
        { cache: "no-store", headers: { Accept: "application/json" } },
      );
      const body = await response.json();
      if (!response.ok) throw new Error(body.error || `요청 실패 (${response.status})`);
      const lines = Array.isArray(body.lines) ? body.lines : [];
      $("#run-log-content").textContent = lines.length
        ? lines.join("\n")
        : "이 실행의 상세 로그가 아직 저장되지 않았습니다.";
      $("#run-log-empty").hidden = Boolean(body.available);
      $("#download-run-log").disabled = lines.length === 0;
      $("#download-run-log-zip").disabled = !body.available;
      const analysis = body.analysis && typeof body.analysis === "object"
        ? Object.entries(body.analysis)
        : [];
      const analysisNode = $("#run-log-analysis");
      analysisNode.replaceChildren();
      for (const [name, stage] of analysis) {
        const item = document.createElement("span");
        item.textContent = `${name}: ${stage.status}${Number.isFinite(stage.seconds) ? ` · ${stage.seconds}s` : ""}`;
        analysisNode.append(item);
      }
      analysisNode.hidden = analysis.length === 0;
    } catch (error) {
      $("#run-log-content").textContent = "";
      $("#run-log-empty").hidden = false;
      $("#logs-run-meta").textContent = error.message || "실행 로그를 불러오지 못했습니다.";
    }
  }

  async function loadLogs() {
    state.loading = true;
    $("#refresh-button").classList.add("busy");
    $("#logs-loading").hidden = false;
    $("#logs-error").hidden = true;
    $("#logs-empty").hidden = true;
    $("#log-file-list").hidden = true;
    try {
      const response = await fetch("/api/admin/log-files", {
        cache: "no-store",
        headers: { Accept: "application/json" },
      });
      const body = await response.json();
      if (!response.ok) throw new Error(body.error || `요청 실패 (${response.status})`);
      state.files = Array.isArray(body.files)
        ? body.files.filter((file) => file && file.available)
        : [];
      renderLogs();
      $("#updated-at").textContent = formatDate(new Date());
      $("#rail-status-dot").classList.toggle("online", true);
      $("#rail-status-dot").classList.toggle("offline", false);
      $("#rail-status-text").textContent = "연결됨";
    } catch (error) {
      $("#logs-error-message").textContent = error.message || "로그 서버에 연결할 수 없습니다.";
      $("#logs-error").hidden = false;
      $("#rail-status-dot").classList.toggle("online", false);
      $("#rail-status-dot").classList.toggle("offline", true);
      $("#rail-status-text").textContent = "연결 오류";
    } finally {
      state.loading = false;
      $("#logs-loading").hidden = true;
      $("#refresh-button").classList.remove("busy");
    }
  }

  function makeLogCard(file) {
    const card = document.createElement("article");
    card.className = "log-file-card";

    const info = document.createElement("div");
    info.className = "log-file-info";
    const heading = document.createElement("div");
    heading.className = "log-file-heading";
    const label = document.createElement("strong");
    label.textContent = file.label || file.filename;
    const filename = document.createElement("code");
    filename.textContent = file.filename || "로그 파일";
    heading.append(label, filename);

    const description = document.createElement("p");
    description.textContent = file.description || "파이프라인 로그";
    const metadata = document.createElement("div");
    metadata.className = "log-file-meta";
    metadata.textContent = `${formatNumber(file.size_bytes)} bytes · 수정 ${formatDate(file.modified_at)} · 민감값 마스킹`;
    info.append(heading, description, metadata);

    const link = document.createElement("a");
    link.className = "log-download-button";
    link.href = file.download_url;
    link.download = "";
    link.textContent = "로그 다운로드 ↓";
    link.setAttribute("aria-label", `${file.filename} 다운로드`);
    card.append(info, link);
    return card;
  }

  function renderLogs() {
    const list = $("#log-file-list");
    list.replaceChildren();
    const count = state.files.length;
    $("#log-count").textContent = formatNumber(count);
    $(".logs-zip-count").textContent = `${formatNumber(count)}개`;
    $("#download-all-logs").disabled = count === 0;
    $("#download-all-logs").title = count
      ? `${formatNumber(count)}개 로그 파일을 ZIP으로 내려받습니다.`
      : "다운로드할 로그 파일이 없습니다.";
    $("#logs-empty").hidden = count !== 0;
    list.hidden = count === 0;
    state.files.forEach((file) => list.append(makeLogCard(file)));
  }

  $("#retry-logs").addEventListener("click", loadLogs);
  $("#download-all-logs").addEventListener("click", () => {
    if ($("#download-all-logs").disabled) return;
    window.GeoPulseAdminAuth.download("/api/admin/log-files/download.zip").catch((error) => {
      $("#logs-error-message").textContent = error instanceof Error
        ? error.message
        : "로그 ZIP 다운로드에 실패했습니다.";
      $("#logs-error").hidden = false;
    });
  });
  $("#logs-run-selector").addEventListener("change", (event) => {
    state.selectedRunId = event.target.value;
    loadRunLog();
  });
  $("#download-run-log").addEventListener("click", () => {
    if (!state.selectedRunId || state.selectedRunId === "__all__") return;
    window.GeoPulseAdminAuth.download(
      `/api/admin/runs/${encodeURIComponent(state.selectedRunId)}/logs/download`,
    ).catch((error) => {
      $("#logs-error-message").textContent = error.message || "실행 로그 다운로드에 실패했습니다.";
      $("#logs-error").hidden = false;
    });
  });
  $("#download-run-log-zip").addEventListener("click", () => {
    if (!state.selectedRunId || state.selectedRunId === "__all__") return;
    window.GeoPulseAdminAuth.download(
      `/api/admin/runs/${encodeURIComponent(state.selectedRunId)}/logs/download.zip`,
    ).catch((error) => {
      $("#logs-error-message").textContent = error.message || "실행 기록 ZIP 다운로드에 실패했습니다.";
      $("#logs-error").hidden = false;
    });
  });
  $("#refresh-button").addEventListener("click", async () => {
    try {
      await loadRunHistory();
      await loadLogs();
      await loadRunLog();
    } catch (error) {
      $("#logs-run-meta").textContent = error.message || "실행 기록을 새로고침하지 못했습니다.";
    }
  });
  $("#local-clock").textContent = new Intl.DateTimeFormat("ko-KR", {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  }).format(new Date());
  setInterval(() => {
    $("#local-clock").textContent = new Intl.DateTimeFormat("ko-KR", {
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hour12: false,
    }).format(new Date());
  }, 1000);
  Promise.all([loadRunHistory(), loadLogs()])
    .then(loadRunLog)
    .catch((error) => {
      $("#logs-run-meta").textContent = error.message || "실행 기록을 불러오지 못했습니다.";
    });
})();
