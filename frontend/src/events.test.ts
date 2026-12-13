import { afterEach, expect, it, vi } from "vitest";
import { QueryClient } from "@tanstack/react-query";
import { liveBatch } from "./events";

afterEach(() => { vi.useRealTimers(); });

it("fasst wiederholte Ereignisse auch bei dauerhaftem Datenstrom zusammen", () => {
  vi.useFakeTimers();
  const client = new QueryClient();
  const refresh = vi.spyOn(client, "invalidateQueries");
  const batch = liveBatch(client);
  for (let i = 0; i < 6; i++) {
    batch.add(["series", i]);
    batch.add(["series"]);
    batch.add(["queue"]);
    vi.advanceTimersByTime(100);
  }
  expect(refresh.mock.calls.map(([filter]) => filter?.queryKey)).toEqual([
    ["series"], ["queue"], ["series"], ["queue"],
  ]);
});

it("aktualisiert nach einer Unterbrechung einmal und verwirft vorgemerkte Abfragen", () => {
  vi.useFakeTimers();
  const client = new QueryClient();
  const refresh = vi.spyOn(client, "invalidateQueries");
  const batch = liveBatch(client);
  batch.open();
  expect(refresh).not.toHaveBeenCalled();
  batch.add(["movies"]);
  batch.disconnect();
  batch.open();
  batch.open();
  batch.add(["queue"]);
  batch.reset();
  vi.runAllTimers();
  expect(refresh.mock.calls).toEqual([[]]);
});
