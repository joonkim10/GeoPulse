(() => {
  "use strict";

  const originalFetch = window.fetch.bind(window);
  const apiConfigPath = "/api/admin/auth/config";
  const callbackPath = "/admin-auth/callback";
  const passwordLoginPath = "/api/admin/auth/password/login";
  const passwordLogoutPath = "/api/admin/auth/password/logout";
  const pageScripts = {
    "/admin": ["/admin-runpod.js", "/admin.js"],
    "/files": ["/files.js"],
    "/logs": ["/logs.js"],
    "/code": ["/code.js"],
    "/runpod-setup": ["/runpod-setup.js"],
  };
  let authClient = null;
  let authMode = "pending";
  let required = true;
  let ready;

  document.documentElement.classList.add("auth-pending");

  function revealDashboard() {
    document.documentElement.classList.remove("auth-pending");
  }

  function showAuthError(message) {
    revealDashboard();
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

  function showPasswordLogin(passwordEnabled) {
    revealDashboard();
    document.body.replaceChildren();

    const panel = document.createElement("main");
    panel.className = "admin-auth-message";
    const card = document.createElement("section");
    card.className = "admin-password-card";

    const eyebrow = document.createElement("div");
    eyebrow.className = "admin-password-eyebrow";
    eyebrow.textContent = "GEOPULSE · ADMIN";
    const title = document.createElement("h1");
    title.textContent = "관리자 로그인";
    const text = document.createElement("p");
    text.textContent = passwordEnabled
      ? "관리자 공용 비밀번호를 입력하세요."
      : "서버에서 관리자 비밀번호 인증을 설정해야 로그인할 수 있습니다.";

    const form = document.createElement("form");
    form.className = "admin-password-form";
    const usernameField = document.createElement("input");
    usernameField.id = "admin-username";
    usernameField.type = "text";
    usernameField.name = "username";
    usernameField.autocomplete = "username";
    usernameField.value = "admin";
    usernameField.hidden = true;
    const label = document.createElement("label");
    label.htmlFor = "admin-shared-password";
    label.textContent = "공용 비밀번호";
    const input = document.createElement("input");
    input.id = "admin-shared-password";
    input.name = "password";
    input.type = "password";
    input.autocomplete = "current-password";
    input.required = true;
    input.maxLength = 512;
    input.disabled = !passwordEnabled;
    const error = document.createElement("p");
    error.className = "admin-password-error";
    error.setAttribute("role", "alert");
    error.hidden = true;
    const button = document.createElement("button");
    button.type = "submit";
    button.textContent = "로그인";
    button.disabled = !passwordEnabled;
    form.append(usernameField, label, input, error, button);

    if (!passwordEnabled) {
      const setup = document.createElement("p");
      setup.className = "admin-password-setup";
      setup.textContent =
        "Replit Secrets에 GEOPULSE_ADMIN_PASSWORD_HASH와 GEOPULSE_ADMIN_PASSWORD_SESSION_SECRET을 설정한 뒤 서버를 다시 시작하세요.";
      card.append(eyebrow, title, text, form, setup);
    } else {
      card.append(eyebrow, title, text, form);
    }
    panel.append(card);
    document.body.append(panel);

    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (!passwordEnabled) return;
      button.disabled = true;
      error.hidden = true;
      error.textContent = "";
      try {
        const response = await originalFetch(passwordLoginPath, {
          method: "POST",
          credentials: "same-origin",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ password: input.value }),
        });
        const result = await response.json().catch(() => ({}));
        if (!response.ok) {
          throw new Error(result.error || "로그인에 실패했습니다.");
        }
        input.value = "";
        window.location.reload();
      } catch (loginError) {
        error.textContent = loginError instanceof Error
          ? loginError.message
          : "로그인에 실패했습니다.";
        error.hidden = false;
        button.disabled = false;
        input.focus();
      }
    });
    if (passwordEnabled) input.focus();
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
      if (authMode === "password") {
        await originalFetch(passwordLogoutPath, {
          method: "POST",
          credentials: "same-origin",
        });
        window.location.replace("/admin");
        return;
      }
      if (authClient) {
        await authClient.logout({
          logoutParams: { returnTo: `${window.location.origin}/` },
        });
      }
    });
    topbar.append(button);
  }

  async function loadPageScripts() {
    const route = window.location.pathname.replace(/\/+$/, "") || "/";
    for (const source of pageScripts[route] || []) {
      await new Promise((resolve, reject) => {
        const script = document.createElement("script");
        script.src = source;
        script.onload = resolve;
        script.onerror = () => reject(new Error("관리자 화면을 불러오지 못했습니다."));
        document.body.append(script);
      });
    }
  }

  async function initializeAuth0(config) {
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
      credentials: "same-origin",
      headers: { Authorization: `Bearer ${token}` },
    });
    if (!session.ok) {
      if (session.status >= 500) {
        document.documentElement.dataset.adminBackend = "offline";
        revealDashboard();
        await loadPageScripts();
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
    authMode = "auth0";
    revealDashboard();
    addLogoutButton();
    await loadPageScripts();
  }

  async function initializePassword(config) {
    if (!config.password_enabled) {
      showPasswordLogin(false);
      return;
    }
    const session = await originalFetch("/api/admin/auth/session", {
      cache: "no-store",
      credentials: "same-origin",
    });
    if (session.ok) {
      authMode = "password";
      revealDashboard();
      addLogoutButton();
      await loadPageScripts();
      return;
    }
    if (session.status >= 500) {
      document.documentElement.dataset.adminBackend = "offline";
      showPasswordLogin(false);
      return;
    }
    showPasswordLogin(true);
  }

  async function initialize() {
    try {
      const response = await originalFetch(apiConfigPath, {
        cache: "no-store",
        credentials: "same-origin",
      });
      if (response.status >= 500) {
        let message = "관리자 인증 서비스를 사용할 수 없습니다.";
        try {
          const body = await response.json();
          message = body.error || message;
        } catch {}
        showAuthError(message);
        return;
      }
      const config = await response.json();
      if (!response.ok) {
        throw new Error(config.error || "관리자 인증 설정을 확인할 수 없습니다.");
      }
      required = Boolean(config.required);
      if (!required) {
        authMode = "none";
        revealDashboard();
        await loadPageScripts();
        return;
      }
      if (config.password_only) {
        await initializePassword(config);
        return;
      }
      if (config.domain && config.client_id) {
        await initializeAuth0(config);
        return;
      }
      showPasswordLogin(false);
    } catch (error) {
      if (error instanceof TypeError) {
        document.documentElement.dataset.adminBackend = "offline";
        authMode = "none";
        revealDashboard();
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
      || url.pathname === passwordLoginPath
      || url.pathname === passwordLogoutPath
    ) {
      return originalFetch(input, init);
    }

    await ready;
    if (!required) return originalFetch(input, init);
    if (authMode === "auth0" && authClient) {
      const token = await authClient.getTokenSilently();
      const headers = new Headers(
        init.headers || (input instanceof Request ? input.headers : undefined),
      );
      headers.set("Authorization", `Bearer ${token}`);
      return originalFetch(input, {
        ...init,
        credentials: "same-origin",
        headers,
      });
    }
    if (authMode !== "password") {
      return new Response(
        JSON.stringify({ error: "Sign in to access the administrator." }),
        {
          status: 401,
          headers: { "Content-Type": "application/json; charset=utf-8" },
        },
      );
    }
    return originalFetch(input, { ...init, credentials: "same-origin" });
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
