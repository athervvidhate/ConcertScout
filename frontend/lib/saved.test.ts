import { expect, it, vi } from "vitest";

import { upcoming } from "./saved";

it("checks the calendar day once per venue zone and refreshes it at midnight", () => {
  const common = { name: "Concert", artists: [], url: "https://tickets.example", date: "2026-12-14" };
  const saved = ["America/New_York", "America/Chicago", "America/Chicago"].map((time_zone, i) => ({
    concert: { ...common, time_zone, id: String(i) },
  }));
  const formatters = vi.spyOn(Intl, "DateTimeFormat");
  try {
    expect(upcoming(saved, new Date("2026-12-15T05:30Z"))).toEqual(saved.slice(1));
    expect(formatters.mock.calls.length).toBeLessThanOrEqual(2);
    expect(upcoming(saved, new Date("2026-12-15T06:00Z"))).toEqual([]);
  } finally {
    formatters.mockRestore();
  }
});
