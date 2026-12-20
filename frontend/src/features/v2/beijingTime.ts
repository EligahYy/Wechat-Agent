const BEIJING_DAY_FMT = new Intl.DateTimeFormat("en-US", {
  timeZone: "Asia/Shanghai",
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
});

const BEIJING_SHORT_FMT = new Intl.DateTimeFormat("en-US", {
  timeZone: "Asia/Shanghai",
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  hour12: false,
});

function formatBeijingDayParts(date: Date): string {
  const parts = BEIJING_DAY_FMT.formatToParts(date);
  const pick = (type: Intl.DateTimeFormatPartTypes) =>
    parts.find((part) => part.type === type)?.value ?? "";
  return `${pick("year")}-${pick("month")}-${pick("day")}`;
}

export function beijingDateFromIso(iso: string | null | undefined): string | null {
  if (!iso) return null;
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return null;
  return formatBeijingDayParts(parsed);
}

export function beijingOffsetDate(days: number, baseNow: Date = new Date()): string {
  const todayStr = formatBeijingDayParts(baseNow);
  const [y, m, d] = todayStr.split("-").map(Number);
  const utc = new Date(Date.UTC(y, m - 1, d + days));
  return utc.toISOString().slice(0, 10);
}

export function formatBeijingShortTime(iso: string | null | undefined): string {
  if (!iso) return "";
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return iso.slice(0, 16);
  const parts = BEIJING_SHORT_FMT.formatToParts(parsed);
  const pick = (type: Intl.DateTimeFormatPartTypes) =>
    parts.find((part) => part.type === type)?.value ?? "";
  const rawHour = pick("hour");
  const hour = rawHour === "24" ? "00" : rawHour;
  return `${pick("month")}-${pick("day")} ${hour}:${pick("minute")}`;
}

export function beijingTodayIso(): string {
  return beijingOffsetDate(0);
}
