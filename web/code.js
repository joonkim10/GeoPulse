(() => {
  "use strict";

  const $ = (selector) => document.querySelector(selector);
  const numberFormat = new Intl.NumberFormat("ko-KR");
  const state = { files: [], loaded: false, query: "", selectedId: null, listRequest: 0, detailRequest: 0, copyFeedbackTimer: null };

  function formatNumber(value) {
    return typeof value === "number" && Number.isFinite(value) ? numberFormat.format(value) : "—";
  }

  function formatDate(value) {
    if (!value) return "—";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return String(value);
    return new Intl.DateTimeFormat("ko-KR", {
      year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit"
    }).format(date);
  }

  async function requestJson(url) {
    const response = await fetch(url, { method: "GET", cache: "no-store", headers: { Accept: "application/json" } });
    const text = await response.text();
    let body;
    try { body = text ? JSON.parse(text) : {}; }
    catch { body = { message: text }; }
    if (!response.ok) {
      const message = body.error || body.message || body.detail || `요청에 실패했습니다 (${response.status})`;
      throw new Error(typeof message === "string" ? message : JSON.stringify(message));
    }
    return body;
  }

  function setConnection(online) {
    $("#rail-status-dot").classList.toggle("online", online);
    $("#rail-status-dot").classList.toggle("offline", !online);
    $("#rail-status-text").textContent = online ? "연결됨" : "연결 오류";
  }

  function hideDetailStates() {
    $("#viewer-empty").hidden = true;
    $("#detail-loading").hidden = true;
    $("#detail-error").hidden = true;
    $("#detail-unavailable").hidden = true;
    $("#source-detail").hidden = true;
  }

  function makeFileRow(file) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = `source-file-row${String(file.id) === String(state.selectedId) ? " selected" : ""}`;
    button.disabled = !file.available;
    button.setAttribute("aria-pressed", String(String(file.id) === String(state.selectedId)));
    button.setAttribute("aria-label", `${file.label || "이름 없는 파일"}, ${file.available ? "사용 가능" : "사용 불가"}`);
    button.addEventListener("click", () => loadDetail(file.id));

    const glyph = document.createElement("span");
    glyph.className = "source-file-glyph";
    glyph.textContent = String(file.language || "SRC").slice(0, 4).toUpperCase();
    glyph.setAttribute("aria-hidden", "true");
    const copy = document.createElement("span");
    copy.className = "source-file-copy";
    const label = document.createElement("strong");
    label.textContent = file.label || "이름 없는 파일";
    const path = document.createElement("code");
    path.textContent = file.path || "경로 정보 없음";
    const status = document.createElement("span");
    status.className = `source-row-status${file.available ? "" : " unavailable"}`;
    status.textContent = file.available ? "사용 가능" : "사용 불가";
    copy.append(label, path, status);
    button.append(glyph, copy);
    return button;
  }

  function renderList() {
    const list = $("#file-list");
    const query = state.query.trim().toLocaleLowerCase();
    const visible = state.files.filter((file) => {
      const searchable = [file.label, file.path, file.language, file.category].filter(Boolean).join(" ").toLocaleLowerCase();
      return searchable.includes(query);
    });
    list.replaceChildren();
    visible.forEach((file) => list.append(makeFileRow(file)));
    list.hidden = !state.loaded || visible.length === 0;
    $("#list-empty").hidden = !state.loaded || visible.length > 0;
    $("#source-count").textContent = state.loaded ? `${formatNumber(state.files.length)}개` : "—";
  }

  function setLineNumbers(lineCount) {
    const safeCount = Math.max(1, Number.isFinite(lineCount) ? lineCount : 1);
    $("#line-numbers").textContent = Array.from({ length: safeCount }, (_, index) => index + 1).join("\n");
    $("#source-line-count").textContent = `${formatNumber(safeCount)}줄`;
  }

  function resetCopyFeedback() {
    if (state.copyFeedbackTimer) {
      clearTimeout(state.copyFeedbackTimer);
      state.copyFeedbackTimer = null;
    }
    $("#copy-code-button").textContent = "복사";
    $("#copy-code-button").classList.remove("copied", "copy-failed");
    $("#copy-feedback").textContent = "";
    $("#copy-feedback").classList.remove("copy-failed");
  }

  function fallbackCopy(text) {
    const textarea = document.createElement("textarea");
    textarea.value = text;
    textarea.setAttribute("readonly", "");
    textarea.style.position = "fixed";
    textarea.style.left = "-9999px";
    textarea.style.top = "0";
    textarea.style.opacity = "0";
    document.body.append(textarea);
    let copied = false;
    try {
      textarea.select();
      copied = typeof document.execCommand === "function" && document.execCommand("copy");
    } finally {
      textarea.remove();
    }
    if (!copied) throw new Error("클립보드 복사에 실패했습니다.");
  }

  async function writeClipboard(text) {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      try {
        await navigator.clipboard.writeText(text);
        return;
      } catch {
        // Try the browser's legacy copy command when clipboard permission is unavailable.
      }
    }
    fallbackCopy(text);
  }

  async function copySourceCode() {
    if (state.selectedId === null) return;
    const button = $("#copy-code-button");
    const text = $("#source-content").textContent || "";
    button.disabled = true;
    resetCopyFeedback();
    try {
      await writeClipboard(text);
      button.textContent = "복사됨";
      button.classList.add("copied");
      $("#copy-feedback").textContent = "클립보드에 복사했습니다.";
    } catch {
      button.textContent = "복사 실패";
      button.classList.add("copy-failed");
      $("#copy-feedback").classList.add("copy-failed");
      $("#copy-feedback").textContent = "브라우저의 클립보드 권한을 확인하세요.";
    } finally {
      button.disabled = false;
      state.copyFeedbackTimer = setTimeout(resetCopyFeedback, 2200);
    }
  }

  function renderDetail(file) {
    resetCopyFeedback();
    $("#source-label").textContent = file.label || "이름 없는 파일";
    $("#source-path").textContent = file.path || "경로 정보 없음";
    $("#source-language").textContent = file.language || "unknown";
    $("#source-type").textContent = String(file.language || "SRC").slice(0, 4).toUpperCase();
    $("#source-category").textContent = `분류 ${file.category || "—"}`;
    $("#source-size").textContent = file.size_bytes == null ? "크기 —" : `${formatNumber(file.size_bytes)} bytes`;
    $("#source-modified").textContent = `수정 ${formatDate(file.modified_at)}`;
    $("#frame-filename").textContent = file.path || file.label || "파일 내용";
    const content = typeof file.content === "string" ? file.content : "";
    $("#source-content").textContent = content;
    const derivedCount = content.length ? content.split("\n").length : 1;
    setLineNumbers(Number.isFinite(file.line_count) && file.line_count > 0 ? file.line_count : derivedCount);
    hideDetailStates();
    $("#source-detail").hidden = false;
    $("#code-scroll").scrollTop = 0;
    $("#code-scroll").scrollLeft = 0;
  }

  async function loadDetail(id) {
    const file = state.files.find((item) => String(item.id) === String(id));
    if (!file || !file.available) return;
    state.selectedId = file.id;
    state.detailRequest += 1;
    const requestId = state.detailRequest;
    renderList();
    hideDetailStates();
    $("#detail-loading").hidden = false;
    try {
      // Request only the server-issued allowlist ID; never submit a filesystem path.
      const response = await requestJson(`/api/admin/code/${encodeURIComponent(String(file.id))}`);
      if (requestId !== state.detailRequest) return;
      if (!response.file || String(response.file.id) !== String(file.id)) {
        throw new Error("파일 응답을 확인할 수 없습니다.");
      }
      renderDetail(response.file);
      $("#updated-at").textContent = formatDate(response.file.modified_at) === "—" ? "방금 확인" : formatDate(new Date());
      setConnection(true);
    } catch (error) {
      if (requestId !== state.detailRequest) return;
      hideDetailStates();
      $("#detail-error-message").textContent = `연결 오류: ${error.message}`;
      $("#detail-error").hidden = false;
      setConnection(false);
    }
  }

  async function loadFiles() {
    const requestId = ++state.listRequest;
    $("#refresh-button").classList.add("busy");
    $("#list-loading").hidden = false;
    $("#file-list").hidden = true;
    $("#list-empty").hidden = true;
    $("#list-error").hidden = true;
    try {
      const response = await requestJson("/api/admin/code");
      if (requestId !== state.listRequest) return;
      if (response.read_only !== true) throw new Error("읽기 전용 상태를 확인할 수 없습니다.");
      state.files = Array.isArray(response.files)
        ? response.files.filter((file) => file && file.id !== undefined && file.id !== null)
        : [];
      state.loaded = true;
      $("#updated-at").textContent = formatDate(new Date());
      setConnection(true);
      $("#list-loading").hidden = true;
      renderList();
      const selected = state.files.find((file) => String(file.id) === String(state.selectedId));
      if (selected && selected.available) loadDetail(selected.id);
      else {
        state.selectedId = null;
        state.detailRequest += 1;
        hideDetailStates();
        $("#viewer-empty").hidden = false;
      }
    } catch (error) {
      if (requestId !== state.listRequest) return;
      state.loaded = false;
      $("#list-loading").hidden = true;
      $("#file-list").hidden = true;
      $("#list-empty").hidden = true;
      $("#list-error-message").textContent = `연결 오류: ${error.message}`;
      $("#list-error").hidden = false;
      setConnection(false);
      hideDetailStates();
      $("#viewer-empty").hidden = false;
    } finally {
      if (requestId === state.listRequest) $("#refresh-button").classList.remove("busy");
    }
  }

  function updateClock() {
    $("#local-clock").textContent = new Intl.DateTimeFormat("ko-KR", {
      hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false
    }).format(new Date());
  }

  $("#refresh-button").addEventListener("click", loadFiles);
  $("#retry-list").addEventListener("click", loadFiles);
  $("#retry-detail").addEventListener("click", () => {
    if (state.selectedId !== null) loadDetail(state.selectedId);
  });
  $("#copy-code-button").addEventListener("click", copySourceCode);
  $("#file-search").addEventListener("input", (event) => {
    state.query = event.target.value;
    renderList();
  });

  updateClock();
  setInterval(updateClock, 1000);
  loadFiles();
})();
