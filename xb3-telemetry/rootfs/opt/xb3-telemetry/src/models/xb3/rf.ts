import type { CheerioAPI } from "cheerio";
import { counter, fail, number } from "../../parsing.js";
import type { Channel, CodewordSlot } from "../../types.js";
import {
  cell,
  channelNumber,
  channelRow,
  channelRows,
} from "../channel-table.js";

export function parseXb3Channels(
  $: CheerioAPI,
  selector: string,
  slots: number,
  downstream: boolean,
): Channel[] {
  const rows = channelRows($, $(selector), slots);
  const indexes = channelRow(rows, "Index", slots);
  const locks = channelRow(rows, "Lock Status", slots);
  const frequencies = channelRow(rows, "Frequency", slots);
  const powers = channelRow(rows, "Power Level", slots);
  const modulations = channelRow(rows, "Modulation", slots);
  const snrs = downstream ? channelRow(rows, "SNR", slots) : null;

  return Array.from({ length: slots }, (_, i) => {
    const slot = number(cell(indexes, i));
    if (slot !== i + 1) fail("invalid_schema");
    const lock = cell(locks, i);
    if (lock !== "Locked" && lock !== "Not Locked") fail("invalid_value");
    const locked = lock === "Locked";
    const modulation = cell(modulations, i) || null;
    if (locked && !modulation) fail("missing_field");
    const channel: Channel = {
      slot,
      locked,
      frequencyMHz: channelNumber(cell(frequencies, i), "MHz", locked),
      snrDb: snrs ? channelNumber(cell(snrs, i), "dB", locked) : null,
      powerDbmv: channelNumber(cell(powers, i), "dBmV", locked),
      modulation,
    };
    return channel;
  });
}

export function parseXb3Codewords($: CheerioAPI): CodewordSlot[] {
  const rows = channelRows($, $(".module.div_code table.data"), 32);
  const unerrored = channelRow(rows, "Unerrored Codewords", 32);
  const correctable = channelRow(rows, "Correctable Codewords", 32);
  const uncorrectable = channelRow(rows, "Uncorrectable Codewords", 32);
  return Array.from({ length: 32 }, (_, i) => ({
    slot: i + 1,
    unerrored: counter(cell(unerrored, i)),
    correctable: counter(cell(correctable, i)),
    uncorrectable: counter(cell(uncorrectable, i)),
  }));
}
