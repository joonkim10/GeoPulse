(async () => {
  "use strict";

  const events = [
    {
      id: "seoul",
      code: "GP-01",
      date: "6월 18일",
      time: "09:15 UTC",
      category: "infrastructure",
      location: "서울, 대한민국",
      coords: [37.5665, 126.9780],
      title: "도심 미세기후 센서망이 대중교통과 연동되다",
      summary: "마닐라 항만 폭염 알림망이 공개한 운영 기준을 적용해 서울 환승역 센서 정보를 대중교통 안내에 연결한 가상의 후속 시범사업입니다.",
      impact: "스마트 교통 연동",
      scale: "수도권 42개 환승 거점",
      highlights: [
        "마닐라 파일럿이 공개한 폭염 알림 기준을 환승역 센서 안내에 적용",
        "여름철 폭염 시 그늘 우선 보행 경로 자동 안내 기능 시범 적용",
        "공개 API 형태로 시민 앱에 시간대별 체감온도 지도 제공"
      ],
    },
    {
      id: "oslo",
      code: "GP-02",
      date: "6월 17일",
      time: "07:55 UTC",
      category: "infrastructure",
      location: "오슬로, 노르웨이",
      coords: [59.9139, 10.7522],
      title: "여객선 터미널에 지역 에너지 저장소가 들어서다",
      summary: "소형 모듈형 배터리 저장소를 항만 여객선 충전소와 연계해 출퇴근 시간대 전력 피크를 분산하는 가상의 해안 기반시설 사례입니다.",
      impact: "해안 전력 분산",
      scale: "피오르드 5개 선착장",
      highlights: [
        "전기 여객선 급속 충전 시 지역 배전망 부하 34% 완화",
        "야간 풍력 잉여 전력을 저장해 주간 운항에 우선 공급",
        "항만 인근 상업지구의 비상 전력 백업 역할 병행"
      ],
    },
    {
      id: "manila",
      code: "GP-03",
      date: "6월 16일",
      time: "11:30 UTC",
      category: "climate",
      location: "마닐라, 필리핀",
      coords: [14.5995, 120.9842],
      title: "항만 지역에서 폭염 알림망을 시험하다",
      summary: "폭염 알림망 운영 기준을 공개해 서울의 환승 센서 시범사업 설계에 제공한 가상의 도시 기후 대응 프로젝트입니다.",
      impact: "폭염 조기 경보",
      scale: "항만 인근 6개 지구",
      highlights: [
        "폭염 경보 운영 기준을 공개해 서울 환승 센서 시범사업에 제공",
        "지역 보건 자원봉사자와 취약계층 안부 체크리스트 연동",
        "야외 작업자를 위한 시간대별 휴식 권고 지표 시각화"
      ],
    },
    {
      id: "nairobi",
      code: "GP-04",
      date: "6월 15일",
      time: "16:15 UTC",
      category: "community",
      location: "나이로비, 케냐",
      coords: [-1.2921, 36.8219],
      title: "수리 모임이 빈터를 작업 공간으로 바꾸다",
      summary: "유휴 부지에 태양광 조명과 공구 도서관을 설치해 주민들이 소형 전자기기와 자전거를 함께 고치는 가상의 커뮤니티 공간 사례입니다.",
      impact: "순환 경제 거점",
      scale: "지역 주민 1,200여 명",
      highlights: [
        "주말 공동 수리 워크숍을 통해 월평균 300건 이상 기기 복구",
        "청년 기술 멘토링 프로그램과 소규모 제작 장비 대여 운영",
        "지역 학교와 연계한 기초 전자·목공 실습 공간으로 확장"
      ],
    },
    {
      id: "dhaka",
      code: "GP-05",
      date: "6월 14일",
      time: "09:40 UTC",
      category: "infrastructure",
      location: "다카, 방글라데시",
      coords: [23.8103, 90.4125],
      title: "운하 산책로가 두 지역을 다시 잇다",
      summary: "정비된 강변 산책로와 투수성 보도블록, 순환 셔틀 노선을 연결해 우기 침수를 줄이고 통근 시간을 단축한 가상의 공공사업 소식입니다.",
      impact: "수변 보행 연결",
      scale: "운하 구간 4.8km",
      highlights: [
        "우천 시 배수 용량을 높인 생태 저류형 산책로 구간 조성",
        "단절됐던 두 주거지 사이 도보 이동 시간 평균 18분 단축",
        "야간 보행 안전을 위한 태양광 가로등 140기 설치"
      ],
    },
    {
      id: "accra",
      code: "GP-06",
      date: "6월 13일",
      time: "14:05 UTC",
      category: "community",
      location: "아크라, 가나",
      coords: [5.6037, -0.1870],
      title: "시장 협동조합이 공동 거점을 열다",
      summary: "항구 인근 전통시장 상인들이 저온 보관 창고와 디지털 회계 교육장을 공동으로 마련해 농수산물 손실을 줄인 가상의 사례입니다.",
      impact: "상인 물류 협업",
      scale: "협동조합 180개 점포",
      highlights: [
        "태양광 기반 공동 저온 저장고로 신선식품 폐기율 감소",
        "모바일 재고 기록과 공동 배송 예약 시스템 시범 도입",
        "주 2회 상인 대상 실무 금융·포장 교육 세션 운영"
      ],
    },
    {
      id: "lisbon",
      code: "GP-07",
      date: "6월 12일",
      time: "08:20 UTC",
      category: "climate",
      location: "리스본, 포르투갈",
      coords: [38.7223, -9.1393],
      title: "동네 그늘길 계획이 시작되다",
      summary: "학교와 진료소, 대중교통 정류장을 잇는 가로수·차양막 보행축을 설계해 한낮 복사열을 낮추는 가상의 도시 시범사업입니다.",
      impact: "도시 냉각 시범",
      scale: "도심 3개 보행축",
      highlights: [
        "보행자 통행량이 많은 경사로에 이동식 직물 차양막 배치",
        "열화상 측정 데이터를 기반으로 식재 우선 구간 선정",
        "어린이 통학로와 노인 복지시설 진입로에 음수대 확충"
      ],
    },
    {
      id: "vancouver",
      code: "GP-08",
      date: "6월 11일",
      time: "19:10 UTC",
      category: "climate",
      location: "밴쿠버, 캐나다",
      coords: [49.2827, -123.1207],
      title: "해안 습지 복원 센서가 조수 변화를 기록하다",
      summary: "복원 중인 연안 습지에 수위·염도 관측 부표를 배치해 폭풍 해일 완충 효과를 시민과 연구자가 함께 모니터링하는 가상의 프로젝트입니다.",
      impact: "연안 생태 완충",
      scale: "만 연안 12km 구간",
      highlights: [
        "조수 간만의 차와 염생식물 생장 변화를 주간 단위로 기록",
        "만조 시 해안 도로 침수 위험 예측 모델의 기초 자료로 활용",
        "지역 대학과 시민 과학자가 참여하는 공개 관측 대시보드 운영"
      ],
    }
  ];

  const causalRelationships = [
    {
      event_a_id: "manila",
      event_b_id: "seoul",
      relation: "RELATED_EVENT",
      relationship_type: "RESPONSE",
      direction: "A_TO_B",
      event_level_verified: true,
      verification_level: "event_level",
      reason: "서울 시범사업은 마닐라 폭염 알림망이 공개한 운영 기준을 적용해 설계됐습니다.",
      evidence: [
        {
          article_id: "demo-manila-01",
          quote: "폭염 경보 운영 기준을 공개해 서울 환승 센서 시범사업에 제공"
        },
        {
          article_id: "demo-seoul-01",
          quote: "마닐라 파일럿이 공개한 폭염 알림 기준을 환승역 센서 안내에 적용"
        }
      ]
    }
  ];

  try {
    const response = await fetch("/api/public/events.json", { cache: "no-store" });
    if (response.ok) {
      const data = await response.json();
      if (Array.isArray(data.events) && Array.isArray(data.causalRelationships)) {
        events.splice(0, events.length, ...data.events);
        causalRelationships.splice(0, causalRelationships.length, ...data.causalRelationships);
      }
    }
  } catch {
    // The standalone explorer also works without a backend.
  }

  const categoryMeta = {
    climate: { label: "기후", color: "#0ea5e9" },
    infrastructure: { label: "인프라", color: "#2563eb" },
    community: { label: "지역사회", color: "#1d4ed8" }
  };

  const causalTypes = new Set(["CAUSAL", "IMPACT", "RESPONSE", "COMMON_CAUSE"]);
  const relationshipLabels = {
    CAUSAL: "직접 인과",
    IMPACT: "영향",
    RESPONSE: "원인에 대한 대응",
    COMMON_CAUSE: "공통 원인"
  };
  const isCausalRelationship = (relationship) => {
    const directed = ["CAUSAL", "IMPACT", "RESPONSE"].includes(relationship.relationship_type);
    const validDirection = directed
      ? ["A_TO_B", "B_TO_A", "UNKNOWN"].includes(relationship.direction)
      : relationship.direction === "SYMMETRIC";
    return relationship.relation === "RELATED_EVENT"
      && relationship.event_level_verified === true
      && relationship.verification_level === "event_level"
      && causalTypes.has(relationship.relationship_type)
      && validDirection
      && typeof relationship.reason === "string"
      && relationship.reason.trim().length > 0
      && Array.isArray(relationship.evidence)
      && relationship.evidence.length >= 2
      && relationship.evidence.every((item) =>
        item && typeof item.article_id === "string" && typeof item.quote === "string" && item.quote.trim()
      );
  };

  function relationshipsFor(eventId) {
    return causalRelationships.filter((relationship) =>
      isCausalRelationship(relationship)
      && (relationship.event_a_id === eventId || relationship.event_b_id === eventId)
      && events.some((event) => event.id === relationship.event_a_id)
      && events.some((event) => event.id === relationship.event_b_id)
    );
  }

  function relationshipEndpoints(relationship) {
    const sourceId = relationship.direction === "B_TO_A"
      ? relationship.event_b_id
      : relationship.event_a_id;
    const targetId = relationship.direction === "B_TO_A"
      ? relationship.event_a_id
      : relationship.event_b_id;
    return {
      source: events.find((event) => event.id === sourceId),
      target: events.find((event) => event.id === targetId)
    };
  }

  function otherEventFor(relationship, eventId) {
    const otherId = relationship.event_a_id === eventId
      ? relationship.event_b_id
      : relationship.event_a_id;
    return events.find((event) => event.id === otherId);
  }

  const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
  const mapElement = document.getElementById("map");
  const listElement = document.getElementById("event-list");
  const drawerElement = document.getElementById("detail-drawer");
  const drawerBody = document.getElementById("drawer-body");
  const visibleCountElement = document.getElementById("visible-count");
  const tourButton = document.getElementById("tour-toggle");
  const tourLabel = document.getElementById("tour-label");
  const loadingScreen = document.getElementById("loading-screen");
  const loadingPhase = document.getElementById("loading-phase");
  const loadingMessage = document.getElementById("loading-message");
  const loadingProgress = document.getElementById("loading-progress");
  const loadingProgressFill = document.getElementById("loading-progress-fill");
  const loadingProgressValue = document.getElementById("loading-progress-value");
  const loadingError = document.getElementById("loading-error");
  const loadingErrorMessage = document.getElementById("loading-error-message");
  const loadingDismiss = document.getElementById("loading-dismiss");
  const loadingPreviewLabel = document.getElementById("loading-preview-label");
  const loadingPhaseTitle = document.getElementById("loading-title");
  const loadingFootnote = document.getElementById("loading-footnote");
  const appViewport = document.querySelector(".app-viewport");

  const markers = new Map();
  let map = null;
  let arcLayer = null;
  let activeFilter = "all";
  let selectedId = null;
  let tourTimer = null;
  let loadingPreview = false;
  let loadingIsVisible = false;
  let loadingReturnFocus = null;
  let inertBeforeLoading = [];

  function setLoadingVisible(visible) {
    if (loadingIsVisible === visible) return;
    loadingIsVisible = visible;
    loadingScreen.hidden = !visible;
    appViewport.setAttribute("aria-busy", String(visible));
    const coveredRegions = [document.querySelector(".event-sidebar"), document.querySelector(".map-stage")];
    if (visible) {
      loadingReturnFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
      inertBeforeLoading = coveredRegions.map((region) => region.inert);
      coveredRegions.forEach((region) => { region.inert = true; });
      loadingScreen.focus({ preventScroll: true });
    } else {
      coveredRegions.forEach((region, index) => { region.inert = inertBeforeLoading[index] || false; });
      inertBeforeLoading = [];
      if (loadingReturnFocus && loadingReturnFocus.isConnected && !loadingReturnFocus.inert) {
        loadingReturnFocus.focus({ preventScroll: true });
      }
      loadingReturnFocus = null;
    }
  }

  function setLoadingState(options = {}) {
    const phase = typeof options.phase === "string" && options.phase.trim()
      ? options.phase.trim()
      : "데이터 준비 중";
    const message = typeof options.message === "string" && options.message.trim()
      ? options.message.trim()
      : "잠시만 기다려 주세요. 지도와 사건 목록을 준비하고 있습니다.";
    const progress = typeof options.progress === "number" && Number.isFinite(options.progress)
      ? Math.max(0, Math.min(100, options.progress))
      : null;

    loadingPhase.textContent = phase;
    loadingMessage.textContent = message;
    loadingError.hidden = true;
    loadingDismiss.hidden = true;
    loadingScreen.classList.toggle("is-indeterminate", progress === null);

    if (progress === null) {
      loadingProgress.removeAttribute("aria-valuenow");
      loadingProgressFill.style.width = "";
      loadingProgressValue.textContent = "진행 상황 확인 중";
    } else {
      loadingProgress.setAttribute("aria-valuenow", String(Math.round(progress)));
      loadingProgressFill.style.width = `${progress}%`;
      loadingProgressValue.textContent = `${Math.round(progress)}%`;
    }
    loadingPhaseTitle.innerHTML = "사건 데이터를<br><em>불러오고 있습니다</em>";
    loadingFootnote.textContent = "분석을 실행하는 중이 아닙니다. 이벤트 데이터를 준비하고 있습니다.";
    loadingDismiss.textContent = loadingPreview ? "미리보기 닫기" : "화면으로 돌아가기";
    loadingPreviewLabel.hidden = !loadingPreview;
  }

  window.GeoPulseLoading = {
    show(options = {}) {
      loadingPreview = false;
      setLoadingState(options);
      setLoadingVisible(true);
    },
    hide() {
      setLoadingVisible(false);
      loadingPreview = false;
      loadingPreviewLabel.hidden = true;
    },
    fail(message) {
      loadingPreview = false;
      loadingPhase.textContent = "데이터를 불러오지 못했습니다";
      loadingMessage.textContent = "이벤트 데이터를 준비하는 동안 문제가 발생했습니다.";
      loadingProgressValue.textContent = "";
      loadingProgress.removeAttribute("aria-valuenow");
      loadingProgressFill.style.width = "0";
      loadingScreen.classList.remove("is-indeterminate");
      loadingErrorMessage.textContent = typeof message === "string" && message.trim()
        ? message.trim()
        : "잠시 후 다시 시도해 주세요.";
      loadingError.hidden = false;
      loadingDismiss.hidden = false;
      loadingDismiss.textContent = "화면으로 돌아가기";
      loadingPreviewLabel.hidden = true;
      loadingPhaseTitle.innerHTML = "데이터를<br><em>준비하지 못했습니다</em>";
      loadingFootnote.textContent = "데이터 조회가 실패했습니다. 서버 연결 상태를 확인한 뒤 다시 시도해 주세요.";
      setLoadingVisible(true);
    }
  };

  loadingDismiss.addEventListener("click", () => window.GeoPulseLoading.hide());

  function filteredEvents() {
    if (activeFilter === "all") return events;
    return events.filter((event) => event.category === activeFilter);
  }

  function formatCoords(coords) {
    const [lat, lng] = coords;
    const latLabel = `${Math.abs(lat).toFixed(2)}°${lat >= 0 ? "N" : "S"}`;
    const lngLabel = `${Math.abs(lng).toFixed(2)}°${lng >= 0 ? "E" : "W"}`;
    return `${latLabel}, ${lngLabel}`;
  }

  function createMarkerIcon(event, mode) {
    const color = categoryMeta[event.category].color;
    const stateClass = mode === "active"
      ? " is-active"
      : mode === "related"
        ? " is-related"
        : "";
    return L.divIcon({
      className: "",
      html: `
        <div class="pulse-marker${stateClass}" style="--marker-color:${color}">
          <span class="pulse-wave"></span>
          <span class="pulse-wave delay"></span>
          <span class="pulse-orbit"></span>
          <span class="pulse-core"></span>
        </div>
      `,
      iconSize: [34, 34],
      iconAnchor: [17, 17]
    });
  }

  function buildCurvePoints(from, to) {
    const [lat1, lng1] = from;
    const [lat2, lng2] = to;
    const midLat = (lat1 + lat2) / 2;
    const midLng = (lng1 + lng2) / 2;
    const distance = Math.hypot(lat2 - lat1, lng2 - lng1);
    const lift = Math.min(22, Math.max(6, distance * 0.22));
    const ctrlLat = Math.min(82, midLat + lift);
    const ctrlLng = midLng;
    const points = [];
    const steps = 32;
    for (let i = 0; i <= steps; i += 1) {
      const t = i / steps;
      const lat = (1 - t) * (1 - t) * lat1 + 2 * (1 - t) * t * ctrlLat + t * t * lat2;
      const lng = (1 - t) * (1 - t) * lng1 + 2 * (1 - t) * t * ctrlLng + t * t * lng2;
      points.push([lat, lng]);
    }
    return points;
  }

  function drawConnectionArcs(event) {
    if (!map || !arcLayer) return;
    arcLayer.clearLayers();
    if (!event) return;

    relationshipsFor(event.id).forEach((relationship) => {
      const { source, target } = relationshipEndpoints(relationship);
      if (!source || !target) return;
      const curve = buildCurvePoints(source.coords, target.coords);
      L.polyline(curve, {
        color: "#60a5fa",
        weight: 4,
        opacity: 0.22,
        interactive: false,
        className: "connection-arc-glow"
      }).addTo(arcLayer);
      L.polyline(curve, {
        color: "#1d6ce0",
        weight: 2,
        opacity: 0.85,
        interactive: false,
        className: "connection-arc"
      }).addTo(arcLayer);

      if (["A_TO_B", "B_TO_A"].includes(relationship.direction)) {
        const arrowIndex = Math.floor(curve.length * 0.76);
        const before = map.latLngToLayerPoint(curve[Math.max(0, arrowIndex - 1)]);
        const after = map.latLngToLayerPoint(curve[Math.min(curve.length - 1, arrowIndex + 1)]);
        const angle = Math.atan2(after.y - before.y, after.x - before.x) * 180 / Math.PI;
        L.marker(curve[arrowIndex], {
          icon: L.divIcon({
            className: "causal-arrow-icon",
            html: `<span class="causal-arrow" style="--arrow-angle:${angle}deg" aria-hidden="true"></span>`,
            iconSize: [20, 20],
            iconAnchor: [10, 10]
          }),
          interactive: false,
          keyboard: false
        }).addTo(arcLayer);
      }
    });
  }

  function flyToWithDrawerOffset(coords, zoom) {
    if (!map) return;
    const isDesktop = window.innerWidth > 960;
    const drawerOpen = drawerElement.classList.contains("is-open");
    const targetZoom = Math.max(zoom, 4);
    if (isDesktop && drawerOpen) {
      const projected = map.project(coords, targetZoom);
      const offsetPoint = projected.subtract([190, 0]);
      const shiftedCenter = map.unproject(offsetPoint, targetZoom);
      map.flyTo(shiftedCenter, targetZoom, {
        duration: reducedMotion.matches ? 0 : 0.95,
        easeLinearity: 0.22
      });
    } else {
      map.flyTo(coords, targetZoom, {
        duration: reducedMotion.matches ? 0 : 0.95,
        easeLinearity: 0.22
      });
    }
  }

  function buildMap() {
    if (!window.L) {
      mapElement.innerHTML = '<div class="map-fallback">OpenStreetMap 지도를 불러오려면 인터넷 연결이 필요합니다.</div>';
      return;
    }

    map = L.map("map", {
      zoomControl: false,
      scrollWheelZoom: true,
      worldCopyJump: true,
      minZoom: 2,
      maxZoom: 16
    }).setView([32, 62], 3);

    L.control.zoom({ position: "bottomright" }).addTo(map);

    L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
      maxZoom: 18,
      attribution: '&copy; <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener noreferrer">OpenStreetMap</a>'
    }).addTo(map);

    arcLayer = L.layerGroup().addTo(map);

    events.forEach((event) => {
      const marker = L.marker(event.coords, {
        icon: createMarkerIcon(event, "default"),
        keyboard: true,
        title: `${event.location} — ${event.title}`
      });
      marker.bindTooltip(`${event.location}`, {
        direction: "top",
        offset: [0, -14],
        className: "marker-label-tip"
      });
      marker.on("click", () => {
        stopTour();
        selectEvent(event.id, true);
      });
      marker.addTo(map);
      markers.set(event.id, marker);
    });
  }

  function renderDetail(event) {
    if (!event) {
      drawerElement.classList.remove("is-open");
      drawerElement.setAttribute("aria-hidden", "true");
      drawConnectionArcs(null);
      return;
    }

    const meta = categoryMeta[event.category];
    document.getElementById("detail-code").textContent = event.code;
    const catEl = document.getElementById("detail-category");
    catEl.textContent = meta.label;
    catEl.style.background = meta.color;
    document.getElementById("detail-location").textContent = event.location;
    document.getElementById("detail-title").textContent = event.title;
    document.getElementById("detail-time").textContent = `${event.date} · ${event.time}`;
    document.getElementById("detail-coords").textContent = formatCoords(event.coords);
    document.getElementById("detail-impact").textContent = event.impact;
    document.getElementById("detail-scale").textContent = event.scale;
    document.getElementById("detail-summary").textContent = event.summary;

    const highlightsEl = document.getElementById("detail-highlights");
    highlightsEl.replaceChildren();
    event.highlights.forEach((text) => {
      const li = document.createElement("li");
      li.textContent = text;
      highlightsEl.append(li);
    });

    const relatedEl = document.getElementById("detail-related");
    relatedEl.replaceChildren();
    const relationships = relationshipsFor(event.id);
    relationships.forEach((relationship) => {
      const target = otherEventFor(relationship, event.id);
      const { source, target: outcome } = relationshipEndpoints(relationship);
      if (!target) return;
      const chip = document.createElement("button");
      chip.type = "button";
      chip.className = "related-chip";
      const copy = document.createElement("span");
      copy.className = "relationship-copy";
      const kind = document.createElement("span");
      kind.className = "relationship-kind";
      kind.textContent = `${relationshipLabels[relationship.relationship_type]} · 데모 관계`;
      const title = document.createElement("strong");
      title.textContent = target.title;
      const direction = document.createElement("span");
      direction.className = "relationship-direction";
      direction.textContent = relationship.direction === "SYMMETRIC"
        ? `${source.location} ↔ ${outcome.location}`
        : relationship.direction === "UNKNOWN"
          ? `방향 미확정 · ${source.location} / ${outcome.location}`
          : `${source.location} → ${outcome.location}`;
      const reason = document.createElement("p");
      reason.className = "relationship-reason";
      reason.textContent = relationship.reason;
      const evidence = document.createElement("span");
      evidence.className = "relationship-evidence";
      evidence.textContent = `양쪽 사건의 근거 ${relationship.evidence.length}건`;
      copy.append(kind, title, direction, reason, evidence);
      const arrow = document.createElement("span");
      arrow.className = "related-arrow";
      arrow.setAttribute("aria-hidden", "true");
      arrow.textContent = "→";
      chip.append(copy, arrow);
      chip.addEventListener("click", () => {
        stopTour();
        if (activeFilter !== "all" && target.category !== activeFilter) {
          setFilter("all");
        }
        selectEvent(target.id, true);
      });
      relatedEl.append(chip);
    });
    if (!relationships.length) {
      const empty = document.createElement("p");
      empty.className = "relationship-empty";
      empty.textContent = "확인된 인과 관계가 없습니다.";
      relatedEl.append(empty);
    }

    drawerElement.classList.add("is-open");
    drawerElement.setAttribute("aria-hidden", "false");
    drawerBody.classList.remove("is-switching");
    void drawerBody.offsetWidth;
    drawerBody.classList.add("is-switching");
    drawerBody.scrollTop = 0;

    drawConnectionArcs(event);
  }

  function updateMarkerStates() {
    const selected = events.find((item) => item.id === selectedId);
    const relatedSet = new Set(selected
      ? relationshipsFor(selected.id).map((relationship) => otherEventFor(relationship, selected.id)?.id).filter(Boolean)
      : []);
    markers.forEach((marker, id) => {
      const event = events.find((item) => item.id === id);
      const mode = id === selectedId
        ? "active"
        : relatedSet.has(id)
          ? "related"
          : "default";
      marker.setIcon(createMarkerIcon(event, mode));
      marker.setZIndexOffset(id === selectedId ? 800 : relatedSet.has(id) ? 400 : 0);
    });
  }

  function selectEvent(id, pan = true) {
    selectedId = id;
    const event = events.find((item) => item.id === id);

    document.querySelectorAll(".event-card").forEach((card) => {
      const isSelected = card.dataset.id === id;
      card.classList.toggle("is-selected", isSelected);
      card.setAttribute("aria-selected", String(isSelected));
      if (isSelected) {
        card.scrollIntoView({ behavior: reducedMotion.matches ? "auto" : "smooth", block: "nearest" });
      }
    });

    renderDetail(event);
    updateMarkerStates();

    if (event && pan) {
      flyToWithDrawerOffset(event.coords, 4);
    }
  }

  function renderList() {
    const visible = filteredEvents();
    listElement.replaceChildren();

    visible.forEach((event, index) => {
      const meta = categoryMeta[event.category];
      const card = document.createElement("button");
      card.type = "button";
      card.role = "option";
      card.className = `event-card${selectedId === event.id ? " is-selected" : ""}`;
      card.dataset.id = event.id;
      card.style.setProperty("--i", String(index));
      card.setAttribute("aria-selected", String(selectedId === event.id));
      card.innerHTML = `
        <div class="card-top">
          <span class="card-cat"><i class="cat-dot ${event.category}" aria-hidden="true"></i>${meta.label}</span>
          <span class="card-date">${event.date}</span>
        </div>
        <h3 class="card-title">${event.title}</h3>
        <div class="card-location">${event.location}</div>
      `;
      card.addEventListener("click", () => {
        stopTour();
        selectEvent(event.id, true);
      });
      listElement.append(card);
    });

    visibleCountElement.textContent = String(visible.length).padStart(2, "0");

    if (map) {
      markers.forEach((marker, id) => {
        const show = visible.some((item) => item.id === id);
        if (show && !map.hasLayer(marker)) marker.addTo(map);
        if (!show && map.hasLayer(marker)) map.removeLayer(marker);
      });
    }

    if (selectedId && !visible.some((item) => item.id === selectedId)) {
      selectedId = null;
      renderDetail(null);
      updateMarkerStates();
    }
  }

  function setFilter(filter) {
    activeFilter = filter;
    document.querySelectorAll(".filter-tab").forEach((tab) => {
      const active = tab.dataset.filter === filter;
      tab.classList.toggle("is-active", active);
      tab.setAttribute("aria-selected", String(active));
    });
    renderList();
  }

  function stepEvent(delta) {
    const visible = filteredEvents();
    if (!visible.length) return;
    const currentIndex = visible.findIndex((item) => item.id === selectedId);
    const nextIndex = currentIndex < 0
      ? 0
      : (currentIndex + delta + visible.length) % visible.length;
    selectEvent(visible[nextIndex].id, true);
  }

  function stopTour() {
    if (tourTimer) {
      window.clearInterval(tourTimer);
      tourTimer = null;
    }
    tourButton.setAttribute("aria-pressed", "false");
    tourLabel.textContent = "자동 순회";
  }

  function startTour() {
    stopTour();
    tourButton.setAttribute("aria-pressed", "true");
    tourLabel.textContent = "순회 중지";
    stepEvent(1);
    tourTimer = window.setInterval(() => {
      stepEvent(1);
    }, 4200);
  }

  document.querySelectorAll(".filter-tab").forEach((tab) => {
    tab.addEventListener("click", () => {
      stopTour();
      setFilter(tab.dataset.filter);
    });
  });

  document.getElementById("detail-close").addEventListener("click", () => {
    stopTour();
    selectedId = null;
    document.querySelectorAll(".event-card").forEach((card) => {
      card.classList.remove("is-selected");
      card.setAttribute("aria-selected", "false");
    });
    renderDetail(null);
    updateMarkerStates();
  });

  document.getElementById("prev-event").addEventListener("click", () => {
    stopTour();
    stepEvent(-1);
  });

  document.getElementById("next-event").addEventListener("click", () => {
    stopTour();
    stepEvent(1);
  });

  document.getElementById("focus-event").addEventListener("click", () => {
    const current = events.find((item) => item.id === selectedId);
    if (current) flyToWithDrawerOffset(current.coords, 6);
  });

  document.getElementById("reset-map").addEventListener("click", () => {
    stopTour();
    selectedId = null;
    document.querySelectorAll(".event-card").forEach((card) => {
      card.classList.remove("is-selected");
      card.setAttribute("aria-selected", "false");
    });
    renderDetail(null);
    updateMarkerStates();
    if (map) {
      map.flyTo([26, 28], 2.5, { duration: reducedMotion.matches ? 0 : 0.85 });
    }
  });

  tourButton.addEventListener("click", () => {
    if (tourTimer) stopTour();
    else startTour();
  });

  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && selectedId) {
      stopTour();
      selectedId = null;
      document.querySelectorAll(".event-card").forEach((card) => {
        card.classList.remove("is-selected");
        card.setAttribute("aria-selected", "false");
      });
      renderDetail(null);
      updateMarkerStates();
    }
  });

  document.addEventListener("visibilitychange", () => {
    if (document.hidden) stopTour();
  });

  buildMap();
  renderList();
  if (window.innerWidth > 960 && events.length) {
    selectEvent(events[0].id, false);
  }

  if (new URLSearchParams(window.location.search).get("loading") === "preview") {
    loadingPreview = true;
    setLoadingState({
      phase: "데이터 준비 중",
      message: "이 화면은 실제 요청이 아닌 로딩 화면 미리보기입니다. 분석은 실행되지 않습니다.",
      progress: null
    });
    loadingFootnote.textContent = "미리보기 상태 · 로컬 데모 이벤트와 지도는 변경되지 않았습니다.";
    loadingDismiss.hidden = false;
    loadingDismiss.textContent = "미리보기 닫기";
    loadingPreviewLabel.hidden = false;
    setLoadingVisible(true);
  }
})();
