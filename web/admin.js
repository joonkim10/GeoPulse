(() => {
  "use strict";

  const $ = (selector) => document.querySelector(selector);
  const state = {
    feeds: [],
    selected: new Set(),
    run: null,
    metrics: null,
    latestPublishedRunId: null,
    logs: [],
    logRunId: null,
    feedLoaded: false,
    stateOnline: false,
    logsOnline: false,
    backendReady: Boolean(window.GeoPulseRunPod?.backendReady),
    runPending: false,
    stopPending: false,
    stopSupported: false,
    search: "",
    toastTimer: null,
    logRequest: null,
    stateRequest: null,
  };

  const numberFormat = new Intl.NumberFormat("ko-KR");
  const statusLabels = {
    running: "진행 중", stopping: "종료 중", stopped: "강제 종료됨",
    queued: "대기 중", pending: "대기 중",
    starting: "시작 중", in_progress: "진행 중", completed: "완료",
    completed_with_warnings: "경고와 함께 완료",
    complete: "완료", success: "성공", succeeded: "성공",
    failed: "실패", error: "오류", cancelled: "취소됨", canceled: "취소됨",
    idle: "대기", interrupted: "중단"
  };
  const relationLabels = {
    SAME_EVENT: "동일 사건",
    RELATED_EVENT: "연관 사건",
    DIFFERENT_EVENT: "다른 사건",
    UNCERTAIN: "판정 불확실"
  };
  const metricFields = [
    "articles", "passed", "review", "dropped", "candidates", "events",
    "merged_articles", "unverified_candidates", "api_calls", "llm_pairs",
    "cache_hits", "input_tokens", "cached_input_tokens", "output_tokens",
    "retry_api_calls"
  ];
  const activeStatuses = new Set(["running", "stopping", "queued", "pending", "starting", "in_progress"]);

  function safeText(value, fallback = "—") {
    return value === null || value === undefined || value === "" ? fallback : String(value);
  }

  function formatNumber(value) {
    return typeof value === "number" && Number.isFinite(value) ? numberFormat.format(value) : "—";
  }

  function formatDate(value) {
    if (!value) return null;
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return String(value);
    return new Intl.DateTimeFormat("ko-KR", {
      year: "numeric", month: "2-digit", day: "2-digit",
      hour: "2-digit", minute: "2-digit", second: "2-digit"
    }).format(date);
  }

  function isActiveRun(run) {
    return Boolean(run && activeStatuses.has(String(run.status || "").toLowerCase()));
  }

  function renderStopControl() {
    const button = $("#force-stop");
    const run = state.run;
    const active = isActiveRun(run);
    const stopping = Boolean(run && String(run.status || "").toLowerCase() === "stopping");
    button.hidden = !active || !state.stopSupported;
    button.disabled = !active || !state.stopSupported || stopping || state.stopPending || !run || !run.id;
    button.textContent = stopping || state.stopPending ? "종료 요청됨…" : "강제 종료";
  }

  async function requestJson(url, options = {}) {
    const response = await fetch(url, {
      cache: "no-store",
      ...options,
      headers: { "Accept": "application/json", ...(options.headers || {}) }
    });
    const bodyText = await response.text();
    let body;
    try { body = bodyText ? JSON.parse(bodyText) : {}; }
    catch { body = { message: bodyText }; }
    if (!response.ok) {
      const message = body.error || body.message || body.detail || `요청에 실패했습니다 (${response.status})`;
      throw new Error(typeof message === "string" ? message : JSON.stringify(message));
    }
    return body;
  }

  function setAlert(message) {
    $("#global-alert-message").textContent = message;
    $("#global-alert").hidden = false;
  }

  function clearAlert() {
    $("#global-alert").hidden = true;
  }

  function showToast(message) {
    const toast = $("#toast");
    toast.textContent = message;
    toast.classList.add("visible");
    clearTimeout(state.toastTimer);
    state.toastTimer = setTimeout(() => toast.classList.remove("visible"), 3600);
  }

  function updateConnectivity() {
    const online = state.stateOnline && state.feedLoaded;
    $("#rail-status-dot").classList.toggle("online", online);
    $("#rail-status-dot").classList.toggle("offline", !online);
    $("#rail-status-text").textContent = online ? "연결됨" : "연결 오류";
    $("#log-poll-state").textContent = state.logsOnline ? "로그 연결됨" : "로그 서버 오프라인";
  }

  function updateClock() {
    $("#local-clock").textContent = new Intl.DateTimeFormat("ko-KR", {
      hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false
    }).format(new Date());
  }

  const analysisLabels = {
    pending: "대기", running: "진행 중", completed: "완료", warning: "일부 미완료",
    failed: "실패", disabled: "비활성", reused: "기존 결과 사용",
    interrupted: "중단", skipped: "미실행", planned: "실행 대상"
  };
  const parallelCheckpoints = new Set(["collection", "clustering", "location"]);
  const parallelDescription = "최종 사건이 확정되면 위치 추출과 Luna 관련주 추출을 동시에 시작합니다.";

  // The pipeline can be upgraded while the admin process is still running.
  function loggedAnalysis(run) {
    if (!run?.id || run.id !== state.logRunId || "analysis" in run) return null;
    const marker = `[ANALYSIS] ${run.id} `;
    const line = state.logs.findLast(item => typeof item === "string" && item.includes(marker));
    if (!line) return null;
    try {
      const stages = JSON.parse(line.slice(line.indexOf(marker) + marker.length));
      for (const row of Object.values(stages)) {
        if (row.status === "running") {
          if (isActiveRun(run)) row.seconds = Math.max(0, Date.now() / 1000 - row.started_at);
          else row.status = "interrupted";
        } else if (row.status === "pending" && !isActiveRun(run)) row.status = "skipped";
      }
      return stages;
    } catch {
      return null;
    }
  }

  function renderAnalysis() {
    const run = state.run;
    const stages = run?.analysis || loggedAnalysis(run);
    const active = isActiveRun(run);
    const preview = !stages && !active;
    const checkpoint = preview ? $("#pipeline-checkpoint").value : run?.checkpoint || "collection";
    const parallel = parallelCheckpoints.has(checkpoint);
    $("#analysis-heading").textContent = preview ? "분석 순서 미리보기" : "분석 진행 상황";
    const running = Object.values(stages || {}).filter(row => row.status === "running").length;
    let summary = parallel ? "위치와 관련주를 동시에 분석합니다." : "이전 실행 결과를 활용합니다.";
    if (!state.stateOnline) summary = "상태 연결 대기 중";
    else if (run?.status === "stopping") summary = "종료 요청 처리 중";
    else if (running === 2) summary = "두 작업 병렬 진행 중";
    else if (running === 1) summary = "한 작업 진행 중";
    else if (active && !stages) summary = "분석 준비 중";
    else if (active) summary = "분석 결과 취합 중";
    else if (stages) summary = "최근 실행 기준 · 단계별 소요 시간";
    $("#analysis-summary").textContent = summary;

    for (const step of document.querySelectorAll(".analysis-step")) {
      const name = step.dataset.stage;
      const row = stages?.[name];
      const reused = (name === "location" && !parallel)
        || (checkpoint === "map_localization" && name !== "map_localization");
      const status = row?.status || (reused ? "reused" : preview ? "planned" : "pending");
      const seconds = Math.floor(row?.seconds ?? 0);
      const duration = seconds >= 60
        ? `${Math.floor(seconds / 60)}분 ${seconds % 60}초`
        : seconds ? `${seconds}초` : "1초 미만";
      step.dataset.status = status;
      step.querySelector("span").textContent = (analysisLabels[status] || "확인 중")
        + (Number.isFinite(row?.seconds) ? ` · ${duration}` : "");
    }
  }

  function renderRun() {
    const run = state.run;
    renderAnalysis();
    renderStopControl();
    const statusNode = $("#run-status");
    const orbit = $("#run-orbit");
    const active = isActiveRun(run);
    statusNode.className = "status-pill";
    orbit.classList.toggle("running", active);

    if (!state.stateOnline && !run) {
      statusNode.classList.add("status-failed");
      statusNode.textContent = "오프라인";
      $("#run-description").textContent = "파이프라인 상태를 불러오지 못했습니다. 자동으로 다시 연결합니다.";
      $("#run-id").textContent = "—";
      $("#run-feed-count").textContent = "—";
      return;
    }

    if (!run) {
      statusNode.classList.add("status-unknown");
      statusNode.textContent = "실행 기록 없음";
      $("#run-description").textContent = "기록된 파이프라인 실행이 없습니다. 아래에서 피드를 선택해 시작하세요.";
      $("#run-id").textContent = "—";
      $("#run-feed-count").textContent = "—";
      return;
    }

    const normalized = String(run.status || "unknown").toLowerCase();
    const warning = normalized === "completed_with_warnings";
    const failed = normalized === "failed" || normalized === "error";
    statusNode.classList.add(active ? "status-running" : warning ? "status-warning" : failed ? "status-failed" : "status-idle");
    statusNode.textContent = statusLabels[normalized] || `상태: ${safeText(run.status, "확인 불가")}`;
    const started = formatDate(run.started_at);
    const finished = formatDate(run.finished_at);
    const grokStatus = run.use_grok === true
      ? " · Grok 켬"
      : run.use_grok === false ? " · Grok 끔" : "";
    const mapLocalizationStatus = run.map_localization_enabled === true
      ? " · 지도 한국어 문구 켬"
      : run.map_localization_enabled === false ? " · 지도 한국어 문구 끔" : "";
    const importanceModeLabels = {
      embedding: "임베딩 기반 중요도 분류",
      direct_llm: "Qwen3.5-27B 직접 중요도 분류"
    };
    const importanceModeStatus = ["collection", "filtering"].includes(run.checkpoint)
      && importanceModeLabels[run.importance_mode]
      ? ` · ${importanceModeLabels[run.importance_mode]}`
      : "";
    const checkpointLabels = {
      clustering: "이벤트 클러스터링부터",
      relationship_verification: "사건 간 관계 검증·병합부터",
      location: "위치 · 관련주 병렬 분석부터",
      stock_extraction: "관련주 추출부터",
      map_localization: "제목·설명 생성부터"
    };
    const checkpointStatus = checkpointLabels[run.checkpoint]
      ? ` · ${checkpointLabels[run.checkpoint]} (${safeText(run.source_run_id)})`
      : "";
    const runSettings = `${grokStatus}${mapLocalizationStatus}${importanceModeStatus}${checkpointStatus}`;
    $("#run-feed-label").textContent = checkpointLabels[run.checkpoint]
      ? "시작 단계"
      : "선택 피드";
    if (active) {
      $("#run-description").textContent = normalized === "stopping"
        ? `현재 파이프라인 종료를 요청했습니다${started ? ` · 시작 ${started}` : ""}. 대시보드는 계속 사용할 수 있습니다.`
        : `파이프라인 실행 중${started ? ` · 시작 ${started}` : ""}${runSettings}. 상태와 로그를 자동으로 확인합니다.`;
    } else if (normalized === "stopped") {
      $("#run-description").textContent = `관리자 요청으로 파이프라인을 강제 종료했습니다${finished ? ` · ${finished}` : ""}. 이 실행은 정상 완료 결과로 배포되지 않았습니다.`;
    } else if (warning) {
      $("#run-description").textContent = `데이터 검증과 게시를 완료했습니다${finished ? ` · ${finished}` : ""}${runSettings}. 일부 사건의 위치 추출에 실패했습니다. 위치 추출 감사 기록을 확인하세요.`;
    } else if (failed) {
      $("#run-description").textContent = `최근 실행이 오류로 종료되었습니다${finished ? ` · ${finished}` : ""}${runSettings}. 자세한 내용은 실행 로그를 확인하세요.`;
    } else if (normalized === "idle" && !run.id) {
      $("#run-description").textContent = "관리 페이지에서 실행한 기록이 없습니다. RSS 피드를 선택해 첫 실행을 시작할 수 있습니다.";
    } else {
      $("#run-description").textContent = `최근 실행${finished ? ` 완료 ${finished}` : started ? ` 시작 ${started}` : " 상태 확인 가능"}${runSettings}.`;
    }
    $("#run-id").textContent = safeText(run.id);
    $("#run-feed-count").textContent = checkpointLabels[run.checkpoint]
      ? checkpointLabels[run.checkpoint]
      : run.selected_feed_count == null ? "—" : formatNumber(run.selected_feed_count);
  }

  function renderMetrics() {
    const metrics = state.metrics;
    const hasMetrics = metrics && typeof metrics === "object";
    $("#metrics-empty").hidden = Boolean(hasMetrics);
    $("#metric-grid").hidden = !hasMetrics;
    for (const field of metricFields) {
      const node = $(`#metric-${field}`);
      if (node) node.textContent = hasMetrics ? formatNumber(metrics[field]) : "—";
    }
    const cost = $("#metric-estimated_cost_usd");
    cost.textContent = hasMetrics && typeof metrics.estimated_cost_usd === "number"
      ? `$${metrics.estimated_cost_usd.toFixed(4)}` : "—";
    const relations = $("#relation-counts");
    relations.replaceChildren();
    const counts = hasMetrics && metrics.relation_counts && typeof metrics.relation_counts === "object"
      ? Object.entries(metrics.relation_counts) : [];
    if (!counts.length) {
      const empty = document.createElement("span");
      empty.className = "no-relation-data";
      empty.textContent = "관계 데이터 없음";
      relations.append(empty);
    } else {
      counts.forEach(([name, value]) => {
        const chip = document.createElement("span");
        chip.className = "relation-chip";
        const label = document.createElement("span");
        label.textContent = relationLabels[name] || name.replaceAll("_", " ");
        const count = document.createElement("strong");
        count.textContent = formatNumber(value);
        chip.append(label, count);
        relations.append(chip);
      });
    }
  }

  function feedLabel(feed) {
    const publisher = safeText(feed.publisher, "언론사 미상");
    const category = safeText(feed.category, "분류 없음");
    return { publisher, category };
  }

  function visibleFeeds() {
    const query = state.search.trim().toLocaleLowerCase();
    if (!query) return state.feeds;
    return state.feeds.filter((feed) => {
      const { publisher, category } = feedLabel(feed);
      return `${publisher} ${category} ${feed.id}`.toLocaleLowerCase().includes(query);
    });
  }

  function renderFeeds() {
    const stateNode = $("#feeds-state");
    const list = $("#feed-list");
    const errorNode = $("#feeds-error");
    const loaded = state.feedLoaded;
    stateNode.hidden = loaded;
    list.hidden = !loaded;
    errorNode.hidden = loaded || state.feedLoaded;
    $("#feed-count").textContent = loaded ? `피드 ${formatNumber(state.feeds.length)}개` : "—개 피드";
    list.replaceChildren();

    if (loaded && !state.feeds.length) {
      const empty = document.createElement("div");
      empty.className = "no-feed-results";
      empty.textContent = "설정된 RSS 피드가 없습니다.";
      list.append(empty);
      $("#selection-count").textContent = "0개 선택";
      $("#start-run").disabled = true;
      return;
    }

    const feeds = visibleFeeds();
    if (loaded && feeds.length === 0) {
      const empty = document.createElement("div");
      empty.className = "no-feed-results";
      empty.textContent = "검색 결과가 없습니다.";
      list.append(empty);
    }

    feeds.forEach((feed) => {
      const row = document.createElement("label");
      row.className = "feed-row";
      const checkbox = document.createElement("input");
      checkbox.type = "checkbox";
      checkbox.value = String(feed.id);
      checkbox.checked = state.selected.has(String(feed.id));
      checkbox.setAttribute("aria-label", `${feedLabel(feed).publisher}, ${feedLabel(feed).category} 피드 선택`);
      checkbox.addEventListener("change", () => {
        if (checkbox.checked) state.selected.add(String(feed.id));
        else state.selected.delete(String(feed.id));
        updateSelection();
      });
      const name = document.createElement("span");
      name.className = "feed-name";
      name.textContent = feedLabel(feed).publisher;
      const category = document.createElement("span");
      category.className = "feed-category";
      category.textContent = feedLabel(feed).category;
      row.append(checkbox, name, category);
      list.append(row);
    });
    updateSelection();
  }

  function updateSelection() {
    const count = state.selected.size;
    const checkpoint = $("#pipeline-checkpoint").value;
    const fullRun = checkpoint === "collection";
    const hasSource = Boolean(state.latestPublishedRunId);
    $("#rss-picker").hidden = !fullRun;
    $("#selection-count").hidden = !fullRun;
    $("#selection-count").textContent = `${formatNumber(count)}개 선택`;
    $("#feed-count").textContent = fullRun
      ? (state.feedLoaded ? `피드 ${formatNumber(state.feeds.length)}개` : "—개 피드")
      : "저장된 실행 사용";
    $("#start-run").disabled = state.runPending
      || isActiveRun(state.run)
      || !state.backendReady
      || (fullRun ? (!state.feedLoaded || count === 0) : !hasSource);
    $("#start-run").title = isActiveRun(state.run)
      ? "이미 파이프라인 실행 중입니다"
      : !state.backendReady
        ? "RunPod 백엔드 Health Check가 성공해야 실행할 수 있습니다"
      : fullRun
        ? (count ? "" : "피드를 하나 이상 선택하세요")
        : (hasSource ? "" : "체크포인트 실행에는 완료된 실행이 필요합니다");
  }

  function setFeedsError() {
    state.feedLoaded = false;
    $("#feeds-state").hidden = true;
    $("#feed-list").hidden = true;
    $("#feeds-error").hidden = false;
    $("#feed-count").textContent = "오프라인";
    updateConnectivity();
    updateSelection();
  }

  async function loadFeeds() {
    $("#feeds-state").hidden = false;
    $("#feeds-error").hidden = true;
    try {
      const response = await requestJson("/api/admin/feeds");
      state.feeds = Array.isArray(response.feeds) ? response.feeds.filter((feed) => feed && feed.id !== undefined && feed.id !== null) : [];
      state.feedLoaded = true;
      const knownIds = new Set(state.feeds.map((feed) => String(feed.id)));
      state.selected = new Set([...state.selected].filter((id) => knownIds.has(id)));
      renderFeeds();
    } catch (error) {
      setFeedsError();
      setAlert(`RSS 피드를 불러오지 못했습니다. 상세 정보: ${error.message}`);
    } finally {
      updateConnectivity();
    }
  }

  function renderLogs() {
    const loading = $("#logs-state");
    const output = $("#log-output");
    const empty = $("#logs-empty");
    const error = $("#logs-error");
    loading.hidden = true;
    error.hidden = state.logsOnline;
    if (!state.logsOnline) {
      output.hidden = true;
      empty.hidden = true;
      return;
    }
    const lines = state.logs;
    $("#log-line-count").textContent = `${formatNumber(lines.length)}줄`;
    output.replaceChildren();
    let inPythonWarning = false;
    lines.forEach((line) => {
      const span = document.createElement("span");
      span.className = "log-line";
      const content = String(line);
      const warningHeader = /\b(?:User|Future|Deprecation|PendingDeprecation|Runtime|Syntax|Import|Resource)Warning:/i.test(content);
      const warningContinuation = inPythonWarning && (!content.trim() || /^\s/.test(content));
      const isWarning = warningHeader || warningContinuation || /\bWARNING\b/i.test(content);
      if (warningHeader) inPythonWarning = true;
      else if (warningContinuation) {
        if (!content.trim()) inPythonWarning = false;
      } else inPythonWarning = false;
      if (isWarning) span.classList.add("warning-line");
      else if (/\b(ERROR|FAILED|EXCEPTION)\b/i.test(content)) span.classList.add("error-line");
      else if (/\b(COMPLETED|SUCCESS)\b/i.test(content)) span.classList.add("success-line");
      span.textContent = isWarning
        ? content.replace(/^(\S+\s+)?ERROR\b/i, (prefix) => prefix.replace(/ERROR/i, "WARNING"))
        : content;
      output.append(span);
    });
    output.hidden = lines.length === 0;
    empty.hidden = lines.length > 0;
    if (lines.length) output.scrollTop = output.scrollHeight;
    $("#copy-logs").disabled = lines.length === 0;
  }

  async function loadLogs() {
    const request = requestJson("/api/admin/logs?limit=500");
    state.logRequest = request;
    try {
      const response = await request;
      if (state.logRequest !== request) return;
      state.logsOnline = true;
      state.logs = Array.isArray(response.lines) ? response.lines : [];
      $("#log-path").textContent = safeText(response.log_path, "로그 경로를 확인할 수 없습니다");
      $("#logs-error").hidden = true;
      $("#logs-state").hidden = true;
      renderLogs();
      if (state.run && !("analysis" in state.run)) renderAnalysis();
    } catch (error) {
      if (state.logRequest !== request) return;
      state.logsOnline = false;
      $("#logs-state").hidden = true;
      $("#logs-error").hidden = false;
      $("#logs-error-message").textContent = `로그 서버 연결 오류: ${error.message}`;
      $("#log-path").textContent = "로그 경로를 확인할 수 없습니다";
      updateConnectivity();
    }
  }

  function resetLogsForRun(runId) {
    state.logRunId = runId;
    state.logRequest = null;
    state.logs = [];
    state.logsOnline = true;
    $("#log-line-count").textContent = "0줄";
    renderLogs();
  }

  async function loadState() {
    const request = requestJson("/api/admin/state");
    state.stateRequest = request;
    try {
      const response = await request;
      if (state.stateRequest !== request) return;
      state.stateOnline = true;
      state.latestPublishedRunId = response.latest_published_run_id || null;
      state.stopSupported = Boolean(
        response.capabilities && response.capabilities.force_stop === true
      );
      state.run = response.run || null;
      const nextLogRunId = state.run && state.run.id ? state.run.id : null;
      const runChanged = nextLogRunId !== state.logRunId;
      if (runChanged) {
        resetLogsForRun(nextLogRunId);
        void loadLogs();
      }
      state.metrics = response.metrics || null;
      updateCheckpointOptions();
      renderMetricsScope(response.metrics_scope);
      $("#updated-at").textContent = formatDate(response.updated_at) || "방금 갱신";
      renderRun();
      renderMetrics();
      updateSelection();
      updateConnectivity();
      clearAlert();
    } catch (error) {
      if (state.stateRequest !== request) return;
      state.stateOnline = false;
      state.latestPublishedRunId = null;
      $("#updated-at").textContent = "상태 서버 오프라인";
      updateCheckpointOptions();
      renderMetricsScope(null);
      renderRun();
      updateConnectivity();
      setAlert(`파이프라인 상태를 불러오지 못했습니다. 상세 정보: ${error.message}`);
    }
  }

  function updateCheckpointOptions() {
    const select = $("#pipeline-checkpoint");
    const available = Boolean(state.latestPublishedRunId);
    for (const option of select.options) {
      if (option.value !== "collection") option.disabled = !available;
    }
    const importanceMode = $("#importance-mode");
    const importanceModeApplies = select.value === "collection";
    importanceMode.disabled = !importanceModeApplies;
    if (!importanceModeApplies) importanceMode.value = "embedding";
    $("#importance-mode-help").textContent = importanceModeApplies
      ? "수집한 모든 기사에 선택한 분류 방식을 적용합니다. 직접 분류는 로컬 vLLM만 사용합니다."
      : "이 체크포인트는 저장된 중요도 판정을 재사용합니다.";
    const help = $("#checkpoint-help");
    const plan = parallelCheckpoints.has(select.value) ? parallelDescription
      : select.value === "relationship_verification"
        ? "저장된 사건의 관계를 검증하고 검토용 결과를 저장합니다. 게시하려면 별도 명령이 필요합니다."
      : select.value === "stock_extraction"
        ? "저장된 위치를 사용해 관련주 추출, 주가 조회, 지도 문구 생성을 차례로 실행합니다."
        : "저장된 위치와 관련주, 주가를 유지하고 지도 문구만 다시 생성합니다.";
    help.textContent = plan + (select.value === "collection" ? ""
      : available ? ` 원본 실행 ${state.latestPublishedRunId}` : " 완료된 원본 실행이 필요합니다.");
    if (!state.run?.analysis && !isActiveRun(state.run)) renderAnalysis();
    updateSelection();
  }

  async function refreshAll() {
    const button = $("#refresh-button");
    button.classList.add("busy");
    await Promise.allSettled([loadState(), loadLogs()]);
    button.classList.remove("busy");
  }

  function renderMetricsScope(scopeValue) {
    const caption = $("#metrics-scope-caption");
    const scope = String(scopeValue || "").trim().toLowerCase();
    if (scope === "current_run_live") {
      caption.textContent = "실행 중 · API 호출/LLM 비교는 실시간, 나머지는 최신 저장 결과";
    } else if (scope === "latest_saved_results") {
      caption.textContent = "최신 저장 산출물 기준 · 마지막 저장 지표";
    } else {
      caption.textContent = "지표 범위 확인 불가 · 서버 응답의 metrics_scope를 확인하세요.";
    }
  }

  function setRunPending(pending) {
    state.runPending = pending;
    $("#confirm-start").disabled = pending;
    $("#confirm-start").textContent = pending ? "실행 요청 중…" : "확인 후 실행";
    updateSelection();
  }

  function updateGrokToggleStatus() {
    $("#grok-switch-status").textContent = $("#grok-search-enabled").checked ? "켜짐" : "꺼짐";
  }

  function updateMapLocalizationToggleStatus() {
    $("#map-localization-status").textContent = $("#map-localization-enabled").checked
      ? "켜짐"
      : "꺼짐";
  }

  async function submitRun() {
    const feedIds = [...state.selected];
    const checkpoint = $("#pipeline-checkpoint").value;
    const fullRun = checkpoint === "collection";
    if (!state.backendReady || (fullRun && !feedIds.length)
      || state.runPending || isActiveRun(state.run)) return;
    if (!fullRun && !state.latestPublishedRunId) return;
    const useGrok = $("#grok-search-enabled").checked;
    const mapLocalizationEnabled = $("#map-localization-enabled").checked;
    const importanceMode = $("#importance-mode").value;
    const stockSettings = {
      model: $("#stock-model").value,
      web_search: $("#stock-web-search").checked,
      min: Number($("#stock-min").value),
      target: Number($("#stock-target").value),
      max: Number($("#stock-max").value)
    };
    setRunPending(true);
    try {
      const result = await requestJson("/api/admin/runs", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          confirmed: true,
          feed_ids: fullRun ? feedIds : [],
          use_grok: useGrok,
          map_localization_enabled: mapLocalizationEnabled,
          importance_mode: importanceMode,
          stock_settings: stockSettings,
          checkpoint,
          source_run_id: fullRun ? null : state.latestPublishedRunId
        })
      });
      if (result.run) {
        state.run = result.run;
        if (result.run.id !== state.logRunId) resetLogsForRun(result.run.id);
      }
      renderRun();
      updateSelection();
      $("#confirm-dialog").close();
      showToast("실행 요청을 접수했습니다. 상태와 로그를 확인합니다.");
      await Promise.allSettled([loadState(), loadLogs()]);
    } catch (error) {
      $("#confirm-dialog").close();
      setAlert(`파이프라인 실행을 시작하지 못했습니다. 상세 정보: ${error.message}`);
    } finally {
      setRunPending(false);
    }
  }

  function openConfirmation() {
    const checkpoint = $("#pipeline-checkpoint").value;
    const fullRun = checkpoint === "collection";
    if (!state.backendReady
      || (fullRun && (!state.selected.size || !state.feedLoaded))
      || isActiveRun(state.run)) return;
    if (!fullRun && !state.latestPublishedRunId) return;
    const useGrok = $("#grok-search-enabled").checked;
    const mapLocalizationEnabled = $("#map-localization-enabled").checked;
    const importanceMode = $("#importance-mode").value;
    const relationshipOnly = checkpoint === "relationship_verification";
    const checkpointLabels = {
      clustering: "이벤트 클러스터링",
      relationship_verification: "사건 간 관계 검증·병합",
      location: "위치 · 관련주 병렬 분석",
      stock_extraction: "관련주 추출",
      map_localization: "제목·설명 생성"
    };
    const checkpointUsesGrok = fullRun || ["clustering", "location"].includes(checkpoint);
    $("#confirm-run-description").textContent = (fullRun
      ? `선택한 RSS 피드 ${formatNumber(state.selected.size)}개부터 전체 분석을 실행합니다.`
      : `${checkpointLabels[checkpoint] || "분석"} 단계부터 다시 실행합니다. 원본 실행 ID는 ${state.latestPublishedRunId}입니다.`)
      + (parallelCheckpoints.has(checkpoint) ? ` ${parallelDescription}` : "");
    $("#confirm-map-localization-setting").textContent = relationshipOnly
      ? "기존 지도 문구 결과를 그대로 사용합니다."
      : mapLocalizationEnabled
      ? "지도용 한국어 문구 생성: GPT-6 Luna를 사용합니다. 새 문구가 필요한 경우 API 요금이 발생할 수 있습니다."
      : "지도용 한국어 문구 생성: 새 GPT 호출을 보내지 않고 캐시된 문구만 사용합니다.";
    $("#confirm-importance-mode-setting").textContent = fullRun
      ? importanceMode === "direct_llm"
        ? "뉴스 중요도 분류: Qwen3.5-27B를 로컬 vLLM에서 직접 실행합니다. 임베딩 보정 파일은 사용하지 않습니다."
        : "뉴스 중요도 분류: 기존 임베딩 기반 필터를 사용합니다."
      : "뉴스 중요도 분류: 저장된 중요도 판정을 재사용합니다.";
    $("#confirm-grok-setting").textContent = !checkpointUsesGrok
      ? relationshipOnly
        ? "Grok을 호출하지 않습니다. 저장된 관계 판정은 재사용하고 미완료 관계 후보만 검증합니다."
        : "선택한 시작 단계에서는 Grok을 호출하지 않습니다. 관련주 분석과 지도 문구 생성은 GPT-6 Luna를 사용합니다."
      : useGrok
      ? (fullRun
        ? "뉴스 검색과 위치 보완에 Grok을 사용합니다. API 요금이 발생할 수 있습니다."
        : "RSS 수집에는 Grok을 사용하지 않습니다. 위치 보완 단계에서는 Grok을 사용할 수 있습니다.")
      : "이번 실행에서 새 Grok 요청을 보내지 않습니다. 관련주 분석은 별도 설정에 따라 GPT-6 Luna로 실행됩니다.";
    $("#confirm-run-note").textContent = fullRun
      ? "새 실행 결과를 별도 폴더에 만들고, 검증에 성공한 경우에만 최신 결과로 게시합니다."
      : "원본 실행은 보존됩니다. 원본 산출물을 검증·복사해 새 실행 ID로 다시 분석하고, 성공한 경우에만 최신 결과를 갱신합니다.";
    $("#confirm-dialog").showModal();
  }

  function openStopConfirmation() {
    if (!isActiveRun(state.run) || !state.run || !state.run.id || state.stopPending) return;
    $("#stop-run-id").textContent = String(state.run.id);
    $("#stop-word").value = "";
    $("#confirm-stop-pipeline").disabled = true;
    $("#confirm-stop-pipeline").textContent = "파이프라인 종료";
    $("#stop-dialog").showModal();
    $("#stop-word").focus();
  }

  async function submitForceStop() {
    const typed = $("#stop-word").value;
    const run = state.run;
    if (typed !== "STOP" || !isActiveRun(run) || !run || !run.id || state.stopPending) return;

    const runId = String(run.id);
    state.stopPending = true;
    renderStopControl();
    $("#confirm-stop-pipeline").disabled = true;
    $("#confirm-stop-pipeline").textContent = "종료 요청 중…";
    try {
      const result = await requestJson("/api/admin/runs/stop", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ confirmation: "STOP", run_id: runId })
      });
      if (result.run) state.run = { ...state.run, ...result.run };
      renderRun();
      $("#stop-dialog").close();
      showToast("강제 종료를 요청했습니다. 대시보드는 계속 사용할 수 있습니다.");
      await Promise.allSettled([loadState(), loadLogs()]);
    } catch (error) {
      showToast(`파이프라인 종료에 실패했습니다: ${error.message}`);
      await loadState();
    } finally {
      state.stopPending = false;
      $("#confirm-stop-pipeline").textContent = "파이프라인 종료";
      renderStopControl();
    }
  }

  function selectVisible() {
    const feeds = visibleFeeds();
    const allSelected = feeds.length > 0 && feeds.every((feed) => state.selected.has(String(feed.id)));
    feeds.forEach((feed) => {
      const id = String(feed.id);
      if (allSelected) state.selected.delete(id);
      else state.selected.add(id);
    });
    renderFeeds();
  }

  async function copyLogs() {
    if (!state.logs.length) return;
    try {
      await navigator.clipboard.writeText(state.logs.join("\n"));
      showToast("로그를 복사했습니다.");
    } catch {
      showToast("이 브라우저에서는 클립보드를 사용할 수 없습니다.");
    }
  }

  async function loadRelationships() {
    const list = $("#relationships-list");
    const summary = $("#relationships-summary");
    if (!list || !summary) return;
    try {
      const data = await requestJson("/api/admin/relationships?limit=30");
      list.replaceChildren();
      if (!data.available || !Array.isArray(data.relationships) || !data.relationships.length) {
        summary.textContent = "아직 저장된 사건 간 관계 데이터가 없습니다. 파이프라인 실행 후 event_relationships.json이 생성됩니다.";
        const empty = document.createElement("div");
        empty.className = "ops-empty";
        empty.textContent = "표시할 사건 간 관계가 없습니다.";
        list.append(empty);
        return;
      }
      summary.textContent = `총 ${formatNumber(data.relationship_count)}건의 사건 간 관계 중 상위 ${formatNumber(data.relationships.length)}건을 표시합니다 · 상반된 근거 ${formatNumber(data.conflict_count)}건 · 검증 수준: 기사 쌍 기준(사건 단위 미검증).`;
      data.relationships.forEach((rel) => {
        const card = document.createElement("article");
        card.className = "ops-item";

        const head = document.createElement("div");
        head.className = "ops-item-head";
        const titles = document.createElement("strong");
        titles.className = "ops-item-title";
        titles.textContent = `${safeText(rel.event_a_title, rel.event_a_id)} ↔ ${safeText(rel.event_b_title, rel.event_b_id)}`;

        const badges = document.createElement("div");
        badges.className = "ops-badges";
        const typeBadge = document.createElement("span");
        typeBadge.className = "ops-chip";
        typeBadge.textContent = `${safeText(rel.relationship_type)} · ${safeText(rel.direction)}`;
        const countBadge = document.createElement("span");
        countBadge.className = "ops-chip";
        countBadge.textContent = `근거 ${formatNumber(rel.evidence_count)}쌍`;
        badges.append(typeBadge, countBadge);

        if (Array.isArray(rel.conflicts) && rel.conflicts.length) {
          const conflictBadge = document.createElement("span");
          conflictBadge.className = "ops-chip ops-chip-warn";
          conflictBadge.textContent = `상반된 근거 ${formatNumber(rel.conflicts.length)}건`;
          badges.append(conflictBadge);
        }

        head.append(titles, badges);
        const reason = document.createElement("p");
        reason.className = "ops-item-reason";
        reason.textContent = safeText(rel.reason, "판단 근거 없음");
        card.append(head, reason);
        list.append(card);
      });
    } catch {
      summary.textContent = "사건 간 관계 데이터를 불러오지 못했습니다.";
    }
  }

  function renderReviewQueue(data) {
    const list = $("#review-list");
    const countNode = $("#review-summary-count");
    if (!list || !countNode) return;
    list.replaceChildren();
    const items = Array.isArray(data.items) ? data.items : [];
    const counts = data.counts || { approve: 0, reject: 0, pending: 0 };
    countNode.textContent = `전체 ${formatNumber(items.length)} · 승인 ${formatNumber(counts.approve)} · 제외 ${formatNumber(counts.reject)} · 보류 ${formatNumber(counts.pending)}`;
    if (!items.length) {
      const empty = document.createElement("div");
      empty.className = "ops-empty";
      empty.textContent = "검토 대기 중인 기사가 없습니다.";
      list.append(empty);
      return;
    }

    items.forEach((item) => {
      const card = document.createElement("article");
      card.className = "ops-item";

      const head = document.createElement("div");
      head.className = "ops-item-head";
      const title = document.createElement("strong");
      title.className = "ops-item-title";
      title.textContent = safeText(item.title, item.article_id);

      const meta = document.createElement("span");
      meta.className = "ops-chip";
      const prob = typeof item.relevance_prob === "number" ? item.relevance_prob.toFixed(2) : "—";
      meta.textContent = `${safeText(item.publisher)} · ${safeText(item.category)} · prob ${prob}`;
      head.append(title, meta);

      const reason = document.createElement("p");
      reason.className = "ops-item-reason";
      reason.textContent = `필터 사유: ${safeText(item.filter_reason, "—")}${item.best_relevant_category ? ` · 최고 관련 분류: ${item.best_relevant_category}` : ""}`;

      const actions = document.createElement("div");
      actions.className = "review-actions";
      [
        { value: "approve", label: "승인" },
        { value: "reject", label: "제외" },
        { value: "pending", label: "보류" }
      ].forEach(({ value, label }) => {
        const button = document.createElement("button");
        button.type = "button";
        button.className = `review-btn${item.decision === value ? " active" : ""}`;
        button.textContent = label;
        button.addEventListener("click", () => submitReviewDecision(item.article_id, value));
        actions.append(button);
      });

      card.append(head, reason, actions);
      list.append(card);
    });
  }

  async function loadReviewQueue() {
    try {
      const data = await requestJson("/api/admin/review");
      renderReviewQueue(data);
    } catch {
      const list = $("#review-list");
      if (list) list.textContent = "검토 대기 기사 목록을 불러오지 못했습니다.";
    }
  }

  async function submitReviewDecision(articleId, decision) {
    try {
      const data = await requestJson("/api/admin/review", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ article_id: articleId, decision })
      });
      if (data.review) renderReviewQueue(data.review);
      const label = decision === "approve" ? "승인" : decision === "reject" ? "제외" : "보류";
      showToast(`검토 기사를 '${label}' 상태로 저장했습니다.`);
    } catch (error) {
      showToast(error.message || "검토 상태 저장에 실패했습니다.");
    }
  }

  $("#refresh-button").addEventListener("click", () => {
    refreshAll();
    loadRelationships();
    loadReviewQueue();
    window.GeoPulseRunPod?.refresh?.();
  });
  document.addEventListener("geopulse-backend-health", (event) => {
    state.backendReady = event.detail?.healthy === true;
    updateSelection();
  });
  $("#dismiss-alert").addEventListener("click", clearAlert);
  $("#retry-feeds").addEventListener("click", loadFeeds);
  $("#retry-logs").addEventListener("click", loadLogs);
  $("#feed-search").addEventListener("input", (event) => {
    state.search = event.target.value;
    renderFeeds();
  });
  $("#select-visible").addEventListener("click", selectVisible);
  $("#grok-search-enabled").addEventListener("change", updateGrokToggleStatus);
  $("#map-localization-enabled").addEventListener("change", updateMapLocalizationToggleStatus);
  $("#pipeline-checkpoint").addEventListener("change", updateCheckpointOptions);
  $("#start-run").addEventListener("click", openConfirmation);
  $("#force-stop").addEventListener("click", openStopConfirmation);
  $("#stop-word").addEventListener("input", (event) => {
    $("#confirm-stop-pipeline").disabled = event.target.value !== "STOP" || state.stopPending;
  });
  $("#stop-form").addEventListener("submit", (event) => {
    if (event.submitter && event.submitter.id === "confirm-stop-pipeline") {
      event.preventDefault();
      submitForceStop();
    }
  });
  $("#stop-dialog").addEventListener("close", () => {
    $("#stop-word").value = "";
    $("#confirm-stop-pipeline").disabled = true;
  });
  $("#confirm-form").addEventListener("submit", (event) => {
    if (event.submitter && event.submitter.id === "confirm-start") {
      event.preventDefault();
      submitRun();
    }
  });
  $("#copy-logs").addEventListener("click", copyLogs);

  updateClock();
  setInterval(updateClock, 1000);
  loadFeeds();
  refreshAll();
  loadRelationships();
  loadReviewQueue();
  setInterval(() => {
    loadState();
    loadLogs();
  }, 4000);
})();
