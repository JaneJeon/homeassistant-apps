import type { Cheerio } from "cheerio";
import type { AnyNode } from "domhandler";
import type { GroupErrorCode } from "./types.js";

export class ParseFailure extends Error {
  constructor(readonly code: GroupErrorCode) {
    super(code);
  }
}

export function fail(code: GroupErrorCode): never {
  throw new ParseFailure(code);
}

export function text(el: Cheerio<AnyNode>): string {
  return el.text().replace(/\s+/g, " ").trim();
}

export function required(value: string | undefined): string {
  const clean = value?.trim();
  if (!clean) fail("missing_field");
  return clean;
}

export function number(value: string): number {
  const clean = value.trim();
  if (!/^[+-]?(?:\d+(?:\.\d*)?|\.\d+)$/.test(clean)) fail("invalid_value");
  const parsed = Number(clean);
  if (!Number.isFinite(parsed)) fail("invalid_value");
  return parsed;
}

export function counter(value: string): string {
  const clean = value.trim();
  if (!/^\d+$/.test(clean)) fail("invalid_value");
  return clean;
}

export function unitNumber(raw: string, unit: string): number {
  const match = raw.match(
    new RegExp(`^([+-]?(?:\\d+(?:\\.\\d*)?|\\.\\d+))\\s*${unit}$`, "i"),
  );
  if (!match) fail("invalid_value");
  return number(required(match[1]));
}
