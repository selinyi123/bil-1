import { afterEach, expect, it, vi } from "vitest";
import { flashActivityRows } from "./motion";

vi.mock("../dom", () => ({ filterResultSummary: null }));
afterEach(() => vi.unstubAllGlobals());

it("flashes only the exact row even for an ID containing selector characters", () => {
  const row = (dynamicId: string) => ({
    dataset: { dynamicId }, classList: { add: vi.fn(), remove: vi.fn() }, querySelector: () => null,
  });
  const target = row('x"][');
  const other = row("22");
  vi.stubGlobal("window", { matchMedia: () => ({ matches: false }), setTimeout: vi.fn() });
  vi.stubGlobal("document", { querySelectorAll: (selector: string) => {
    expect(selector).toBe("[data-dynamic-id]");
    return [target, other];
  } });
  flashActivityRows([target.dataset.dynamicId]);
  expect(target.classList.add).toHaveBeenCalledWith("row-flash");
  expect(other.classList.add).not.toHaveBeenCalled();
});
