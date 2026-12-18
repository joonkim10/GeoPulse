(() => {
  "use strict";
  const $ = (selector) => document.querySelector(selector);
  const els = {
    connection: $("#connection-label"), updated: $("#updated-at"), refresh: $("#refresh-button"),
    loading: $("#loading-state"), error: $("#error-state"), errorMessage: $("#error-message"),
    retry: $("#retry-button"), empty: $("#empty-state"), workspace: $("#atlas-workspace"),
    list: $("#event-list"), filteredEmpty: $("#filtered-empty"), search: $("#search-input"),
    category: $("#category-filter"), sort: $("#sort-order"), results: $("#results-count"),
    markers: $("#map-markers"), mapEmpty: $("#map-empty"), tooltip: $("#map-tooltip"),
    statEvents: $("#stat-events"), statRelations: $("#stat-relationships"),
    statLocations: $("#stat-locations"), statSources: $("#stat-sources"),
    detailEmpty: $("#detail-empty"), detail: $("#detail-content"), toast: $("#toast")
  };
  let dataset = { events: [], relationships: [], generated_at: null };
  let selectedId = null;
  let toastTimer;
  const safeArray = (value) => Array.isArray(value) ? value : [];
  const asText = (value, fallback = "") => value == null ? fallback : String(value);
  const escapeHTML = (value) => asText(value).replace(/[&<>"']/g, (char) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  })[char]);
  const safeExternalUrl = (value) => {
    try {
      const url = new URL(asText(value), window.location.href);
      return url.protocol === "https:" || url.protocol === "http:" ? url.href : "";
    } catch { return ""; }
  };
  const formatDate = (value, withTime = false) => {
    if (!value) return "정보 없음";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return asText(value);
    return new Intl.DateTimeFormat("ko-KR", withTime
      ? { dateStyle: "medium", timeStyle: "short", timeZone: "UTC" }
      : { dateStyle: "medium", timeZone: "UTC" }).format(date) + (withTime ? " UTC 기준" : "");
  };
  const number = (value) => value == null || value === "" || !Number.isFinite(Number(value))
    ? "—" : new Intl.NumberFormat("ko-KR").format(Number(value));
  const categoryLabels = {
    technology: "기술", economy: "경제", politics: "정치", conflict: "분쟁",
    environment: "환경", society: "사회", energy: "에너지", disaster: "재난"
  };
  const relationshipLabels = {
    SPECIFIC_CONTEXT: "구체적 맥락 공유", MULTIPLE: "복합 관계", FOLLOW_UP: "후속 사건",
    COMPETITION: "경쟁", RESPONSE: "대응", IMPACT: "영향", CAUSAL: "인과 관계"
  };
  const directionLabels = {
    SYMMETRIC: "상호 관계", MIXED: "상반된 방향 포함", A_TO_B: "사건 A → 사건 B",
    B_TO_A: "사건 B → 사건 A", NONE: "방향 없음"
  };
  const verificationLabels = { article_pair_only: "기사 쌍 판정 기반" };
  const categoryLabel = (value) => categoryLabels[asText(value).toLowerCase()] || asText(value) || "분류 없음";
  const relationshipLabel = (value) => relationshipLabels[asText(value)] || asText(value) || "정보 없음";
  const directionLabel = (value) => directionLabels[asText(value)] || asText(value) || "정보 없음";
  const verificationLabel = (value) => verificationLabels[asText(value)] || asText(value) || "정보 없음";
  const yesNoUnknown = (value) => {
    if (value === true || value === "true" || value === 1) return "예";
    if (value === false || value === "false" || value === 0) return "아니요";
    return value == null || value === "" ? "정보 없음" : asText(value);
  };
  const idOf = (event) => asText(event?.event_id);
  const getEvent = (id) => dataset.events.find((event) => idOf(event) === String(id));
  const locationHasCoords = (location) => typeof location?.latitude === "number"
    && Number.isFinite(location.latitude) && typeof location?.longitude === "number"
    && Number.isFinite(location.longitude) && location.latitude >= -90 && location.latitude <= 90
    && location.longitude >= -180 && location.longitude <= 180;
  const uniqueBy = (items, keyFn) => [...new Map(items.map((item) => [keyFn(item), item])).values()];
  function setView(view) {
    els.loading.hidden = view !== "loading";
    els.error.hidden = view !== "error";
    els.empty.hidden = view !== "empty";
    els.workspace.hidden = view !== "data";
  }
  function showToast(message) {
    els.toast.textContent = message;
    els.toast.classList.add("visible");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => els.toast.classList.remove("visible"), 2500);
  }
  async function loadData() {
    els.refresh.classList.add("busy");
    els.connection.textContent = "갱신 중";
    setView("loading");
    try {
      const response = await fetch("/api/public/data", {
        method: "GET", headers: { Accept: "application/json" }, cache: "no-store"
      });
      if (!response.ok) throw new Error(`공개 데이터 요청에 실패했습니다 (${response.status}).`);
      const data = await response.json();
      if (!data || !Array.isArray(data.events) || !Array.isArray(data.relationships)) {
        throw new Error("공개 데이터 형식이 올바르지 않습니다.");
      }
      dataset = { ...data, events: data.events, relationships: data.relationships };
      selectedId = null;
      renderAll();
      els.connection.textContent = "공개 데이터";
      setView(data.events.length ? "data" : "empty");
      if (!data.events.length) drawMap();
    } catch (error) {
      els.connection.textContent = "연결 불가";
      els.errorMessage.textContent = error instanceof Error ? error.message : "공개 데이터를 불러오지 못했습니다.";
      setView("error");
      drawMap();
    } finally {
      els.refresh.classList.remove("busy");
    }
  }
  function renderAll() {
    els.updated.textContent = dataset.generated_at ? formatDate(dataset.generated_at, true) : "기준 시각 정보 없음";
    const allLocations = dataset.events.flatMap((event) => safeArray(event.map_locations));
    const mappedLocations = allLocations.filter(locationHasCoords);
    const sources = new Set(dataset.events.flatMap((event) => safeArray(event.articles)
      .map((article) => asText(article.source).trim()).filter(Boolean)));
    els.statEvents.textContent = number(dataset.events.length);
    els.statRelations.textContent = number(dataset.relationships.length);
    els.statLocations.textContent = number(mappedLocations.length);
    els.statSources.textContent = number(sources.size);
    renderCategories();
    renderList();
    drawMap();
    renderDetail();
  }
  function renderCategories() {
    const previous = els.category.value;
    const categories = [...new Set(dataset.events.map((event) => asText(event.category).trim()).filter(Boolean))]
      .sort((a, b) => a.localeCompare(b));
    els.category.innerHTML = '<option value="">모든 분류</option>' +
      categories.map((category) => `<option value="${escapeHTML(category)}">${escapeHTML(categoryLabel(category))}</option>`).join("");
    if (categories.includes(previous)) els.category.value = previous;
  }
  function eventSearchText(event) {
    return [
      event.title, event.summary, event.category,
      ...safeArray(event.map_locations).flatMap((location) => [location.name, location.label]),
      ...safeArray(event.entities).flatMap((entity) => [entity.name, entity.label])
    ].map((part) => asText(part)).join(" ").toLocaleLowerCase();
  }
  function filteredEvents() {
    const term = els.search.value.trim().toLocaleLowerCase();
    const category = els.category.value;
    const events = dataset.events.filter((event) => (!category || asText(event.category) === category)
      && (!term || eventSearchText(event).includes(term)));
    const sort = els.sort.value;
    events.sort((a, b) => {
      if (sort === "articles") return (Number(b.article_count) || 0) - (Number(a.article_count) || 0);
      if (sort === "title") return asText(a.title).localeCompare(asText(b.title));
      return (Date.parse(b.last_published_at) || 0) - (Date.parse(a.last_published_at) || 0);
    });
    return events;
  }
  function renderList() {
    const events = filteredEvents();
    els.results.textContent = `${number(events.length)}개 사건 표시`;
    els.filteredEmpty.hidden = events.length > 0;
    els.list.innerHTML = events.map((event) => {
      const id = idOf(event);
      const selected = id === selectedId;
      const locationCount = safeArray(event.map_locations).length;
      return `<button class="event-row${selected ? " active" : ""}" type="button" data-event-id="${escapeHTML(id)}" aria-pressed="${selected}" aria-label="${selected ? "선택됨: " : "사건 선택: "}${escapeHTML(event.title || "제목 없는 사건")}">
        <span class="event-row-top"><span class="category">${escapeHTML(categoryLabel(event.category))}</span><span class="event-meta">${escapeHTML(formatDate(event.last_published_at))}</span></span>
        <h3>${escapeHTML(event.title || "제목 없는 사건")}</h3>
        <p class="event-summary">${escapeHTML(event.summary || "제공된 요약이 없습니다.")}</p>
        <span class="row-bottom"><span><i class="row-dot"></i>${number(event.article_count)}개 기사</span><span>${number(event.source_count)}개 출처</span><span>${number(locationCount)}개 장소</span><span class="row-arrow" aria-hidden="true">↗</span></span>
      </button>`;
    }).join("");
    els.list.querySelectorAll(".event-row").forEach((button) => button.addEventListener("click", () => {
      selectedId = button.dataset.eventId;
      renderList(); renderDetail(); focusMarkers();
      if (window.matchMedia("(max-width: 700px)").matches) $("#detail-panel").scrollIntoView({ behavior: "smooth", block: "start" });
    }));
  }
  function getRelationships(event) {
    const id = idOf(event);
    return dataset.relationships.filter((relationship) =>
      asText(relationship.event_a_id) === id || asText(relationship.event_b_id) === id);
  }
  function displayValue(value) {
    if (value == null || value === "") return "정보 없음";
    if (typeof value === "object") {
      try { return JSON.stringify(value); } catch { return asText(value); }
    }
    return asText(value);
  }
  function articleAnchor(article, fallback = "제목 없는 기사") {
    if (!article || typeof article !== "object") {
      return `<span class="pair-article-title">${escapeHTML(displayValue(article) || fallback)}</span>`;
    }
    const title = article.title || article.name || fallback;
    const url = safeExternalUrl(article.url || article.link);
    return url
      ? `<a class="pair-article-title" href="${escapeHTML(url)}" target="_blank" rel="noopener noreferrer">${escapeHTML(title)} ↗</a>`
      : `<span class="pair-article-title">${escapeHTML(title)}<span class="pair-no-link"> · 링크 없음</span></span>`;
  }
  function articlePairItems(pair) {
    if (Array.isArray(pair)) return pair.filter(Boolean);
    if (!pair || typeof pair !== "object") return [];
    const articles = pair.articles || pair.supporting_articles || pair.article_pair;
    if (Array.isArray(articles)) return articles.filter(Boolean);
    const left = pair.article_a || pair.article_1 || pair.source_article
      || (pair.article_a_title || pair.article_a_url ? { title: pair.article_a_title, url: pair.article_a_url } : null);
    const right = pair.article_b || pair.article_2 || pair.target_article
      || (pair.article_b_title || pair.article_b_url ? { title: pair.article_b_title, url: pair.article_b_url } : null);
    if (left || right) return [left, right].filter(Boolean);
    return pair.title || pair.url || pair.link ? [pair] : [];
  }
  function renderArticlePair(pair, index) {
    const articles = articlePairItems(pair);
    if (!articles.length) return "";
    return `<div class="pair-card"><span class="pair-label">기사 쌍 ${number(index + 1)}</span><div class="pair-articles">${articles.map((article, articleIndex) =>
      `${articleIndex ? '<span class="pair-join" aria-hidden="true">↔</span>' : ""}${articleAnchor(article, `기사 ${number(articleIndex + 1)}`)}`
    ).join("")}</div></div>`;
  }
  function renderConflicts(relationship) {
    let conflicts = relationship.conflicts;
    if (!Array.isArray(conflicts) && conflicts && typeof conflicts === "object") {
      conflicts = Object.entries(conflicts).map(([field, value]) =>
        value && typeof value === "object" && !Array.isArray(value)
          ? { field, ...value } : { field, values: value });
    }
    conflicts = safeArray(conflicts);
    if (!conflicts.length) return "";
    return `<section class="relationship-subsection conflict-section"><h4>상충하는 근거</h4><div class="conflict-list">${conflicts.map((conflict) => {
      const values = conflict && typeof conflict === "object"
        ? conflict.values ?? conflict.conflicting_values ?? [
          ...(conflict.value_a == null ? [] : [{ "판정 A": conflict.value_a }]),
          ...(conflict.value_b == null ? [] : [{ "판정 B": conflict.value_b }])
        ]
        : null;
      const renderedValues = Array.isArray(values)
        ? values.map((value) => `<li>${escapeHTML(displayValue(value))}</li>`).join("")
        : values && typeof values === "object"
          ? Object.entries(values).map(([key, value]) => `<li><strong>${escapeHTML(key)}</strong><span>${escapeHTML(displayValue(value))}</span></li>`).join("")
          : values == null
            ? ""
            : `<li>${escapeHTML(displayValue(values))}</li>`;
      return `<article class="conflict-item">
        <div class="conflict-field">충돌 필드 <strong>${escapeHTML(conflict?.field || conflict?.conflicting_field || conflict?.name || "정보 없음")}</strong></div>
        ${renderedValues ? `<ul class="conflict-values">${renderedValues}</ul>` : '<p class="conflict-missing">상충 값이 제공되지 않았습니다.</p>'}
        ${conflict?.note ? `<p class="conflict-note">${escapeHTML(conflict.note)}</p>` : ""}
      </article>`;
    }).join("")}</div></section>`;
  }
  function renderClaims(relationship) {
    const claims = safeArray(relationship.claims);
    if (!claims.length) return "";
    return `<section class="relationship-subsection claims-section"><h4>관계 주장 및 기사 쌍</h4><div class="claim-list">${claims.map((claim, index) => {
      const reasons = Array.isArray(claim?.reasons)
        ? claim.reasons
        : claim?.reasons != null ? [claim.reasons]
          : claim?.reason != null ? [claim.reason] : [];
      let pairs = claim?.supporting_article_pairs || claim?.article_pairs || claim?.supporting_articles || claim?.article_pairs_titles;
      if (!Array.isArray(pairs)) pairs = pairs == null ? [] : [pairs];
      if (pairs.length > 1 && pairs.every((item) =>
        item && typeof item === "object" && !Array.isArray(item) && (item.title || item.url || item.link))) {
        pairs = [pairs];
      }
      if (!pairs.length && (claim?.article_a_title || claim?.article_b_title)) pairs = [claim];
      const type = relationshipLabel(claim?.relationship_type || claim?.type);
      const direction = claim?.direction;
      return `<article class="claim-item">
        <div class="claim-head"><span class="claim-number">주장 ${number(index + 1)}</span><strong>${escapeHTML(type)}</strong></div>
        <div class="claim-direction">방향: ${escapeHTML(directionLabel(direction))}</div>
        ${reasons.length ? `<div class="claim-reasons"><strong>판단 근거</strong>${reasons.map((reason) => `<p>${escapeHTML(displayValue(reason))}</p>`).join("")}</div>` : '<p class="conflict-missing">주장 근거가 제공되지 않았습니다.</p>'}
        ${pairs.length ? `<div class="pair-list">${pairs.map((pair, pairIndex) => renderArticlePair(pair, pairIndex)).join("") || '<p class="conflict-missing">기사 쌍 정보를 표시할 수 없습니다.</p>'}</div>` : '<p class="conflict-missing">근거 기사 쌍이 제공되지 않았습니다.</p>'}
      </article>`;
    }).join("")}</div></section>`;
  }
  function relationCard(relationship) {
    const currentIsA = selectedId === asText(relationship.event_a_id);
    const otherTitle = currentIsA ? relationship.event_b_title : relationship.event_a_title;
    const articles = safeArray(relationship.supporting_articles);
    const links = articles.slice(0, 3).map((article) => {
      const url = safeExternalUrl(article.url);
      return url
        ? `<a class="article-item" href="${escapeHTML(url)}" target="_blank" rel="noopener noreferrer">${escapeHTML(article.title || "근거 기사")}<span class="article-meta">관계 근거 기사 열기 ↗</span></a>`
        : `<div class="article-item">${escapeHTML(article.title || "근거 기사")}<span class="article-meta">유효한 기사 주소가 제공되지 않았습니다</span></div>`;
    }).join("");
    return `<article class="relation-card">
      <div class="relation-pair">${escapeHTML(otherTitle || "연결된 사건")}</div>
      <div class="relation-type">관계 유형: ${escapeHTML(relationshipLabel(relationship.relationship_type))}${relationship.direction ? ` · 방향: ${escapeHTML(directionLabel(relationship.direction))}` : ""}</div>
      ${relationship.reason ? `<p class="relation-reason">${escapeHTML(relationship.reason)}</p>` : ""}
      <div class="relation-foot">근거 기사 ${number(relationship.evidence_count)}건 · 근거/검증 수준: ${escapeHTML(verificationLabel(relationship.verification_level))} · 사건 단위 검증: ${yesNoUnknown(relationship.event_level_verified)}</div>
      ${renderConflicts(relationship)}
      ${renderClaims(relationship)}
      ${links ? `<div class="article-list relation-evidence">${links}</div>` : ""}
    </article>`;
  }
  function renderDetail() {
    const event = getEvent(selectedId);
    if (!event) {
      els.detailEmpty.hidden = false; els.detail.classList.remove("active"); els.detail.innerHTML = "";
      return;
    }
    els.detailEmpty.hidden = true;
    els.detail.classList.add("active");
    const locations = safeArray(event.map_locations);
    const entities = safeArray(event.entities);
    const articles = safeArray(event.articles);
    const relations = getRelationships(event);
    const locationHtml = locations.length ? locations.map((location, index) => {
      const mapped = locationHasCoords(location);
      return `<div class="location-item"><button type="button" data-location-index="${index}" aria-label="${mapped ? "지도에서 장소 보기: " : "좌표 없음: "}${escapeHTML(location.label || location.name || "이름 없는 장소")}" ${mapped ? "" : "disabled"} title="${mapped ? "지도에서 이 장소 보기" : "숫자 좌표가 제공되지 않았습니다"}">${escapeHTML(location.label || location.name || "이름 없는 장소")}</button><span class="reliability">신뢰도: ${escapeHTML(location.reliability || (mapped ? "좌표 제공" : "지도 표시 불가"))}</span></div>`;
    }).join("") : '<p class="section-note">장소 정보가 제공되지 않았습니다.</p>';
    const entityHtml = entities.length ? entities.map((entity) =>
      `<div class="entity-item"><span><strong>${escapeHTML(entity.label || entity.name || "이름 없는 개체")}</strong></span><span>${number(entity.mentions)}회 언급</span></div>`).join("") : '<p class="section-note">등장 개체 정보가 제공되지 않았습니다.</p>';
    const articleHtml = articles.length ? articles.slice(0, 8).map((article) => {
      const url = safeExternalUrl(article.url);
      const copy = `${escapeHTML(article.title || "제목 없는 기사")}<span class="article-meta">${escapeHTML(article.source || "출처 정보 없음")} · ${escapeHTML(formatDate(article.published_at))}${url ? " · 기사 열기 ↗" : ""}</span>`;
      return url ? `<a class="article-item" href="${escapeHTML(url)}" target="_blank" rel="noopener noreferrer">${copy}</a>` : `<div class="article-item">${copy}</div>`;
    }).join("") : '<p class="section-note">기사 링크가 제공되지 않았습니다.</p>';
    els.detail.innerHTML = `<div class="detail-kicker"><span class="category">${escapeHTML(categoryLabel(event.category))}</span><span class="event-meta">기사 ${number(event.article_count)}건</span></div>
      <h2 class="detail-title">${escapeHTML(event.title || "제목 없는 사건")}</h2>
      <p class="detail-summary">${escapeHTML(event.summary || "제공된 요약이 없습니다.")}</p>
      <div class="detail-dates"><span>최초 보도 <strong>${escapeHTML(formatDate(event.first_published_at))}</strong></span><span>최근 보도 <strong>${escapeHTML(formatDate(event.last_published_at))}</strong></span></div>
      <div class="detail-actions">${safeExternalUrl(event.representative_url) ? `<a class="small-button" href="${escapeHTML(safeExternalUrl(event.representative_url))}" target="_blank" rel="noopener noreferrer">대표 보도 보기 ↗</a>` : ""}<button id="copy-event-link" class="small-button" type="button" aria-label="사건 제목 복사">사건 제목 복사</button></div>
      <section class="detail-section"><div class="detail-section-head"><h3>보도된 장소</h3><span>${number(locations.length)}곳</span></div><div class="location-list">${locationHtml}</div></section>
      <section class="detail-section"><div class="detail-section-head"><h3>보도에 등장한 개체</h3><span>${number(entities.length)}개</span></div><div class="entity-list">${entityHtml}</div></section>
      <section class="detail-section"><div class="detail-section-head"><h3>사건 간 관계</h3><span>${number(relations.length)}건</span></div><div class="relationship-list">${relations.length ? relations.map(relationCard).join("") : '<p class="section-note">현재 데이터에 관계 기록이 없습니다.</p>'}</div></section>
      <section class="detail-section"><div class="detail-section-head"><h3>기사</h3><span>${number(articles.length)}건</span></div><div class="article-list">${articleHtml}</div></section>`;
    const copy = $("#copy-event-link");
    if (copy) copy.addEventListener("click", async () => {
      try { await navigator.clipboard.writeText(event.title || idOf(event)); showToast("사건 제목을 복사했습니다."); }
      catch { showToast("이 브라우저에서는 클립보드를 사용할 수 없습니다."); }
    });
    els.detail.querySelectorAll("[data-location-index]").forEach((button) => button.addEventListener("click", () => {
      const loc = locations[Number(button.dataset.locationIndex)];
      if (!locationHasCoords(loc)) return;
      els.search.value = "";
      drawMap();
      focusMarker(event, loc);
      $("#map-svg").scrollIntoView({ behavior: "smooth", block: "center" });
    }));
  }
  function drawMap() {
    const locations = dataset.events.flatMap((event) => safeArray(event.map_locations)
      .filter(locationHasCoords).map((location) => ({ event, location })));
    const unique = uniqueBy(locations, ({ event, location }) =>
      `${idOf(event)}|${location.latitude}|${location.longitude}|${asText(location.name)}|${asText(location.label)}`);
    els.mapEmpty.hidden = unique.length > 0;
    els.markers.innerHTML = unique.map(({ event, location }, index) => {
      const x = 40 + ((location.longitude + 180) / 360) * 820;
      const y = 53 + ((90 - location.latitude) / 180) * 287;
      const label = location.label || location.name || "이름 없는 장소";
      return `<g class="map-location" data-event-id="${escapeHTML(idOf(event))}" data-index="${index}" data-lat="${location.latitude}" data-lon="${location.longitude}" tabindex="0" role="button" aria-label="장소 ${escapeHTML(label)}, 사건 ${escapeHTML(event.title || "제목 없는 사건")}">
        <circle class="halo" cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="8"></circle><circle class="pin" cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="5"></circle>
      </g>`;
    }).join("");
    els.markers.querySelectorAll(".map-location").forEach((marker) => {
      const entry = unique[Number(marker.dataset.index)];
      const label = entry.location.label || entry.location.name || "이름 없는 장소";
      const showTooltip = (event) => {
        els.tooltip.textContent = `${label} · ${entry.event.title || "제목 없는 사건"}`;
        els.tooltip.classList.add("visible");
      };
      marker.addEventListener("mouseenter", showTooltip);
      marker.addEventListener("mouseleave", () => els.tooltip.classList.remove("visible"));
      marker.addEventListener("focus", () => {
        selectedId = idOf(entry.event); renderList(); renderDetail(); marker.classList.add("selected");
      });
      marker.addEventListener("click", () => {
        selectedId = idOf(entry.event); renderList(); renderDetail(); focusMarkers();
      });
      marker.addEventListener("keydown", (event) => {
        if (event.key === "Enter" || event.key === " ") { event.preventDefault(); marker.click(); }
      });
    });
    focusMarkers();
  }
  function focusMarkers() {
    els.markers.querySelectorAll(".map-location").forEach((marker) => {
      marker.classList.toggle("selected", marker.dataset.eventId === selectedId);
    });
  }
  function focusMarker(event, location) {
    selectedId = idOf(event);
    renderList(); renderDetail(); drawMap();
    const match = [...els.markers.querySelectorAll(".map-location")].find((marker) => {
      const entryEvent = getEvent(marker.dataset.eventId);
      if (idOf(entryEvent) !== idOf(event)) return false;
      return Number(marker.dataset.lat) === location.latitude && Number(marker.dataset.lon) === location.longitude;
    });
    if (match) {
      match.classList.add("selected");
      match.focus({ preventScroll: true });
    }
  }
  els.refresh.addEventListener("click", loadData);
  els.retry.addEventListener("click", loadData);
  els.search.addEventListener("input", renderList);
  els.category.addEventListener("change", renderList);
  els.sort.addEventListener("change", renderList);
  loadData();
})();
