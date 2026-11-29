import type { Cheerio, CheerioAPI } from "cheerio";
import type { AnyNode } from "domhandler";
import { counter, fail, number, required, text } from "../../parsing.js";
import type { Channel, CodewordSlot } from "../../types.js";
import {
  cell,
  channelNumber,
  channelRow,
  channelRows,
  type ChannelRows,
} from "../channel-table.js";

export function xb7Table($: CheerioAPI, title: string): Cheerio<AnyNode> {
  return $(".module table.data").filter(
    (_, table) => text($(table).find("thead th, thead td").first()) === title,
  );
}

export function hasChannelIdRow(
  $: CheerioAPI,
  table: Cheerio<AnyNode>,
): boolean {
  return table
    .find("tbody tr")
    .toArray()
    .some((row) => text($(row).children("th,td").first()) === "Channel ID");
}

function xb7ChannelIds(rows: ChannelRows): number[] {
  const ids = rows.get("Channel ID");
  if (!ids) fail("invalid_schema");
  return ids.map((id) => {
    if (!/^\d+$/.test(id)) fail("invalid_value");
    const parsed = number(id);
    if (parsed > 255) fail("invalid_value");
    return parsed;
  });
}

function xb7Level(
  raw: string,
  unit: "dB" | "dBmV",
  locked: boolean,
): number | null {
  if (!raw || /^N\/?A$/i.test(raw)) {
    if (locked) fail("missing_field");
    return null;
  }
  return /[A-Za-z]/.test(raw) ? channelNumber(raw, unit, locked) : number(raw);
}

function xb7Frequency(
  raw: string,
  modulation: string | null,
  locked: boolean,
): number | null {
  if (!raw || /^N\/?A$/i.test(raw)) {
    if (locked) fail("missing_field");
    return null;
  }
  if (/MHz$/i.test(raw)) return channelNumber(raw, "MHz", locked);
  const range = raw.match(/^(\d+)\s*-\s*(\d+)$/);
  if (range && modulation?.toUpperCase() === "OFDMA") {
    const low = number(required(range[1]));
    const high = number(required(range[2]));
    if (low <= 0 || high <= low) fail("invalid_value");
    // OFDMA reports a band, while the existing frequency metric holds one frequency.
    return null;
  }
  const hz = number(raw);
  if (hz <= 0) fail("nonpositive_value");
  return hz / 1e6;
}

export function parseXb7Channels(
  $: CheerioAPI,
  tables: Cheerio<AnyNode>,
  downstream: boolean,
): Channel[] {
  const rows = channelRows($, tables);
  const ids = xb7ChannelIds(rows);
  const locks = channelRow(rows, "Lock Status", ids.length);
  const frequencies = channelRow(rows, "Frequency", ids.length);
  const powers = channelRow(rows, "Power Level", ids.length);
  const modulations = channelRow(rows, "Modulation", ids.length);
  const snrs = downstream ? channelRow(rows, "SNR", ids.length) : null;
  const seen = new Set<number>();
  const channels: Channel[] = [];

  for (const [index, slot] of ids.entries()) {
    const lock = cell(locks, index);
    const frequency = cell(frequencies, index);
    const power = cell(powers, index);
    const modulation = cell(modulations, index) || null;
    const snr = snrs ? cell(snrs, index) : "";
    if (slot === 0 && !lock && !frequency && !power && !modulation && !snr)
      continue;
    if (seen.has(slot)) fail("invalid_schema");
    seen.add(slot);
    if (lock !== "Locked" && lock !== "Not Locked") fail("invalid_value");
    const locked = lock === "Locked";
    if (locked && !modulation) fail("missing_field");
    channels.push({
      slot,
      locked,
      frequencyMHz: xb7Frequency(frequency, modulation, locked),
      powerDbmv: xb7Level(power, "dBmV", locked),
      snrDb: snrs ? xb7Level(snr, "dB", locked) : null,
      modulation,
    });
  }
  if (!channels.length) fail("missing_field");
  return channels;
}

export function parseXb7Codewords(
  $: CheerioAPI,
  tables: Cheerio<AnyNode>,
): CodewordSlot[] {
  const rows = channelRows($, tables);
  const ids = xb7ChannelIds(rows);
  const unerrored = channelRow(rows, "Unerrored Codewords", ids.length);
  const correctable = channelRow(rows, "Correctable Codewords", ids.length);
  const uncorrectable = channelRow(rows, "Uncorrectable Codewords", ids.length);
  const seen = new Set<number>();
  const slots: CodewordSlot[] = [];

  for (const [index, slot] of ids.entries()) {
    const record = {
      slot,
      unerrored: counter(cell(unerrored, index)),
      correctable: counter(cell(correctable, index)),
      uncorrectable: counter(cell(uncorrectable, index)),
    };
    if (
      slot === 0 &&
      record.unerrored === "0" &&
      record.correctable === "0" &&
      record.uncorrectable === "0"
    )
      continue;
    if (seen.has(slot)) fail("invalid_schema");
    seen.add(slot);
    slots.push(record);
  }
  if (!slots.length) fail("missing_field");
  return slots;
}
