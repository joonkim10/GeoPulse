const RUNPOD_API_BASE_URL = "https://rest.runpod.io/v1";
const RUNPOD_TIMEOUT_MS = 10_000;
const HEALTH_TIMEOUT_MS = 3_000;
const MAX_JSON_BYTES = 1024 * 1024;
const POD_ID_PATTERN = /^[A-Za-z0-9_-]{3,100}$/;

export class RunPodError extends Error {
  constructor(message, status = 502) {
    super(message);
    this.name = "RunPodError";
    this.status = status;
  }
}

function podConfig(env) {
  const apiKey = (env.RUNPOD_API_KEY || "").trim();
  const podId = (env.RUNPOD_POD_ID || "").trim();
  if (!apiKey || !podId) {
    throw new RunPodError(
      "RunPod 관리 설정이 없습니다. Vercel 환경 변수 RUNPOD_API_KEY와 RUNPOD_POD_ID를 확인하세요.",
      503,
    );
  }
  if (
    apiKey.length > 512
    || /\s/.test(apiKey)
    || !POD_ID_PATTERN.test(podId)
  ) {
    throw new RunPodError("RunPod API 설정을 확인할 수 없습니다.", 503);
  }
  return { apiKey, podId };
}

function backendUrl(env) {
  const explicit = (env.RUNPOD_BACKEND_URL || env.GEOPULSE_BACKEND_URL || "").trim();
  if (!explicit) {
    const podId = (env.RUNPOD_POD_ID || "").trim();
    if (!POD_ID_PATTERN.test(podId)) return null;
    const port = Number.parseInt(env.RUNPOD_BACKEND_PORT || "8000", 10);
    if (!Number.isInteger(port) || port < 1 || port > 65535) return null;
    return new URL(`https://${podId}-${port}.proxy.runpod.net`);
  }
  let parsed;
  try {
    parsed = new URL(explicit);
  } catch {
    return null;
  }
  const localHttp = ["localhost", "127.0.0.1", "[::1]"].includes(parsed.hostname);
  if (
    !["https:", ...(localHttp ? ["http:"] : [])].includes(parsed.protocol)
    || parsed.username
    || parsed.password
    || parsed.search
    || parsed.hash
  ) {
    return null;
  }
  return parsed;
}

function connectionConfig(env) {
  const apiKeyConfigured = Boolean((env.RUNPOD_API_KEY || "").trim());
  const podIdConfigured = POD_ID_PATTERN.test((env.RUNPOD_POD_ID || "").trim());
  const explicit = (env.RUNPOD_BACKEND_URL || env.GEOPULSE_BACKEND_URL || "").trim();
  let backendRoute = "unavailable";
  let backendPort = null;
  if (explicit) {
    backendRoute = "custom";
  } else if (backendUrl(env)) {
    backendRoute = "runpod_proxy";
    backendPort = Number.parseInt(env.RUNPOD_BACKEND_PORT || "8000", 10);
  }
  return {
    configured: apiKeyConfigured && podIdConfigured,
    api_key_configured: apiKeyConfigured,
    pod_id_configured: podIdConfigured,
    backend_route: backendRoute,
    backend_port: backendPort,
    auth_configured: true,
  };
}

async function readJsonLimited(response, maxBytes = MAX_JSON_BYTES) {
  const declaredLength = Number(response.headers.get("content-length") || 0);
  if (declaredLength > maxBytes) {
    throw new RunPodError("RunPod 응답이 허용 크기를 초과했습니다.", 502);
  }
  if (!response.body) return {};
  const reader = response.body.getReader();
  const chunks = [];
  let total = 0;
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      total += value.byteLength;
      if (total > maxBytes) {
        await reader.cancel();
        throw new RunPodError("RunPod 응답이 허용 크기를 초과했습니다.", 502);
      }
      chunks.push(Buffer.from(value));
    }
  } finally {
    reader.releaseLock();
  }
  try {
    return JSON.parse(Buffer.concat(chunks).toString("utf8"));
  } catch {
    throw new RunPodError("RunPod 응답 형식을 확인할 수 없습니다.", 502);
  }
}

function mapRunPodError(status, bodyText = "") {
  const normalized = bodyText.toLowerCase();
  if ([401, 403].includes(status)) {
    return new RunPodError("RunPod API 인증에 실패했습니다. Vercel 환경 설정을 확인하세요.", 502);
  }
  if (status === 404) {
    return new RunPodError("RunPod Pod를 찾을 수 없습니다. RUNPOD_POD_ID를 확인하세요.", 404);
  }
  if ([409, 422].includes(status) || [
    "no instances available",
    "insufficient capacity",
    "gpu unavailable",
    "gpu capacity",
  ].some((phrase) => normalized.includes(phrase))) {
    return new RunPodError(
      "RunPod에서 요청한 Pod 또는 GPU를 사용할 수 없습니다. GPU 용량과 Pod 상태를 확인하세요.",
      409,
    );
  }
  if (status === 429) {
    return new RunPodError("RunPod API 요청 한도에 도달했습니다. 잠시 후 다시 시도하세요.", 503);
  }
  if (status >= 500) {
    return new RunPodError("RunPod 서비스에서 오류가 발생했습니다. 잠시 후 다시 시도하세요.", 503);
  }
  return new RunPodError("RunPod 요청이 거부되었습니다. Pod 설정을 확인하세요.", 502);
}

async function requestRunPod(action, { method = "GET", env, fetchImpl }) {
  const { apiKey, podId } = podConfig(env);
  const actionPath = action ? `/${action}` : "";
  let response;
  try {
    response = await fetchImpl(
      `${RUNPOD_API_BASE_URL}/pods/${encodeURIComponent(podId)}${actionPath}`,
      {
        method,
        headers: {
          Accept: "application/json",
          Authorization: `Bearer ${apiKey}`,
          ...(method === "POST" ? { "Content-Type": "application/json" } : {}),
        },
        ...(method === "POST" ? { body: "{}" } : {}),
        signal: AbortSignal.timeout(RUNPOD_TIMEOUT_MS),
        redirect: "error",
      },
    );
  } catch {
    throw new RunPodError("RunPod API에 연결할 수 없거나 응답 시간이 초과되었습니다.", 504);
  }
  if (!response.ok) {
    let providerText = "";
    try {
      providerText = (await response.text()).slice(0, 8192);
    } catch {}
    throw mapRunPodError(response.status, providerText);
  }
  if (response.status === 204) return {};
  return readJsonLimited(response);
}

function cleanText(value, limit = 160) {
  if (typeof value !== "string") return null;
  const cleaned = value.trim();
  return cleaned ? cleaned.slice(0, limit) : null;
}

function normalizePod(payload, podId) {
  const pod = payload && typeof payload.pod === "object" ? payload.pod : payload;
  if (!pod || typeof pod !== "object" || Array.isArray(pod)) {
    throw new RunPodError("RunPod 응답 형식을 확인할 수 없습니다.", 502);
  }
  const runtime = pod.runtime && typeof pod.runtime === "object" ? pod.runtime : {};
  const machine = pod.machine && typeof pod.machine === "object" ? pod.machine : {};
  let state = cleanText(
    pod.desiredStatus || pod.status || pod.desired_status || "UNKNOWN",
    40,
  )?.toUpperCase() || "UNKNOWN";
  if (Object.keys(runtime).length && !["EXITED", "STOPPED", "TERMINATED"].includes(state)) {
    state = "RUNNING";
  }
  const gpuNames = [];
  if (Array.isArray(runtime.gpus)) {
    for (const gpu of runtime.gpus) {
      if (!gpu || typeof gpu !== "object") continue;
      const name = cleanText(
        gpu.gpuType || gpu.name || gpu.gpu_type || gpu.productName || gpu.gpuTypeId,
      );
      if (name && !gpuNames.includes(name)) gpuNames.push(name);
    }
  }
  const fallbackGpu = cleanText(
    pod.gpuType || pod.gpuTypeId || machine.gpuType || machine.gpuTypeId,
  );
  if (fallbackGpu && !gpuNames.includes(fallbackGpu)) gpuNames.push(fallbackGpu);
  if (Array.isArray(pod.gpuTypeIds)) {
    for (const gpuType of pod.gpuTypeIds) {
      const name = cleanText(gpuType);
      if (name && !gpuNames.includes(name)) gpuNames.push(name);
    }
  }
  const uptime = runtime.uptimeInSeconds;
  const gpuCount = pod.gpuCount;
  return {
    id: cleanText(pod.id, 100) || podId,
    name: cleanText(pod.name),
    state,
    desired_status: cleanText(pod.desiredStatus || pod.desired_status, 40),
    gpu_names: gpuNames,
    gpu_count: Number.isInteger(gpuCount) && gpuCount >= 0 ? gpuCount : 0,
    uptime_seconds: Number.isInteger(uptime) && uptime >= 0 ? uptime : null,
    last_status_change: cleanText(pod.lastStatusChange || pod.last_status_change, 80),
  };
}

async function probeBackend(env, fetchImpl) {
  const base = backendUrl(env);
  if (!base) {
    return { healthy: false, status: "not_configured" };
  }
  const prefix = base.pathname.replace(/\/+$/, "");
  const healthUrl = new URL(`${prefix}/healthz`, base.origin);
  let response;
  try {
    response = await fetchImpl(healthUrl, {
      headers: { Accept: "application/json" },
      signal: AbortSignal.timeout(HEALTH_TIMEOUT_MS),
      redirect: "error",
    });
  } catch {
    return { healthy: false, status: "unavailable" };
  }
  if (response.status !== 200) {
    try { await response.body?.cancel(); } catch {}
    return { healthy: false, status: "unavailable" };
  }
  let payload;
  try {
    payload = await readJsonLimited(response);
  } catch {
    return { healthy: false, status: "not_ready" };
  }
  if (payload.status === "ok" && payload.service === "geopulse-backend") {
    return { healthy: true, status: "healthy" };
  }
  return { healthy: false, status: "not_ready" };
}

async function getPipelineActive(env, { token, backendAssertion }, fetchImpl) {
  const base = backendUrl(env);
  if (!base || (!token && !backendAssertion)) return null;
  const prefix = base.pathname.replace(/\/+$/, "");
  const stateUrl = new URL(`${prefix}/api/admin/state`, base.origin);
  const headers = { Accept: "application/json" };
  if (token) headers.Authorization = `Bearer ${token}`;
  if (backendAssertion) headers["X-GeoPulse-Admin-Session"] = backendAssertion;
  let response;
  try {
    response = await fetchImpl(stateUrl, {
      headers,
      signal: AbortSignal.timeout(5000),
      redirect: "error",
    });
  } catch {
    return null;
  }
  if (!response.ok) {
    try { await response.body?.cancel(); } catch {}
    return null;
  }
  try {
    const payload = await readJsonLimited(response);
    const status = payload?.run?.status;
    return typeof status === "string"
      ? ["starting", "running", "stopping"].includes(status.toLowerCase())
      : null;
  } catch {
    return null;
  }
}

export function getRunPodConnectionConfig(env = process.env) {
  return connectionConfig(env);
}

export async function getRunPodControlStatus({
  env = process.env,
  fetchImpl = fetch,
  token = null,
  backendAssertion = null,
} = {}) {
  const configured = Boolean(
    (env.RUNPOD_API_KEY || "").trim()
    && POD_ID_PATTERN.test((env.RUNPOD_POD_ID || "").trim()),
  );
  let pod = null;
  let apiStatus = "not_configured";
  let error = null;
  if (configured) {
    try {
      const payload = await requestRunPod("", { env, fetchImpl });
      pod = normalizePod(payload, env.RUNPOD_POD_ID.trim());
      apiStatus = "connected";
    } catch (exception) {
      apiStatus = "error";
      error = exception instanceof RunPodError
        ? exception.message
        : "RunPod API에 연결할 수 없습니다.";
    }
  }

  const base = backendUrl(env);
  const backend = pod && ["STOPPED", "EXITED", "TERMINATED"].includes(pod.state)
    ? { healthy: false, status: "pod_stopped" }
    : await probeBackend(env, fetchImpl);
  const pipelineActive = backend.healthy
    ? await getPipelineActive(env, { token, backendAssertion }, fetchImpl)
    : null;
  return {
    configured,
    api_status: apiStatus,
    pod,
    backend,
    pipeline_active: pipelineActive,
    error,
  };
}

export async function performRunPodAction(action, {
  env = process.env,
  fetchImpl = fetch,
} = {}) {
  if (!["start", "stop", "restart"].includes(action)) {
    throw new RunPodError("지원하지 않는 Pod 동작입니다.", 404);
  }
  const { podId } = podConfig(env);
  const payload = await requestRunPod(action, {
    method: "POST",
    env,
    fetchImpl,
  });
  const pod = Object.keys(payload).length
    ? normalizePod(payload, podId)
    : {
      id: podId,
      state: "REQUESTED",
      name: null,
      gpu_names: [],
      gpu_count: 0,
      uptime_seconds: null,
      desired_status: null,
      last_status_change: null,
    };
  return { action, pod };
}
