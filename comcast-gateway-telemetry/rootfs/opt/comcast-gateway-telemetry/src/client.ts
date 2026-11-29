import { load } from "cheerio";
import makeFetchCookie from "fetch-cookie";
import type { GatewayPortal } from "./models/portal.js";
import { xb3Portal } from "./models/xb3/portal.js";
import { xb7Portal } from "./models/xb7/portal.js";

export type LogKind = "system" | "event" | "firewall";
export class GatewayError extends Error {
  constructor(
    public readonly code:
      | "auth_failed"
      | "auth_backoff"
      | "http_failed"
      | "timeout"
      | "transport_failed"
      | "response_too_large",
    message = code,
  ) {
    super(message);
  }
}

const gatewayPortals = [xb3Portal, xb7Portal];
type DiagnosticPage = keyof GatewayPortal["pages"];

function isLogin(body: string): boolean {
  if (
    /<title[^>]*>\s*Login\b|<input\b[^>]*(?:name|id)=["']password["']|alert\(\s*["']Please\s+Login\s+First!["']\s*\)/i.test(
      body,
    )
  )
    return true;
  const redirects = body.matchAll(
    /location(?:\.href)?\s*=\s*["'](?:\.\.\/)*\/?([^"'?#]+)(?=["'?#])/gi,
  );
  for (const [, redirect] of redirects) {
    if (
      gatewayPortals.some(
        ({ loginPage }) => loginPage.slice(1) === redirect?.toLowerCase(),
      )
    )
      return true;
  }
  return false;
}

function loginPortal(body: string): GatewayPortal {
  const $ = load(body);
  const forms = $("form").filter(
    (_, form) => $(form).find('input[name="password"]').length > 0,
  );
  if (
    forms.length === 1 &&
    forms.attr("method")?.toLowerCase() === "post" &&
    forms.find('input[name="username"]').length === 1 &&
    forms.find('input[name="password"]').length === 1
  ) {
    const action = forms.attr("action");
    const portal = gatewayPortals.find(
      ({ login }) => action === login || action === login.slice(1),
    );
    if (portal) return portal;
  }
  throw new GatewayError("auth_failed");
}

function authenticatedPage(body: string, portal: GatewayPortal): boolean {
  const $ = load(body);
  return $("a[href]")
    .toArray()
    .some((anchor) => {
      const href = $(anchor).attr("href");
      return href === portal.logout || href === portal.logout.slice(1);
    });
}

/** Deliberately exposes only diagnostic reads and the existing sign-in flow. */
export class GatewayClient {
  private readonly jar = new makeFetchCookie.toughCookie.CookieJar();
  private readonly fetcher: (
    url: string | URL,
    init?: RequestInit,
  ) => Promise<Response>;
  private authenticated = false;
  private portal = xb3Portal;
  private loginFailures = 0;
  private loginAllowedAt = 0;
  readonly origin: string;

  constructor(
    baseUrl: string,
    private readonly username: string,
    private readonly password: string,
    private readonly timeoutMs = 15_000,
    fetcher: typeof fetch = fetch,
  ) {
    const url = new URL(baseUrl);
    if (
      !["http:", "https:"].includes(url.protocol) ||
      url.username ||
      url.password ||
      url.pathname !== "/" ||
      url.search ||
      url.hash
    )
      throw new Error("gateway_url must be an HTTP(S) origin");
    this.origin = url.origin;
    this.fetcher = makeFetchCookie(fetcher, this.jar);
  }

  private async request(
    path: string,
    params?: URLSearchParams,
    timeoutMs = this.timeoutMs,
    parentSignal?: AbortSignal,
  ): Promise<string> {
    const portal = this.portal;
    const allowed = params
      ? [portal.login, portal.logQuery]
      : ["/", ...Object.values(portal.pages)];
    if (!allowed.includes(path)) throw new Error("Endpoint not permitted");
    let url = new URL(path, this.origin);
    const logQuery = path === portal.logQuery;
    const queryLog = logQuery && !!portal.logPageToken;
    if (queryLog && params) url.search = params.toString();
    let method = params && !queryLog ? "POST" : "GET";
    const headers: Record<string, string> = {
      Accept: "text/html,application/json",
      Referer: this.origin + "/",
      "User-Agent": "comcast-gateway-telemetry",
    };
    if (method === "POST")
      headers["Content-Type"] = "application/x-www-form-urlencoded";
    if (logQuery) {
      if (!queryLog) {
        const csrf = (await this.jar.getCookies(this.origin)).find(
          (c) => c.key === "csrfp_token",
        );
        if (!csrf) throw new GatewayError("auth_failed");
        headers.csrfp_token = csrf.value;
      }
      headers["X-Requested-With"] = "XMLHttpRequest";
      headers.Referer = this.origin + portal.pages.logs;
    }
    const signal = AbortSignal.any([
      AbortSignal.timeout(timeoutMs),
      ...(parentSignal ? [parentSignal] : []),
    ]);
    try {
      for (let hop = 0; hop < 5; hop++) {
        const response = await this.fetcher(url, {
          method,
          headers,
          body: method === "POST" ? params : undefined,
          redirect: "manual",
          signal,
        });
        if ([301, 302, 303, 307, 308].includes(response.status)) {
          const location = response.headers.get("location");
          await response.body?.cancel();
          if (!location || url.search) throw new GatewayError("http_failed");
          const next = new URL(location, url);
          const nextMethod = [301, 302, 303].includes(response.status)
            ? "GET"
            : method;
          if (
            next.origin !== this.origin ||
            next.username ||
            next.password ||
            next.search ||
            next.hash
          )
            throw new GatewayError("http_failed");
          const portals = path === "/" ? gatewayPortals : [portal];
          const readAllowed =
            next.pathname === "/" ||
            portals.some(({ loginPage, landing, logout, pages }) =>
              [loginPage, landing, logout, ...Object.values(pages)].includes(
                next.pathname,
              ),
            );
          // Never replay credentials or log queries on a 307/308.
          if (nextMethod === "POST" || !readAllowed)
            throw new GatewayError("http_failed");
          url = next;
          method = nextMethod;
          continue;
        }
        if (!response.ok) {
          await response.body?.cancel();
          throw new GatewayError(
            response.status === 401 || response.status === 403
              ? "auth_failed"
              : "http_failed",
          );
        }
        // Never persist entire authenticated HTML or include it in an error.
        const reader = response.body?.getReader();
        if (!reader) throw new GatewayError("http_failed");
        const chunks: Uint8Array[] = [];
        let bytes = 0;
        while (true) {
          const { done, value } = await reader.read();
          if (done) break;
          bytes += value.byteLength;
          if (bytes > 2 * 1024 * 1024) {
            await reader.cancel();
            throw new GatewayError("response_too_large");
          }
          chunks.push(value);
        }
        return Buffer.concat(chunks).toString("utf8");
      }
      throw new GatewayError("http_failed");
    } catch (error) {
      if (error instanceof GatewayError) throw error;
      throw new GatewayError(signal.aborted ? "timeout" : "transport_failed");
    }
  }

  private async login(signal?: AbortSignal): Promise<void> {
    if (Date.now() < this.loginAllowedAt)
      throw new GatewayError("auth_backoff");
    this.authenticated = false;
    await this.jar.removeAllCookies();
    try {
      const loginPage = await this.request(
        "/",
        undefined,
        this.timeoutMs,
        signal,
      );
      const portal = loginPortal(loginPage);
      this.portal = portal;
      const credentials = new URLSearchParams({
        ...portal.loginFields,
        username: this.username,
        password: this.password,
      });
      const result = await this.request(
        portal.login,
        credentials,
        this.timeoutMs,
        signal,
      );
      if (isLogin(result) || !authenticatedPage(result, portal))
        throw new GatewayError("auth_failed");
      this.authenticated = true;
      this.loginFailures = 0;
      this.loginAllowedAt = 0;
    } catch (error) {
      // Protect the gateway's password lockout and avoid repeatedly submitting
      // credentials while its management backend is unavailable.
      this.loginFailures++;
      this.loginAllowedAt =
        Date.now() +
        Math.min(900_000, 60_000 * 2 ** Math.min(this.loginFailures - 1, 4));
      throw error;
    }
  }

  private async read(
    page: DiagnosticPage,
    signal?: AbortSignal,
  ): Promise<string> {
    if (!this.authenticated) await this.login(signal);
    let result: string;
    try {
      result = await this.request(
        this.portal.pages[page],
        undefined,
        this.timeoutMs,
        signal,
      );
    } catch (error) {
      if (!(error instanceof GatewayError) || error.code !== "auth_failed")
        throw error;
      await this.login(signal);
      return this.afterReauthentication(page, signal);
    }
    if (isLogin(result)) {
      await this.login(signal); // One bounded recovery for recognizable session loss.
      return this.afterReauthentication(page, signal);
    }
    return result;
  }

  private async afterReauthentication(
    page: DiagnosticPage,
    signal?: AbortSignal,
  ): Promise<string> {
    try {
      const result = await this.request(
        this.portal.pages[page],
        undefined,
        this.timeoutMs,
        signal,
      );
      if (isLogin(result)) throw new GatewayError("auth_failed");
      return result;
    } catch (error) {
      if (error instanceof GatewayError && error.code === "auth_failed") {
        this.authenticated = false;
        this.loginAllowedAt = Date.now() + 60_000;
      }
      throw error;
    }
  }

  network(signal?: AbortSignal): Promise<string> {
    return this.read("network", signal);
  }
  hardware(signal?: AbortSignal): Promise<string> {
    return this.read("hardware", signal);
  }
  lan(signal?: AbortSignal): Promise<string> {
    return this.read("lan", signal);
  }

  async logs(
    kind: LogKind,
    timeFrame:
      | "Today"
      | "Yesterday"
      | "Last week"
      | "Last month"
      | "Last 90 days" = "Today",
    timeoutMs = 30_000,
  ): Promise<string> {
    const page = await this.read("logs");
    const params = new URLSearchParams({ mode: kind, timef: timeFrame });
    if (this.portal.logPageToken) {
      const token = this.portal.logPageToken(page);
      if (!token) throw new GatewayError("auth_failed");
      params.set("csrfp_token", token);
    }
    const result = await this.request(
      this.portal.logQuery,
      params,
      timeoutMs,
    );
    // Treat JSON log text as data even if a message happens to quote a login
    // guard. Other malformed payloads remain parse failures, not bad passwords.
    if (!result.trimStart().startsWith("[") && isLogin(result)) {
      this.authenticated = false;
      throw new GatewayError("auth_failed");
    }
    return result;
  }
}
