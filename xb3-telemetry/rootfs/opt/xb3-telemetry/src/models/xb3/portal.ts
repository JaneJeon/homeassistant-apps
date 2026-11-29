import type { GatewayPortal } from "../portal.js";

export const xb3Portal: GatewayPortal = {
  login: "/check.php",
  loginPage: "/index.php",
  landing: "/at_a_glance.php",
  logout: "/home_loggedout.php",
  pages: {
    network: "/network_setup.php",
    hardware: "/hardware.php",
    lan: "/lan.php",
    logs: "/troubleshooting_logs.php",
  },
  logQuery: "/actionHandler/ajax_troubleshooting_logs.php",
};
