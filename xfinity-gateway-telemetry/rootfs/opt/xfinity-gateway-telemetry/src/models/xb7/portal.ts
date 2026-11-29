import { load } from "cheerio";
import type { GatewayPortal } from "../portal.js";

export const xb7Portal: GatewayPortal = {
  login: "/check.jst",
  loginPage: "/index.jst",
  landing: "/at_a_glance.jst",
  logout: "/home_loggedout.jst",
  loginFields: { locale: "false" },
  pages: {
    network: "/network_setup.jst",
    hardware: "/hardware.jst",
    lan: "/lan.jst",
    logs: "/troubleshooting_logs.jst",
  },
  logQuery: "/actionHandler/ajax_troubleshooting_logs.jst",
  logPageToken(html) {
    const $ = load(html);
    const tokenPattern = /\bvar\s+token\s*=\s*"([A-Za-z0-9]{1,128})"\s*;/g;
    const tokens = $("script:not([src])").toArray().flatMap((script) =>
      Array.from($(script).text().matchAll(tokenPattern), (match) => match[1]),
    );
    return tokens.length === 1 ? (tokens[0] ?? null) : null;
  },
};
