(() => {
  "use strict";

  const originalFetch = window.fetch.bind(window);
  const apiConfigPath = "/api/admin/auth/config";
  const sessionPath = "/api/admin/auth/session";
  const passwordLoginPath = "/api/admin/auth/password/login";
  const passwordLogoutPath = "/api/admin/auth/password/logout";
  const callbackPath = "/admin-auth/callback";
  let authClient = null;
  let required = true;
  let authMode = null;
  let loginConfig = null;
  let ready;

  document.documentElement.classList.add("auth-pending");

  function returnPath() {
    return `${window.location.pathname}${window.location.search}${window.location.hash}`;
  }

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

  function showLogin(message = "") {
    document.documentElement.classList.remove("auth-pending");
    document.body.replaceChildren();
    const panel = document.createElement("main");
    panel.className = "admin-auth-message";
    const card = document.createElement("section");
    card.className = "admin-auth-card";
    const title = document.createElement("h1");
    title.textContent = "관리자 로그인";
    const description = document.createElement("p");
    description.textContent = loginConfig?.auth0_enabled && loginConfig?.password_enabled
      ? "Auth0 또는 관리자 공용 비밀번호로 로그인하세요."
      : loginConfig?.password_enabled
        ? "관리자 공용 비밀번호를 입력하세요."
        : "Auth0 계정으로 관리자 권한을 확인하세요.";
    card.append(title, description);

    if (message) {
      const error = document.createElement("p");
      error.className = "admin-auth-error";
      error.setAttribute("role", "alert");
      error.textContent = message;
      card.append(error);
    }

    if (loginConfig?.auth0_enabled && authClient) {
      const auth0Button = document.createElement("button");
      auth0Button.type = "button";
      auth0Button.className = "admin-auth-primary";
      auth0Button.textContent = "Auth0로 로그인";
      auth0Button.addEventListener("click", async () => {
        auth0Button.disabled = true;
        try {
          await authClient.loginWithRedirect({
            appState: { returnTo: returnPath() },
          });
        } catch {
          auth0Button.disabled = false;
          showLogin("Auth0 로그인을 시작하지 못했습니다.");
        }
      });
      card.append(auth0Button);
    }

    if (loginConfig?.password_enabled) {
      if (loginConfig.auth0_enabled) {
        const divider = document.createElement("div");
        divider.className = "admin-auth-divider";
        divider.textContent = "또는 공용 비밀번호";
        card.append(divider);
      }
      const form = document.createElement("form");
      form.className = "admin-auth-password-form";
      const username = document.createElement("input");
      username.type = "text";
      username.name = "username";
      username.autocomplete = "username";
      username.value = "admin";
      username.hidden = true;
      username.tabIndex = -1;
      username.setAttribute("aria-hidden", "true");
      const label = document.createElement("label");
      label.htmlFor = "admin-shared-password";
      label.textContent = "관리자 비밀번호";
      const input = document.createElement("input");
      input.id = "admin-shared-password";
      input.name = "password";
      input.type = "password";
      input.autocomplete = "current-password";
      input.required = true;
      input.maxLength = 512;
      const submit = document.createElement("button");
      submit.type = "submit";
      submit.className = "admin-auth-primary";
      submit.textContent = "비밀번호로 로그인";
      form.append(username, label, input, submit);
      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        submit.disabled = true;
        try {
          const response = await originalFetch(passwordLoginPath, {
            method: "POST",
            cache: "no-store",
            credentials: "same-origin",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ password: input.value }),
          });
          const result = await response.json().catch(() => ({}));
          if (!response.ok) {
            throw new Error(result.error || "비밀번호 로그인을 완료하지 못했습니다.");
          }
          window.location.reload();
        } catch (error) {
          input.value = "";
          input.focus();
          showLogin(error instanceof Error
            ? error.message
            : "비밀번호 로그인을 완료하지 못했습니다.");
        } finally {
          submit.disabled = false;
        }
      });
      card.append(form);
    }

    const back = document.createElement("a");
    back.href = "/";
    back.textContent = "GeoPulse 메인으로";
    card.append(back);
    panel.append(card);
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
      button.disabled = true;
      try {
        await originalFetch(passwordLogoutPath, {
          method: "POST",
          cache: "no-store",
          credentials: "same-origin",
          headers: { "Content-Type": "application/json" },
          body: "{}",
        });
      } finally {
        if (authClient) {
          await authClient.logout({
            logoutParams: { returnTo: `${window.location.origin}/` },
          });
        } else {
          window.location.replace("/admin");
        }
      }
    });
    topbar.append(button);
  }

  function showAuthenticatedDashboard(method) {
    authMode = method;
    document.documentElement.classList.remove("auth-pending");
    addLogoutButton();
  }

  async function initialize() {
    try {
      const response = await originalFetch(apiConfigPath, {
        cache: "no-store",
        credentials: "same-origin",
      });
      const config = await response.json().catch(() => ({}));
      if (!response.ok) {
        throw new Error(config.error || "관리자 인증 설정을 확인할 수 없습니다.");
      }
      required = Boolean(config.required);
      loginConfig = config;
      if (!required) {
        document.documentElement.classList.remove("auth-pending");
        return;
      }

      if (config.auth0_enabled) {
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
      }

      if (authClient && window.location.pathname === callbackPath) {
        const params = new URLSearchParams(window.location.search);
        if (params.has("error")) {
          showLogin(
            params.get("error_description")
            || "Auth0에서 로그인을 완료하지 못했습니다.",
          );
          return;
        }
        if (params.has("code")) {
          try {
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
          } catch {
            showLogin("Auth0 콜백을 확인하지 못했습니다.");
            return;
          }
        }
      }

      const cookieSession = await originalFetch(sessionPath, {
        cache: "no-store",
        credentials: "same-origin",
      });
      if (cookieSession.ok) {
        const session = await cookieSession.json();
        if (session.auth_method === "password") {
          showAuthenticatedDashboard("password");
          return;
        }
      }

      if (authClient && await authClient.isAuthenticated()) {
        const token = await authClient.getTokenSilently();
        const auth0Session = await originalFetch(sessionPath, {
          cache: "no-store",
          headers: { Authorization: `Bearer ${token}` },
        });
        if (auth0Session.ok) {
          showAuthenticatedDashboard("auth0");
          return;
        }
        const result = await auth0Session.json().catch(() => ({}));
        showLogin(result.error || "이 계정에는 관리자 권한이 없습니다.");
        return;
      }

      showLogin();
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
      || [
        apiConfigPath,
        sessionPath,
        passwordLoginPath,
        passwordLogoutPath,
      ].includes(url.pathname)
    ) {
      return originalFetch(input, init);
    }

    await ready;
    if (!required) return originalFetch(input, init);
    if (authMode === "password") {
      return originalFetch(input, {
        ...init,
        credentials: init.credentials || "same-origin",
      });
    }
    if (!authClient || authMode !== "auth0") {
      return new Response(JSON.stringify({ error: "Sign in to access the administrator." }), {
        status: 401,
        headers: { "Content-Type": "application/json; charset=utf-8" },
      });
    }
    const token = await authClient.getTokenSilently();
    const headers = new Headers(
      init.headers || (input instanceof Request ? input.headers : undefined),
    );
    headers.set("Authorization", `Bearer ${token}`);
    return originalFetch(input, {
      ...init,
      credentials: init.credentials || "same-origin",
      headers,
    });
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
