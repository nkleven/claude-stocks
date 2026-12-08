import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { ConfirmAction } from "./ConfirmAction";

beforeEach(() => {
  Object.defineProperty(HTMLDialogElement.prototype, "showModal", { configurable: true, value() { this.open = true; } });
  Object.defineProperty(HTMLDialogElement.prototype, "close", { configurable: true, value() { this.open = false; } });
});
afterEach(cleanup);
it("requires the exact typed phrase and a reason; a failed action remains visible", async () => {
  const confirm = vi.fn().mockRejectedValueOnce(new Error("Reconciliation is not clean.")).mockResolvedValueOnce(undefined);
  render(<ConfirmAction label="Reset the halt" phrase="RESUME TRADING" onConfirm={confirm}><p>Other checks still apply.</p></ConfirmAction>);
  fireEvent.click(screen.getByRole("button", { name: "Reset the halt" }));
  const dialog = screen.getByRole("dialog"), action = within(dialog).getByRole("button", { name: "Confirm action" });
  fireEvent.change(within(dialog).getByLabelText("Reason"), { target: { value: "Reviewed the paper account." } });
  fireEvent.change(within(dialog).getByLabelText("Type RESUME TRADING"), { target: { value: "resume trading" } });
  expect(action).toHaveProperty("disabled", true);
  fireEvent.change(within(dialog).getByLabelText("Type RESUME TRADING"), { target: { value: "RESUME TRADING" } });
  fireEvent.click(action);
  expect((await screen.findByRole("alert")).textContent).toContain("Reconciliation is not clean");
  expect(dialog).toHaveProperty("open", true);
  fireEvent.click(action);
  await waitFor(() => expect(dialog).toHaveProperty("open", false));
  expect(confirm).toHaveBeenLastCalledWith("Reviewed the paper account.");
});
