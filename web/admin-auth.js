(() => {
  "use strict";

  const originalFetch = window.fetch.bind(window);
  const apiConfigPath = "/api/admin/auth/config";
  const callbackPath = "/admin-auth/callback";
  let authClient = null;
  let required = true;
  let ready;

  document.documentElement.classList.add("auth-pending");

  function showAuthError(message) {
    document.documentElement.classList.remove("auth-pending");
    document.body.replaceChildren();
    const panel = document.createElement("main");
    panel.className = "admin-auth-message";
    const title = document.createElement("h1");
    title.textContent = "관리자 인증이 필요합니다";
    const text = document.createElement("p");
    text.textContent = message;
    const back = document.createElement("a");
    back.href = "/";
    back.textContent = "GeoPulse 메인으로";
    panel.append(title, text, back);
    document.body.append(panel);
  }

  function loadAuthSdk() {
    if (window.auth0) return Promise.resolve();
    return new Promise((resolve, reject) => {
      const script = document.createElement("script");
      script.src = "https://cdn.auth0.com/js/auth0-spa-js/2.3/auth0-spa-js.production.js";
      script.onload = resolve;
      script.onerror = () => reject(new Error("Auth0 로그인 라이브러리를 불러오지 못했습니다."));
      document.head.append(script);
    });
  }

  function addLogoutButton() {
    const topbar = document.querySelector(".topbar-right");
    if (!topbar || topbar.querySelector(".admin-auth-logout")) return;
    const button = document.createElement("button");
    button.type = "button";
    button.className = "admin-auth-logout";
    button.textContent = "로그아웃";
    button.addEventListener("click", async () => {
      await authClient.logout({
        logoutParams: { returnTo: `${window.location.origin}/` },
      });
    });
    topbar.append(button);
  }

  async function initialize() {
    try {
      const response = await originalFetch(apiConfigPath, {
        cache: "no-store",
        credentials: "same-origin",
      });
      if (response.status >= 500) {
        document.documentElement.dataset.adminBackend = "offline";
        document.documentElement.classList.remove("auth-pending");
        return;
      }
      const config = await response.json();
      if (!response.ok) {
        throw new Error(config.error || "관리자 인증 설정을 확인할 수 없습니다.");
      }
      required = Boolean(config.required);
      if (!required) {
        document.documentElement.classList.remove("auth-pending");
        return;
      }

      await loadAuthSdk();
      authClient = await window.auth0.createAuth0Client({
        domain: config.domain,
        clientId: config.client_id,
        cacheLocation: "memory",
        authorizationParams: {
          audience: config.audience,
          scope: config.scope,
          redirect_uri: `${window.location.origin}${config.redirect_uri}`,
        },
      });

      if (window.location.pathname === callbackPath) {
        const params = new URLSearchParams(window.location.search);
        if (params.has("error")) {
          showAuthError(
            params.get("error_description")
            || "Auth0에서 로그인을 완료하지 못했습니다.",
          );
          return;
        }
        if (params.has("code")) {
          const result = await authClient.handleRedirectCallback();
          const returnTo = result.appState && result.appState.returnTo;
          const safePath = typeof returnTo === "string"
            && returnTo.startsWith("/")
            && !returnTo.startsWith("//")
            && !returnTo.includes("\\")
            ? returnTo
            : "/admin";
          window.location.replace(safePath);
          return;
        }
      }

      if (!(await authClient.isAuthenticated())) {
        const returnTo = `${window.location.pathname}${window.location.search}${window.location.hash}`;
        await authClient.loginWithRedirect({ appState: { returnTo } });
        return;
      }

      const token = await authClient.getTokenSilently();
      const session = await originalFetch("/api/admin/auth/session", {
        cache: "no-store",
        headers: { Authorization: `Bearer ${token}` },
      });
      if (!session.ok) {
        if (session.status >= 500) {
          document.documentElement.dataset.adminBackend = "offline";
          document.documentElement.classList.remove("auth-pending");
          return;
        }
        let message = "이 계정에는 관리자 권한이 없습니다.";
        try {
          const body = await session.json();
          message = body.error || message;
        } catch {}
        showAuthError(message);
        return;
      }
      document.documentElement.classList.remove("auth-pending");
      addLogoutButton();
    } catch (error) {
      if (error instanceof TypeError) {
        document.documentElement.dataset.adminBackend = "offline";
        document.documentElement.classList.remove("auth-pending");
        return;
      }
      showAuthError(error instanceof Error ? error.message : "인증을 완료하지 못했습니다.");
    }
  }

  ready = initialize();

  window.fetch = async (input, init = {}) => {
    let url;
    try {
      url = new URL(typeof input === "string" ? input : input.url, window.location.origin);
    } catch {
      return originalFetch(input, init);
    }
    if (
      !required
      || url.origin !== window.location.origin
      || !url.pathname.startsWith("/api/admin/")
      || url.pathname === apiConfigPath
    ) {
      return originalFetch(input, init);
    }

    await ready;
    if (!required) return originalFetch(input, init);
    if (!authClient) return originalFetch(input, init);
    const token = await authClient.getTokenSilently();
    const headers = new Headers(
      init.headers || (input instanceof Request ? input.headers : undefined),
    );
    headers.set("Authorization", `Bearer ${token}`);
    return originalFetch(input, { ...init, headers });
  };

  async function download(url) {
    const response = await window.fetch(url, { cache: "no-store" });
    if (!response.ok) {
      throw new Error(`다운로드에 실패했습니다 (${response.status}).`);
    }
    const blob = await response.blob();
    const disposition = response.headers.get("Content-Disposition") || "";
    const encoded = disposition.match(/filename\*=UTF-8''([^;]+)/i);
    const quoted = disposition.match(/filename="?([^";]+)"?/i);
    const filename = encoded
      ? decodeURIComponent(encoded[1])
      : quoted ? quoted[1] : "geopulse-download";
    const link = document.createElement("a");
    const objectUrl = URL.createObjectURL(blob);
    link.href = objectUrl;
    link.download = filename;
    link.hidden = true;
    document.body.append(link);
    link.click();
    link.remove();
    window.setTimeout(() => URL.revokeObjectURL(objectUrl), 1500);
  }

  document.addEventListener("click", (event) => {
    const target = event.target instanceof Element ? event.target : event.target.parentElement;
    const link = target && target.closest("a[download]");
    if (!link || !link.href) return;
    const url = new URL(link.href, window.location.origin);
    if (url.origin !== window.location.origin || !url.pathname.startsWith("/api/admin/")) return;
    event.preventDefault();
    download(url.pathname + url.search).catch((error) => {
      window.alert(error instanceof Error ? error.message : "다운로드에 실패했습니다.");
    });
  }, true);

  window.GeoPulseAdminAuth = {
    ready: () => ready,
    download,
  };
})();
