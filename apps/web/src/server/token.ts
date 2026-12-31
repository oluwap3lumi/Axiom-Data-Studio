import "server-only";

import { readFileSync } from "node:fs";
import { join } from "node:path";

let cached: string | null = null;

/**
 * The local service token, read server-side only: AXIOM_SERVICE_TOKEN, or the file named by
 * AXIOM_SERVICE_TOKEN_FILE (a secret manager's file, ADR-025), else the token file in
 * AXIOM_HOME (created by the API on first start). Never sent to the browser.
 */
export function serviceToken(): string {
  if (cached) return cached;
  const fromEnv = process.env.AXIOM_SERVICE_TOKEN;
  const fromFile = process.env.AXIOM_SERVICE_TOKEN_FILE;
  if (fromEnv && fromFile) {
    throw new Error("Set AXIOM_SERVICE_TOKEN or AXIOM_SERVICE_TOKEN_FILE, not both");
  }
  if (fromFile) {
    const value = readFileSync(fromFile, "utf8").replace(/\r?\n$/, "");
    if (!value.trim()) throw new Error("AXIOM_SERVICE_TOKEN_FILE is empty");
    cached = value;
    return cached;
  }
  if (fromEnv) {
    cached = fromEnv;
    return cached;
  }
  const home = process.env.AXIOM_HOME;
  if (!home) throw new Error("AXIOM_HOME or AXIOM_SERVICE_TOKEN must be set for the BFF");
  cached = readFileSync(join(home, "secrets", "service_token"), "utf8").trim();
  return cached;
}

export function apiBaseUrl(): string {
  return process.env.AXIOM_API_URL ?? "http://127.0.0.1:8000";
}
