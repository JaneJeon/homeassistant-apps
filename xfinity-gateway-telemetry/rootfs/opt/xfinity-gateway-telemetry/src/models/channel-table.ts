import type { Cheerio, CheerioAPI } from "cheerio";
import type { AnyNode } from "domhandler";
import { fail, text, unitNumber } from "../parsing.js";

export type ChannelRows = Map<string, string[]>;

export function channelRows(
  $: CheerioAPI,
  tables: Cheerio<AnyNode>,
  count?: number,
): ChannelRows {
  if (tables.length === 0) fail("missing_section");
  if (tables.length !== 1) fail("invalid_schema");
  const rows: ChannelRows = new Map();
  tables.find("tbody tr").each((_, row) => {
    const cells = $(row).children("th,td");
    if (cells.length < 2) fail("invalid_schema");
    const label = text(cells.first());
    if (!label || rows.has(label)) fail("invalid_schema");
    const values = cells
      .slice(1)
      .toArray()
      .map((cell) => text($(cell)));
    count ??= values.length;
    if (values.length !== count) fail("invalid_schema");
    rows.set(label, values);
  });
  return rows;
}

export function channelRow(
  rows: ChannelRows,
  label: string,
  count: number,
): string[] {
  const values = rows.get(label);
  if (!values) fail("invalid_schema");
  if (values.length !== count) fail("invalid_schema");
  return values;
}

export function cell(values: string[], index: number): string {
  const value = values[index];
  if (value === undefined) fail("invalid_schema");
  return value;
}

export function channelNumber(
  raw: string,
  unit: string,
  locked: boolean,
): number | null {
  if (!raw.trim()) {
    if (locked) fail("missing_field");
    return null;
  }
  const value = unitNumber(raw, unit);
  if (unit === "MHz" && value <= 0) fail("nonpositive_value");
  return value;
}
