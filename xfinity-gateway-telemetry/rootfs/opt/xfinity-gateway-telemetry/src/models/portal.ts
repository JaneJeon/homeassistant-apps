export interface GatewayPortal {
  login: string;
  loginPage: string;
  landing: string;
  logout: string;
  loginFields?: Readonly<Record<string, string>>;
  pages: Readonly<{
    network: string;
    hardware: string;
    lan: string;
    logs: string;
  }>;
  logQuery: string;
  logPageToken?: (html: string) => string | null;
}
