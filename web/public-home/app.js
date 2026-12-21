(() => {
  "use strict";

  const events = [
    {
      id: "lisbon", day: 0, date: "6월 12일", time: "08:20 UTC", category: "climate",
      location: "리스본, 포르투갈", coords: [38.7223, -9.1393],
      title: "동네 그늘길 계획이 시작되다",
      summary: "학교와 진료소, 대중교통을 잇는 시원한 보행 경로를 설계하는 가상의 도시 시범사업입니다."
    },
    {
      id: "accra", day: 1, date: "6월 13일", time: "14:05 UTC", category: "community",
      location: "아크라, 가나", coords: [5.6037, -0.1870],
      title: "시장 협동조합이 공동 거점을 열다",
      summary: "지역 상인들이 항구 인근에 보관 공간과 교육장을 함께 마련한 가상의 사례입니다."
    },
    {
      id: "dhaka", day: 2, date: "6월 14일", time: "09:40 UTC", category: "infrastructure",
      location: "다카, 방글라데시", coords: [23.8103, 90.4125],
      title: "운하 산책로가 두 지역을 다시 잇다",
      summary: "강변 산책로와 동네 버스 노선을 연결한 가상의 공공사업 소식입니다."
    },
    {
      id: "nairobi", day: 3, date: "6월 15일", time: "16:15 UTC", category: "community",
      location: "나이로비, 케냐", coords: [-1.2921, 36.8219],
      title: "수리 모임이 빈터를 작업 공간으로 바꾸다",
      summary: "공구와 수업, 수리를 위한 주민 주도 공간을 다룬 데모용 기사입니다."
    },
    {
      id: "manila", day: 4, date: "6월 16일", time: "11:30 UTC", category: "climate",
      location: "마닐라, 필리핀", coords: [14.5995, 120.9842],
      title: "항만 지역에서 폭염 알림망을 시험하다",
      summary: "더운 날 그늘 쉼터와 주민 확인 체계를 연결한 가상의 시범사업입니다."
    },
    {
      id: "oslo", day: 5, date: "6월 17일", time: "07:55 UTC", category: "infrastructure",
      location: "오슬로, 노르웨이", coords: [59.9139, 10.7522],
      title: "여객선 터미널에 지역 에너지 저장소가 들어서다",
      summary: "작은 배터리로 해안 교통을 지원하는 가상의 기반시설 사례입니다."
    }
  ];

  const categoryNames = { climate: "기후", community: "지역사회", infrastructure: "기반시설" };
  const colors = { climate: "#2c82bd", community: "#1768ad", infrastructure: "#80afd2" };
  const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
  const mapElement = document.getElementById("map");
  const listElement = document.getElementById("event-list");
  const timeRange = document.getElementById("time-range");
  const timeLabel = document.getElementById("timeline-date");
  const previousButton = document.getElementById("previous-day");
  const nextButton = document.getElementById("next-day");
  const playButton = document.getElementById("play-timeline");
  const mapMarkers = new Map();
  let map;
  let activeFilter = "all";
  let selectedId = null;
  let timer = null;

  function shownEvents() {
    const maxDay = Number(timeRange.value);
    return events.filter((event) => event.day <= maxDay && (activeFilter === "all" || event.category === activeFilter));
  }

  function popupMarkup(event) {
    return `<div class="popup-card"><span class="popup-kicker">${categoryNames[event.category]} · ${event.date}</span><h4>${event.title}</h4><p>${event.summary}</p></div>`;
  }

  function markerIcon(event, active) {
    return L.divIcon({
      className: "",
      html: `<span class="custom-marker${active ? " active" : ""}" style="--marker-color:${colors[event.category]}"><span class="marker-pulse"></span><span class="marker-core"></span></span>`,
      iconSize: [23, 23],
      iconAnchor: [11, 11],
      popupAnchor: [0, -11]
    });
  }

  function buildMap() {
    if (!window.L) {
      mapElement.innerHTML = '<div class="map-fallback">OpenStreetMap 지도를 불러오려면 인터넷 연결이 필요합니다. 예시 사건 목록은 계속 확인할 수 있습니다.</div>';
      return;
    }
    map = L.map("map", { zoomControl: true, scrollWheelZoom: false, worldCopyJump: true, minZoom: 2 }).setView([23, 20], 2);
    L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
      maxZoom: 18,
      attribution: '&copy; <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener noreferrer">OpenStreetMap contributors</a>'
    }).addTo(map);
    events.forEach((event) => {
      const marker = L.marker(event.coords, { icon: markerIcon(event, false), keyboard: true, title: `${event.location}: ${event.title}` });
      marker.bindPopup(popupMarkup(event), { closeButton: true, maxWidth: 240 });
      marker.on("click", () => selectEvent(event.id, false));
      marker.addTo(map);
      mapMarkers.set(event.id, marker);
    });
    map.on("keydown", (e) => {
      if (e.originalEvent.key === "Escape") map.closePopup();
    });
  }

  function selectEvent(id, pan = true) {
    selectedId = id;
    const event = events.find((item) => item.id === id);
    mapMarkers.forEach((marker, markerId) => {
      const item = events.find((entry) => entry.id === markerId);
      marker.setIcon(markerIcon(item, markerId === id));
    });
    document.querySelectorAll(".event-card").forEach((card) => {
      const active = card.dataset.id === id;
      card.classList.toggle("is-selected", active);
      if (active) card.setAttribute("aria-current", "true");
      else card.removeAttribute("aria-current");
    });
    if (event && map && pan) {
      map.flyTo(event.coords, Math.max(map.getZoom(), 4), { duration: reducedMotion.matches ? 0 : .7 });
      mapMarkers.get(id).openPopup();
    }
  }

  function renderList() {
    const visible = shownEvents().slice().reverse();
    listElement.replaceChildren();
    if (!visible.length) {
      const empty = document.createElement("div");
      empty.className = "list-empty";
      empty.innerHTML = "<strong>선택한 범위에 예시 사건이 없습니다.</strong>날짜를 앞으로 이동하거나 다른 주제를 선택하세요.";
      listElement.append(empty);
    }
    visible.forEach((event) => {
      const card = document.createElement("button");
      card.type = "button";
      card.className = `event-card${selectedId === event.id ? " is-selected" : ""}`;
      card.dataset.id = event.id;
      card.setAttribute("aria-label", `${event.location}, ${event.title}, ${event.date}`);
      card.innerHTML = `<span class="event-meta"><i class="event-category-dot ${event.category}"></i><span>${categoryNames[event.category]}</span><span>·</span><span>${event.date}</span><span>·</span><span>${event.time}</span></span><span class="event-location">${event.location}</span><h4>${event.title}</h4><p>${event.summary}</p>`;
      card.addEventListener("click", () => selectEvent(event.id));
      listElement.append(card);
    });
    document.getElementById("visible-count").textContent = String(visible.length).padStart(2, "0");
    document.getElementById("rail-count").textContent = String(visible.length).padStart(2, "0");
    mapMarkers.forEach((marker, id) => {
      const isVisible = visible.some((event) => event.id === id);
      if (isVisible) marker.addTo(map);
      else map.removeLayer(marker);
    });
    if (selectedId && !visible.some((event) => event.id === selectedId)) {
      selectedId = null;
      mapMarkers.forEach((marker, id) => marker.setIcon(markerIcon(events.find((event) => event.id === id), false)));
    }
    const day = Number(timeRange.value);
    timeLabel.textContent = day === events.length - 1 ? "전체 예시 기간" : `${events[day].date}까지`;
    previousButton.disabled = day <= 0;
    nextButton.disabled = day >= events.length - 1;
    const progress = (day / (events.length - 1)) * 100;
    timeRange.style.setProperty("--progress", `${progress}%`);
  }

  function setDay(value) {
    timeRange.value = String(Math.max(0, Math.min(events.length - 1, Number(value))));
    renderList();
  }

  function stopPlayback() {
    if (timer) window.clearInterval(timer);
    timer = null;
    playButton.setAttribute("aria-pressed", "false");
    playButton.querySelector(".play-glyph").textContent = "▶";
    playButton.querySelector(".play-label").textContent = "시간 재생";
  }

  function startPlayback() {
    if (Number(timeRange.value) >= events.length - 1) setDay(0);
    playButton.setAttribute("aria-pressed", "true");
    playButton.querySelector(".play-glyph").textContent = "Ⅱ";
    playButton.querySelector(".play-label").textContent = "일시 정지";
    timer = window.setInterval(() => {
      const next = Number(timeRange.value) + 1;
      if (next >= events.length) {
        stopPlayback();
        return;
      }
      setDay(next);
    }, 1500);
  }

  document.querySelectorAll(".filter-chip").forEach((button) => {
    button.addEventListener("click", () => {
      activeFilter = button.dataset.filter;
      document.querySelectorAll(".filter-chip").forEach((chip) => {
        const active = chip === button;
        chip.classList.toggle("is-active", active);
        chip.setAttribute("aria-pressed", String(active));
      });
      renderList();
    });
  });
  timeRange.addEventListener("input", () => {
    stopPlayback();
    renderList();
  });
  previousButton.addEventListener("click", () => setDay(Number(timeRange.value) - 1));
  nextButton.addEventListener("click", () => setDay(Number(timeRange.value) + 1));
  playButton.addEventListener("click", () => {
    if (timer) stopPlayback();
    else startPlayback();
  });
  document.getElementById("reset-map").addEventListener("click", () => {
    if (map) {
      map.closePopup();
      map.flyTo([23, 20], 2, { duration: reducedMotion.matches ? 0 : .7 });
    }
    selectedId = null;
    renderList();
  });
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) stopPlayback();
  });

  buildMap();
  renderList();
})();
