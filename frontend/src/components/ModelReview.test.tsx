import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { ModelReview } from "./ModelReview";
import type { Model } from "@/lib/types";
import { post } from "@/lib/api";

vi.mock("@/lib/api", () => ({ post: vi.fn() }));
let status = "production";
let failure: string | undefined;
vi.mock("@/lib/useApi", () => ({
  useApi: () => ({
    data: { id: 8, name: "direction-5d", status, replaces_id: 7, validation_passed: true,
      synthetic_data: true, validation: {}, evaluation: {}, comparisons: [], events: [] },
    loading: false, error: failure, reload: vi.fn(),
  }),
}));
const model = { id: 8, name: "direction-5d", version: 2 } as Model;
beforeEach(() => { status = "production"; failure = undefined; vi.mocked(post).mockReset(); });
afterEach(cleanup);

it("rolls back the reviewed paper champion in one click with its expected identity", async () => {
  vi.mocked(post).mockResolvedValue({});
  render(<ModelReview model={model} editable reload={() => {}} />);
  fireEvent.click(screen.getByRole("button", { name: "Restore previous paper champion" }));
  await waitFor(() => expect(post).toHaveBeenCalledWith(
    "/api/v1/ai/paper/families/direction-5d/rollback",
    expect.objectContaining({ expected_model_id: 8, confirm: true, reason: expect.any(String) }),
  ));
});

it("requires a human reason for approval and uses only paper-specific controls", async () => {
  status = "candidate";
  render(<ModelReview model={model} editable reload={() => {}} />);
  const approve = screen.getByRole("button", { name: "Approve validated challenger" });
  expect(approve.hasAttribute("disabled")).toBe(true);
  fireEvent.change(screen.getByLabelText("Reason for model decision"), { target: { value: "Reviewed the purged results" } });
  fireEvent.click(approve);
  await waitFor(() => expect(post).toHaveBeenCalledWith(
    "/api/v1/ai/paper/models/8/approve",
    { reason: "Reviewed the purged results", confirm: true },
  ));
});

it("never displays controls to a read-only viewer or enables stale errored evidence", () => {
  const { rerender } = render(<ModelReview model={model} editable={false} reload={() => {}} />);
  expect(screen.queryByRole("button")).toBeNull();
  failure = "Evidence unavailable";
  rerender(<ModelReview model={model} editable reload={() => {}} />);
  expect(screen.getByRole("button", { name: "Restore previous paper champion" }).closest("fieldset")?.disabled).toBe(true);
});
