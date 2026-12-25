(() => {
  "use strict";

  const $ = (selector) => document.querySelector(selector);
  const numberFormat = new Intl.NumberFormat("ko-KR");
  const state = { files: [], loading: false };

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

  $("#refresh-button").addEventListener("click", loadLogs);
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
  loadLogs();
})();
