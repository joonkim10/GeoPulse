(() => {
  "use strict";

  const $ = (selector) => document.querySelector(selector);
  const activeStatuses = new Set(["starting", "running", "queued", "pending", "in_progress"]);
  const numberFormat = new Intl.NumberFormat("ko-KR");
  const state = { files: [], run: null, loaded: false, loading: false, query: "", selectedRunId: "", previewFile: null, previewController: null };

  function formatNumber(value) {
    return typeof value === "number" && Number.isFinite(value) ? numberFormat.format(value) : "—";
  }

  function formatDate(value) {
    if (!value) return "—";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return String(value);
    return new Intl.DateTimeFormat("ko-KR", {
      year: "numeric", month: "2-digit", day: "2-digit",
      hour: "2-digit", minute: "2-digit"
    }).format(date);
  }

  function isActiveRun() {
    return Boolean(state.run && activeStatuses.has(String(state.run.status || "").toLowerCase()));
  }

  function isArchiveUnavailable() {
    const status = String(state.run && state.run.status || "").toLowerCase();
    return isActiveRun() || status === "interrupted" || status === "failed";
  }

  async function requestRunHistory() {
    const response = await fetch("/api/admin/runs/history?limit=100", {
      cache: "no-store",
      headers: { Accept: "application/json" }
    });
    const body = await response.json();
    if (!response.ok) throw new Error(body.error || `요청에 실패했습니다 (${response.status})`);
    return Array.isArray(body.runs) ? body.runs : [];
  }

  async function loadRunOptions() {
    const selector = $("#run-selector");
    const previous = state.selectedRunId;
    let runs = [];
    try {
      runs = (await requestRunHistory()).filter((run) => run && run.id && run.artifacts_available);
    } catch (error) {
      console.warn("실행 기록 목록을 불러오지 못했습니다.", error);
    }

    selector.replaceChildren();
    if (!runs.length) {
      const option = document.createElement("option");
      option.value = "";
      option.textContent = "최신 결과";
      selector.append(option);
      state.selectedRunId = "";
      return;
    }

    for (const run of runs) {
      const option = document.createElement("option");
      option.value = String(run.id);
      const date = formatDate(run.published_at || run.finished_at || run.started_at);
      option.textContent = `${date} · ${run.id}`;
      selector.append(option);
    }
    state.selectedRunId = runs.some((run) => run.id === previous)
      ? previous
      : String(runs[0].id);
    selector.value = state.selectedRunId;
  }

  async function requestFiles(runId = "") {
    const query = runId ? `?run_id=${encodeURIComponent(runId)}` : "";
    const response = await fetch(`/api/admin/files${query}`, {
      cache: "no-store",
      headers: { Accept: "application/json" }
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

  async function requestPreview(file, signal) {
    const runId = file.run_id || state.selectedRunId;
    const query = runId ? `?run_id=${encodeURIComponent(runId)}` : "";
    const response = await fetch(`/api/admin/files/${encodeURIComponent(String(file.id))}/view${query}`, {
      cache: "no-store",
      headers: { Accept: "application/json" },
      signal
    });
    const bodyText = await response.text();
    let body;
    try { body = bodyText ? JSON.parse(bodyText) : {}; }
    catch { body = { message: bodyText }; }
    if (!response.ok) {
      const error = new Error(body.error || body.message || body.detail || `요청에 실패했습니다 (${response.status})`);
      error.status = response.status;
      error.code = body.code || body.error_code || "";
      throw error;
    }
    if (!Object.prototype.hasOwnProperty.call(body, "content")) {
      throw new Error("서버 응답에 JSON 내용이 없습니다.");
    }
    return body;
  }

  function setPreviewState(mode) {
    $("#preview-loading").hidden = mode !== "loading";
    $("#preview-error").hidden = mode !== "error";
    $("#preview-content").hidden = mode !== "content";
    $("#preview-retry").hidden = mode === "oversize";
    if (mode === "oversize") {
      $("#preview-error-title").textContent = "파일이 미리보기 제한을 초과했습니다";
      $("#preview-error-message").textContent = "안전한 인페이지 열람을 위해 이 파일은 미리보기에 표시할 수 없습니다.";
    } else if (mode === "error") {
      $("#preview-error-title").textContent = "미리보기를 불러오지 못했습니다";
      $("#preview-error-message").textContent = "연결 상태를 확인한 뒤 다시 시도하세요.";
    }
  }

  async function loadPreview() {
    const file = state.previewFile;
    if (!file || !$("#json-preview").open) return;
    if (state.previewController) state.previewController.abort();
    const controller = new AbortController();
    state.previewController = controller;
    setPreviewState("loading");
    try {
      const body = await requestPreview(file, controller.signal);
      if (controller.signal.aborted || state.previewFile !== file) return;
      $("#preview-title").textContent = body.label || "JSON 열람";
      $("#preview-filename").textContent = body.filename || file.filename || "파일명 미상";
      // JSON is rendered as text only; server-provided content is never interpreted as markup.
      $("#preview-content").textContent = JSON.stringify(body.content, null, 2);
      setPreviewState("content");
      $("#preview-content").focus();
    } catch (error) {
      if (controller.signal.aborted) return;
      const oversize = error.status === 413 || /too.?large|oversize|preview.?limit/i.test(String(error.code || error.message));
      setPreviewState(oversize ? "oversize" : "error");
      if (!oversize) $("#preview-error-message").textContent = error.message || "연결 상태를 확인한 뒤 다시 시도하세요.";
    } finally {
      if (state.previewController === controller) state.previewController = null;
    }
  }

  function openPreview(file) {
    state.previewFile = file;
    $("#preview-title").textContent = file.label || "JSON 열람";
    $("#preview-filename").textContent = file.filename || "파일명 미상";
    setPreviewState("loading");
    $("#json-preview").showModal();
    loadPreview();
  }

  function closePreview() {
    if ($("#json-preview").open) $("#json-preview").close();
  }

  function updateRail(online) {
    $("#rail-status-dot").classList.toggle("online", online);
    $("#rail-status-dot").classList.toggle("offline", !online);
    $("#rail-status-text").textContent = online ? "연결됨" : "연결 오류";
  }

  function setLoading(loading) {
    state.loading = loading;
    $("#files-state").hidden = !loading;
    $("#refresh-button").classList.toggle("busy", loading);
  }

  function renderRun() {
    const active = isActiveRun();
    $("#active-run").hidden = !active;
    if (active) {
      const status = String(state.run.status || "running").toLowerCase();
      $("#active-run-status").textContent = status === "starting" ? "시작 중" : "실행 중";
    }
  }

  function makeFileCard(file) {
    const card = document.createElement("article");
    card.className = "file-card";

    const main = document.createElement("div");
    main.className = "file-main";
    const mark = document.createElement("span");
    mark.className = "json-mark";
    mark.textContent = "JSON";
    mark.setAttribute("aria-hidden", "true");
    const info = document.createElement("div");
    info.className = "file-info";
    const label = document.createElement("strong");
    label.className = "file-label";
    label.textContent = file.label || file.filename || "이름 없는 파일";
    const description = document.createElement("p");
    description.className = "file-description";
    description.textContent = file.description || "설명이 제공되지 않은 JSON 산출물입니다.";
    const meta = document.createElement("div");
    meta.className = "file-meta";
    const filename = document.createElement("span");
    filename.className = "filename";
    filename.textContent = file.filename || "파일명 미상";
    const separator = document.createElement("span");
    separator.className = "meta-separator";
    separator.setAttribute("aria-hidden", "true");
    const size = document.createElement("span");
    size.textContent = file.size_bytes == null ? "크기 확인 불가" : `${formatNumber(file.size_bytes)} bytes`;
    const modified = document.createElement("span");
    modified.textContent = `수정 ${formatDate(file.modified_at)}`;
    const availability = document.createElement("span");
    const available = Boolean(file.available);
    availability.className = `availability${available ? "" : " unavailable"}`;
    availability.textContent = available ? "파일 준비됨" : "파일 없음";
    meta.append(filename, separator, size, modified, availability);
    info.append(label, description, meta);
    main.append(mark, info);

    const actions = document.createElement("div");
    actions.className = "file-actions";
    const previewButton = document.createElement("button");
    previewButton.type = "button";
    previewButton.className = "preview-button";
    previewButton.innerHTML = '<span class="preview-glyph" aria-hidden="true">{ }</span><span>JSON 열람</span>';
    const previewEnabled = available && Boolean(file.viewable) && !isActiveRun();
    if (previewEnabled) {
      previewButton.setAttribute("aria-label", `${file.label || file.filename || "JSON 파일"} JSON 열람`);
      previewButton.addEventListener("click", () => openPreview(file));
    } else {
      previewButton.disabled = true;
      previewButton.title = isActiveRun() ? "파이프라인 실행 중에는 열람할 수 없습니다." : "이 파일은 미리보기할 수 없습니다.";
      previewButton.setAttribute("aria-label", `${file.label || file.filename || "JSON 파일"} 미리보기 불가`);
    }
    const previewNote = document.createElement("span");
    previewNote.className = "preview-unavailable-note";
    previewNote.textContent = previewEnabled ? "브라우저에서 읽기 전용으로 열람" : isActiveRun() ? "실행 중 열람 일시 중지" : "미리보기 제한 또는 파일 크기 초과";
    const link = document.createElement("a");
    link.className = "download-button";
    const downloadEnabled = available && Boolean(file.downloadable) && !isActiveRun();
    if (downloadEnabled) {
      // The server-provided URL is authoritative; otherwise use only the allowlisted ID endpoint.
      link.href = file.download_url || `/api/admin/files/${encodeURIComponent(String(file.id))}/download`;
      link.setAttribute("download", "");
      link.innerHTML = '<span>JSON 다운로드</span><span class="download-arrow" aria-hidden="true">↓</span>';
      link.setAttribute("aria-label", `${file.label || file.filename || "JSON 파일"} 다운로드`);
    } else {
      link.classList.add("disabled");
      link.setAttribute("aria-disabled", "true");
      link.tabIndex = -1;
      link.textContent = isActiveRun() ? "실행 중 비활성화" : available ? "다운로드 불가" : "파일 없음";
    }
    const sizeNote = document.createElement("span");
    sizeNote.className = "size-note";
    sizeNote.textContent = file.downloadable && available ? "허용된 파일" : "다운로드 제한";
    actions.append(previewButton, link, previewEnabled ? sizeNote : previewNote);
    card.append(main, actions);
    return card;
  }

  function visibleFiles() {
    const query = state.query.trim().toLocaleLowerCase();
    if (!query) return state.files;
    return state.files.filter((file) => {
      const text = [file.filename, file.label, file.description].filter(Boolean).join(" ").toLocaleLowerCase();
      return text.includes(query);
    });
  }

  function renderFiles() {
    const list = $("#file-list");
    const empty = $("#files-empty");
    const error = $("#files-error");
    const noResults = $("#no-results");
    const files = visibleFiles();
    const availableCount = state.files.filter((file) => Boolean(file.available)).length;
    $("#file-count").textContent = formatNumber(availableCount);
    $("#file-total").textContent = formatNumber(state.files.length);
    const archiveButton = $("#download-all");
    archiveButton.disabled = !state.loaded || isArchiveUnavailable() || availableCount === 0;
    archiveButton.querySelector(".bulk-download-count").textContent = `${formatNumber(availableCount)}개`;
    archiveButton.title = isActiveRun()
      ? "파이프라인 실행 중에는 ZIP을 다운로드할 수 없습니다."
      : ["interrupted", "failed"].includes(String(state.run && state.run.status || "").toLowerCase())
        ? "최근 파이프라인이 완료되지 않아 결과가 일관되지 않을 수 있습니다."
      : availableCount
        ? `${formatNumber(availableCount)}개 JSON 산출물을 한 번에 다운로드합니다.`
        : "다운로드할 JSON 파일이 없습니다.";
    list.replaceChildren();
    list.hidden = !state.loaded || !files.length;
    empty.hidden = !state.loaded || state.files.length > 0;
    error.hidden = true;
    noResults.hidden = !state.loaded || state.files.length === 0 || files.length > 0;
    files.forEach((file) => list.append(makeFileCard(file)));
    renderRun();
  }

  async function loadFiles() {
    setLoading(true);
    $("#files-error").hidden = true;
    $("#files-empty").hidden = true;
    $("#no-results").hidden = true;
    try {
      const response = await requestFiles(state.selectedRunId);
      state.files = Array.isArray(response.files)
        ? response.files.filter((file) => file && file.id !== undefined && file.id !== null)
        : [];
      state.selectedRunId = response.selected_run_id || state.selectedRunId;
      if ($("#run-selector").value !== state.selectedRunId) {
        $("#run-selector").value = state.selectedRunId;
      }
      state.run = response.run || null;
      state.loaded = true;
      updateRail(true);
      $("#updated-at").textContent = formatDate(new Date());
      renderFiles();
    } catch (error) {
      state.loaded = false;
      updateRail(false);
      $("#files-error-message").textContent = `연결 오류: ${error.message}`;
      $("#files-error").hidden = false;
      $("#file-list").hidden = true;
      $("#files-empty").hidden = true;
      $("#no-results").hidden = true;
      $("#file-count").textContent = "—";
      $("#file-total").textContent = "—";
    } finally {
      setLoading(false);
    }
  }

  function updateClock() {
    $("#local-clock").textContent = new Intl.DateTimeFormat("ko-KR", {
      hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false
    }).format(new Date());
  }

  $("#refresh-button").addEventListener("click", async () => {
    await loadRunOptions();
    await loadFiles();
  });
  $("#run-selector").addEventListener("change", (event) => {
    state.selectedRunId = event.target.value;
    loadFiles();
  });
  $("#download-all").addEventListener("click", () => {
    if ($("#download-all").disabled) return;
    const query = state.selectedRunId
      ? `?run_id=${encodeURIComponent(state.selectedRunId)}`
      : "";
    window.GeoPulseAdminAuth.download(`/api/admin/files/download.zip${query}`).catch((error) => {
      $("#files-error-message").textContent = error instanceof Error
        ? error.message
        : "ZIP 다운로드에 실패했습니다.";
      $("#files-error").hidden = false;
    });
  });
  $("#retry-files").addEventListener("click", loadFiles);
  $("#preview-close").addEventListener("click", closePreview);
  $("#preview-retry").addEventListener("click", loadPreview);
  $("#json-preview").addEventListener("click", (event) => {
    if (event.target === $("#json-preview")) closePreview();
  });
  $("#json-preview").addEventListener("close", () => {
    if (state.previewController) state.previewController.abort();
    state.previewController = null;
    state.previewFile = null;
    $("#preview-content").textContent = "";
  });
  $("#file-search").addEventListener("input", (event) => {
    state.query = event.target.value;
    renderFiles();
  });

  updateClock();
  setInterval(updateClock, 1000);
  loadRunOptions().then(loadFiles);
  setInterval(async () => {
    await loadRunOptions();
    await loadFiles();
  }, 15000);
})();
