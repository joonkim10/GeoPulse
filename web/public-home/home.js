(() => {
  "use strict";
  const canvas = document.getElementById("globe-canvas");
  const fallback = document.getElementById("globe-fallback");
  if (!canvas) return;

  const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
  const events = [
    { id: "seoul", lat: 37.5665, lon: 126.978, links: ["manila", "oslo"] },
    { id: "oslo", lat: 59.9139, lon: 10.7522, links: ["lisbon", "seoul"] },
    { id: "manila", lat: 14.5995, lon: 120.9842, links: ["dhaka", "seoul"] },
    { id: "nairobi", lat: -1.2921, lon: 36.8219, links: ["accra", "lisbon"] },
    { id: "dhaka", lat: 23.8103, lon: 90.4125, links: ["manila", "accra"] },
    { id: "accra", lat: 5.6037, lon: -0.187, links: ["nairobi", "dhaka"] },
    { id: "lisbon", lat: 38.7223, lon: -9.1393, links: ["oslo", "vancouver"] },
    { id: "vancouver", lat: 49.2827, lon: -123.1207, links: ["lisbon", "oslo"] },
    { id: "tokyo", lat: 35.6762, lon: 139.6503, links: ["seoul", "manila"] },
    { id: "mexico", lat: 19.4326, lon: -99.1332, links: ["vancouver", "accra"] },
    { id: "london", lat: 51.5072, lon: -0.1276, links: ["lisbon", "oslo"] },
    { id: "sydney", lat: -33.8688, lon: 151.2093, links: ["tokyo", "manila"] },
    { id: "new-york", lat: 40.7128, lon: -74.006, links: ["lisbon", "vancouver"] },
    { id: "dubai", lat: 25.2048, lon: 55.2708, links: ["oslo", "nairobi"] },
    { id: "sao-paulo", lat: -23.5505, lon: -46.6333, links: ["accra", "mexico"] }
  ];
  const landPolygons = [
    [[-168,72],[-150,70],[-138,60],[-130,54],[-128,44],[-117,32],[-108,24],[-97,18],[-89,16],[-82,24],[-80,9],[-68,10],[-60,18],[-54,34],[-65,48],[-82,57],[-101,68],[-128,73]],
    [[-81,12],[-68,10],[-51,-2],[-45,-14],[-51,-27],[-67,-55],[-74,-44],[-78,-23]],
    [[-11,72],[10,71],[31,69],[46,59],[65,57],[82,69],[104,71],[126,61],[149,51],[159,43],[144,32],[126,22],[115,8],[99,6],[83,17],[72,25],[60,25],[49,38],[37,31],[28,40],[16,37],[6,44],[-4,51]],
    [[-17,35],[2,37],[17,33],[31,30],[40,17],[49,10],[43,-4],[38,-18],[28,-34],[14,-35],[1,-28],[-8,-10],[-16,8]],
    [[112,-11],[127,-11],[143,-18],[154,-27],[147,-39],[132,-43],[115,-34]],
    [[-53,82],[-35,78],[-23,73],[-39,61],[-54,60],[-61,69]]
  ];
  const colors = [0x277bd0, 0x185fac, 0x43a1d7];
  let THREE;
  let renderer;
  let scene;
  let camera;
  let planet;
  let markerEntries = [];
  let arcEntries = [];
  let raf = 0;
  let lastFrame = 0;
  let pointerDown = false;
  let lastPointerX = 0;
  let targetRotation = -0.22;
  let width = 0;
  let height = 0;
  let failed = false;

  function showFallback() {
    failed = true;
    if (renderer) {
      renderer.setAnimationLoop(null);
      renderer.dispose();
    }
    canvas.hidden = true;
    if (fallback) fallback.hidden = false;
  }

  function vectorFor(lat, lon, radius) {
    const phi = THREE.MathUtils.degToRad(90 - lat);
    const theta = THREE.MathUtils.degToRad(lon + 90);
    return new THREE.Vector3(
      -radius * Math.cos(theta) * Math.sin(phi),
      radius * Math.cos(phi),
      radius * Math.sin(theta) * Math.sin(phi)
    );
  }

  function makeMapTexture() {
    const mapCanvas = document.createElement("canvas");
    mapCanvas.width = 2048;
    mapCanvas.height = 1024;
    const ctx = mapCanvas.getContext("2d");
    if (!ctx) return null;
    const w = mapCanvas.width;
    const h = mapCanvas.height;
    ctx.fillStyle = "#e8f3fd";
    ctx.fillRect(0, 0, w, h);

    const project = ([lon, lat]) => {
      const x = ((.75 - lon / 360) % 1 + 1) % 1 * w;
      return [x, (90 - lat) / 180 * h];
    };
    landPolygons.forEach((polygon) => {
      const coords = polygon.map(project);
      for (let i = 1; i < coords.length; i += 1) {
        while (coords[i][0] - coords[i - 1][0] > w / 2) coords[i][0] -= w;
        while (coords[i][0] - coords[i - 1][0] < -w / 2) coords[i][0] += w;
      }
      for (const offset of [-w, 0, w, w * 2]) {
        ctx.beginPath();
        coords.forEach(([x, y], index) => {
          if (index === 0) ctx.moveTo(x + offset, y);
          else ctx.lineTo(x + offset, y);
        });
        ctx.closePath();
        ctx.fillStyle = "#b9d5eb";
        ctx.fill();
        ctx.strokeStyle = "rgba(105, 158, 202, .54)";
        ctx.lineWidth = 2;
        ctx.stroke();
      }
    });
    ctx.strokeStyle = "rgba(89, 145, 193, .16)";
    ctx.lineWidth = 1;
    for (let lat = -60; lat <= 60; lat += 30) {
      const y = (90 - lat) / 180 * h;
      ctx.beginPath();
      ctx.moveTo(0, y);
      ctx.lineTo(w, y);
      ctx.stroke();
    }
    for (let lon = -180; lon <= 180; lon += 30) {
      const x = ((.75 - lon / 360) % 1 + 1) % 1 * w;
      ctx.beginPath();
      ctx.moveTo(x, 0);
      ctx.lineTo(x, h);
      ctx.stroke();
    }
    const texture = new THREE.CanvasTexture(mapCanvas);
    texture.colorSpace = THREE.SRGBColorSpace;
    texture.anisotropy = renderer.capabilities.getMaxAnisotropy();
    return texture;
  }

  function buildArcs() {
    const linksSeen = new Set();
    const markerById = new Map(events.map((event) => [event.id, event]));
    events.forEach((event, eventIndex) => {
      event.links.forEach((targetId) => {
        const target = markerById.get(targetId);
        if (!target) return;
        const key = [event.id, targetId].sort().join("::");
        if (linksSeen.has(key)) return;
        linksSeen.add(key);
        const from = vectorFor(event.lat, event.lon, 2.49);
        const to = vectorFor(target.lat, target.lon, 2.49);
        const points = [];
        const steps = 64;
        for (let step = 0; step <= steps; step += 1) {
          const t = step / steps;
          const point = from.clone().lerp(to, t).normalize();
          const height = 2.49 + Math.sin(Math.PI * t) * .24;
          points.push(point.multiplyScalar(height));
        }
        const geometry = new THREE.BufferGeometry().setFromPoints(points);
        const material = new THREE.LineDashedMaterial({
          color: 0x3d8bd0, transparent: true, opacity: .62,
          dashSize: .055, gapSize: .045, linewidth: 1
        });
        const line = new THREE.Line(geometry, material);
        line.computeLineDistances();
        planet.add(line);
        const bead = new THREE.Mesh(
          new THREE.SphereGeometry(.023, 8, 8),
          new THREE.MeshBasicMaterial({ color: colors[eventIndex % colors.length] })
        );
        planet.add(bead);
        arcEntries.push({ line, bead, from, to, phase: eventIndex * .73, index: eventIndex });
      });
    });
  }

  function buildMarkers() {
    events.forEach((event, index) => {
      const position = vectorFor(event.lat, event.lon, 2.51);
      const group = new THREE.Group();
      group.position.copy(position);
      group.quaternion.setFromUnitVectors(new THREE.Vector3(0, 0, 1), position.clone().normalize());
      const color = colors[index % colors.length];
      const core = new THREE.Mesh(
        new THREE.SphereGeometry(.035, 14, 10),
        new THREE.MeshBasicMaterial({ color })
      );
      core.position.z = .018;
      const ring = new THREE.Mesh(
        new THREE.RingGeometry(.055, .068, 32),
        new THREE.MeshBasicMaterial({ color, transparent: true, opacity: .52, side: THREE.DoubleSide })
      );
      ring.position.z = .02;
      const pulse = new THREE.Mesh(
        new THREE.RingGeometry(.075, .084, 32),
        new THREE.MeshBasicMaterial({ color, transparent: true, opacity: .23, side: THREE.DoubleSide })
      );
      pulse.position.z = .019;
      group.add(core, ring, pulse);
      planet.add(group);
      markerEntries.push({ group, core, pulse, index });
    });
  }

  function addAtmosphere() {
    const atmosphere = new THREE.Mesh(
      new THREE.SphereGeometry(2.58, 48, 32),
      new THREE.MeshBasicMaterial({
        color: 0x79b8ed, transparent: true, opacity: .09,
        side: THREE.BackSide, depthWrite: false
      })
    );
    planet.add(atmosphere);
  }

  function initGlobe(three) {
    THREE = three;
    try {
      renderer = new THREE.WebGLRenderer({
        canvas, alpha: true, antialias: true, powerPreference: "low-power"
      });
      renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
      renderer.outputColorSpace = THREE.SRGBColorSpace;
      renderer.setClearColor(0x000000, 0);
      scene = new THREE.Scene();
      camera = new THREE.PerspectiveCamera(34, 1, .1, 40);
      camera.position.set(0, 0, 8.15);
      planet = new THREE.Group();
      planet.rotation.x = .10;
      planet.rotation.y = targetRotation;
      scene.add(planet);

      scene.add(new THREE.HemisphereLight(0xffffff, 0x9fc2e2, 2.1));
      const keyLight = new THREE.DirectionalLight(0xffffff, 1.4);
      keyLight.position.set(-3, 4, 7);
      scene.add(keyLight);

      const mapTexture = makeMapTexture();
      if (!mapTexture) throw new Error("2D texture canvas unavailable");
      const globe = new THREE.Mesh(
        new THREE.SphereGeometry(2.45, 96, 64),
        new THREE.MeshStandardMaterial({
          map: mapTexture, roughness: .84, metalness: 0,
          emissive: 0x386d9e, emissiveIntensity: .09
        })
      );
      planet.add(globe);
      addAtmosphere();
      buildArcs();
      buildMarkers();

      const orbit = new THREE.Mesh(
        new THREE.TorusGeometry(2.68, .003, 4, 180),
        new THREE.MeshBasicMaterial({ color: 0x94bce2, transparent: true, opacity: .48 })
      );
      orbit.rotation.x = 1.22;
      orbit.rotation.y = -.28;
      planet.add(orbit);
      canvas.hidden = false;
      if (fallback) fallback.hidden = true;
      resize();
      draw(performance.now());
      canvas.addEventListener("webglcontextlost", handleContextLost, false);
    } catch (error) {
      showFallback();
    }
  }

  function handleContextLost(event) {
    event.preventDefault();
    showFallback();
  }

  function resize() {
    if (!renderer || failed) return;
    const rect = canvas.getBoundingClientRect();
    width = rect.width;
    height = rect.height;
    if (!width || !height) return;
    camera.aspect = width / height;
    camera.position.z = width < 500 ? 8.7 : 8.15;
    camera.updateProjectionMatrix();
    renderer.setSize(width, height, false);
    render();
  }

  function render(time = 0) {
    if (!renderer || failed) return;
    if (!reducedMotion.matches && !pointerDown) {
      const dt = Math.min((time - lastFrame) / 1000 || .016, .05);
      targetRotation += dt * .075;
    }
    if (planet) {
      planet.rotation.y += (targetRotation - planet.rotation.y) * .055;
      if (!reducedMotion.matches) {
        markerEntries.forEach(({ pulse, index }) => {
          const wave = (time / 1100 + index * .19) % 1;
          pulse.scale.setScalar(.82 + wave * .8);
          pulse.material.opacity = .32 * (1 - wave);
        });
      } else {
        markerEntries.forEach(({ pulse }) => { pulse.scale.setScalar(1); pulse.material.opacity = .2; });
      }
      arcEntries.forEach(({ bead, from, to, phase }) => {
        const t = reducedMotion.matches ? .48 : (time / 4400 + phase) % 1;
        const point = from.clone().lerp(to, t).normalize();
        point.multiplyScalar(2.49 + Math.sin(Math.PI * t) * .24);
        bead.position.copy(point);
      });
    }
    renderer.render(scene, camera);
  }

  function draw(time) {
    if (!renderer || failed) return;
    render(time);
    lastFrame = time;
    if (!reducedMotion.matches) raf = requestAnimationFrame(draw);
  }

  function restartAnimation() {
    cancelAnimationFrame(raf);
    lastFrame = 0;
    if (renderer && !failed) draw(performance.now());
  }

  canvas.addEventListener("pointerdown", (event) => {
    pointerDown = true;
    lastPointerX = event.clientX;
    canvas.setPointerCapture(event.pointerId);
  });
  canvas.addEventListener("pointermove", (event) => {
    if (!pointerDown) return;
    targetRotation += (event.clientX - lastPointerX) / Math.max(width, 1) * 2.2;
    lastPointerX = event.clientX;
    if (reducedMotion.matches) render(performance.now());
  });
  const releasePointer = () => { pointerDown = false; };
  canvas.addEventListener("pointerup", releasePointer);
  canvas.addEventListener("pointercancel", releasePointer);
  canvas.addEventListener("keydown", (event) => {
    if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
    event.preventDefault();
    targetRotation += event.key === "ArrowLeft" ? -.16 : .16;
    if (reducedMotion.matches) render(performance.now());
  });
  window.addEventListener("resize", resize, { passive: true });
  reducedMotion.addEventListener?.("change", restartAnimation);

  import("https://cdn.jsdelivr.net/npm/three@0.170.0/build/three.module.js")
    .then(initGlobe)
    .catch(showFallback);

  const observer = new IntersectionObserver((entries) => {
    entries.forEach((entry) => {
      if (entry.isIntersecting) entry.target.classList.add("is-visible");
    });
  }, { threshold: .12 });
  document.querySelectorAll(".reveal").forEach((item) => observer.observe(item));
})();
