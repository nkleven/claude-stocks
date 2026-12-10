import { expect, test } from "@playwright/test";

test("fresh paper setup, approved cycle, explained journal and safe operator controls", async ({ page, context }) => {
  const errors: string[] = [];
  page.on("pageerror", (error) => { errors.push(error.message); console.error("Browser runtime:", error.message); });
  page.on("console", (message) => { if (message.type() === "error") { errors.push(message.text()); console.error("Browser console:", message.text()); } });
  await page.clock.setFixedTime(new Date("2024-07-10T15:00:00Z"));
  await page.goto("/login");
  await page.getByLabel("Username", { exact: true }).fill("admin");
  await page.getByLabel("Password", { exact: true }).fill("ChangeMe-Admin-1!");
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await expect(page).toHaveURL(/\/setup$/);
  const setupProgress = page.getByRole("progressbar", { name: "Setup checkpoints completed" });
  await expect(setupProgress).toHaveAttribute("aria-valuenow", "0");
  await page.setViewportSize({ width: 320, height: 700 });
  await expect(page.getByRole("heading", { name: "Your password", exact: true })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.getByLabel("Current password", { exact: true }).fill("ChangeMe-Admin-1!");
  await page.getByLabel("New password", { exact: true }).fill("Browser-Fixture-Password-1!");
  await page.getByLabel("Confirm new password").fill("Browser-Fixture-Password-1!");
  await page.getByRole("button", { name: "Choose my password" }).click();
  await expect(setupProgress).toHaveAttribute("aria-valuenow", "1");
  await page.getByRole("button", { name: "Skip optional two-factor sign-in" }).click();
  await expect(setupProgress).toHaveAttribute("aria-valuenow", "2");
  await page.getByLabel("Paper broker").selectOption("simulated");
  await page.getByRole("button", { name: "Review paper connection" }).click();
  const connection = page.getByRole("dialog", { name: "Connect this paper account?" });
  await expect(connection.getByRole("button", { name: "Validate and connect paper account" })).toBeDisabled();
  await connection.getByLabel("Type CONNECT PAPER ACCOUNT").fill("CONNECT PAPER ACCOUNT");
  await connection.getByRole("button", { name: "Validate and connect paper account" }).click();
  await expect(page.getByText(/Paper account equity:/)).toBeVisible();
  await page.reload();
  await expect(page.getByRole("heading", { name: "Market data", exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Continue with configured data sources" }).click();
  await page.getByRole("button", { name: "Skip external notifications" }).click();
  await page.getByRole("radio", { name: /conservative/ }).check();
  await page.getByRole("button", { name: "Review profile changes" }).click();
  await page.getByRole("button", { name: "Apply reviewed profile and continue" }).click();
  await page.getByRole("button", { name: "Review strategy changes" }).click();
  await page.getByRole("button", { name: "Save reviewed strategies and continue" }).click();
  await page.getByRole("button", { name: "Start autopilot", exact: true }).click();
  await expect(page).toHaveURL(/\/$/);
  await expect(page.getByRole("heading", { name: "Autopilot", exact: true })).toBeVisible();
  for (const width of [1280, 320]) {
    await page.setViewportSize({ width, height: 800 });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), `Autopilot ${width}px`).toBe(true);
  }
  await page.setViewportSize({ width: 1280, height: 900 });

  const cycle = () => page.evaluate(async () => {
    const csrf = document.cookie.split("; ").find((cookie) => cookie.startsWith("__Host-ats_csrf="))?.split("=")[1];
    if (!csrf) throw new Error("The browser did not receive a CSRF cookie.");
    const response = await fetch("/api/v1/trading/cycle", {
      method: "POST", headers: { "Content-Type": "application/json", "X-CSRF-Token": decodeURIComponent(csrf) }, body: JSON.stringify({ confirm: true }),
    });
    const body = await response.json();
    if (!response.ok) throw new Error(JSON.stringify(body));
    return body;
  });
  expect((await cycle()).submitted).toBe(1);
  expect((await cycle()).submitted).toBe(0);
  expect(errors).toEqual([]);
  await expect(page.getByRole("link", { name: "Journal", exact: true })).toBeVisible();
  await page.getByRole("link", { name: "Journal", exact: true }).click();
  await page.getByText(/Explain trade #/).first().click();
  await expect(page.getByRole("heading", { name: "3. Every recorded risk check" })).toBeVisible();
  await expect(page.getByText("Deterministic SYNTHETIC browser fixture; not market evidence.", { exact: false })).toBeVisible();
  await expect(page.getByRole("button", { name: "Export this page as CSV" })).toBeEnabled();
  await page.getByRole("link", { name: "Positions", exact: true }).click();
  await expect(page.getByText("AAA", { exact: true }).first()).toBeVisible();
  const positions = await page.evaluate(async () => (await fetch("/api/v1/operator/positions")).json());
  expect(positions.positions).toHaveLength(1);
  expect(positions.positions[0].protection_verified).toBe(true);
  await page.getByRole("link", { name: "Autopilot", exact: true }).click();
  await page.getByLabel("Reason for pausing").fill("Reviewing this synthetic browser session.");
  await page.getByRole("button", { name: "Pause entries", exact: true }).click();
  await expect(page.getByRole("button", { name: "Resume entries", exact: true })).toBeVisible();
  await page.getByLabel("Reason for resuming").fill("Synthetic account review complete.");
  await page.getByRole("button", { name: "Resume entries", exact: true }).click();
  await expect(page.getByRole("button", { name: "Pause entries", exact: true })).toBeVisible();

  await page.goto("/users");
  await page.getByLabel("Username", { exact: true }).fill("paper-observer");
  await page.getByLabel("One-time password").fill("Observer-Fixture-Password-1!");
  await page.getByLabel("Reason for invitation", { exact: true }).fill("Invite an isolated browser-test observer.");
  await page.getByRole("button", { name: "Create user", exact: true }).click();
  await expect(page.getByRole("cell", { name: "paper-observer", exact: true })).toBeVisible();
  await expect(page.getByLabel("One-time password")).toHaveValue("");
  await page.getByLabel("New role for paper-observer").selectOption("trader");
  await page.getByRole("button", { name: "Change paper-observer's role" }).click();
  const role = page.getByRole("dialog", { name: "Change paper-observer's role" });
  await role.getByLabel("Reason").fill("Train the synthetic operator in paper controls.");
  await role.getByLabel("Type CHANGE USER ROLE").fill("CHANGE USER ROLE");
  await role.getByRole("button", { name: "Confirm action" }).click();
  await expect(page.getByRole("cell", { name: "trader", exact: true })).toBeVisible();
  await page.getByText("Unlock paper-observer", { exact: true }).click();
  const unlock = page.locator("details").filter({ has: page.getByText("Unlock paper-observer", { exact: true }) });
  await unlock.getByLabel("Reason for unlocking paper-observer").fill("The synthetic operator confirmed sign-in ownership.");
  await unlock.getByRole("button", { name: "Confirm unlock" }).click();
  await expect(unlock.getByText(/Sign-in lock cleared/)).toBeVisible();
  await page.goto("/strategies");
  await page.getByRole("button", { name: "Review: disable trend following", exact: true }).click();
  await page.getByLabel("Reason", { exact: true }).fill("Temporarily stop new synthetic trend signals.");
  await page.getByRole("button", { name: "Save reviewed strategy setting" }).click();
  await page.getByRole("button", { name: "Review: enable trend following", exact: true }).click();
  await page.getByLabel("Reason", { exact: true }).fill("Human review completed; resume the configured paper strategy.");
  await page.getByRole("button", { name: "Save reviewed strategy setting" }).click();
  await expect(page.getByRole("button", { name: "Review: disable trend following", exact: true })).toBeVisible();

  for (const [path, heading] of [
    ["/regime", "Market regime"], ["/validation", "Paper validation"], ["/health", "System health"],
    ["/reports", "Reports"], ["/users", "Users"], ["/audit", "Audit log"], ["/connections", "Connections"],
    ["/strategies", "Strategy performance"], ["/config", "Paper settings"],
    ["/glossary", "Trading terms, plainly"], ["/help", "When something needs attention"], ["/account", "Account security"],
  ]) {
    await page.goto(path);
    await expect(page.getByRole("heading", { name: new RegExp(`^${heading}`) }).first()).toBeVisible();
    await expect(page.getByText("Loading…", { exact: true })).toHaveCount(0);
    await expect(page.locator("main [role=alert]")).toHaveCount(0);
    if (path === "/regime") await page.evaluate(() => { document.documentElement.style.fontFamily = "'Liberation Sans', sans-serif"; });
    const overflow = await page.evaluate(() => ({
      width: document.documentElement.scrollWidth,
      viewport: window.innerWidth,
      elements: [...document.querySelectorAll("body *")]
        .map((element) => ({ tag: element.tagName, className: element.className, right: element.getBoundingClientRect().right }))
        .filter((element) => element.right > window.innerWidth + 1)
        .slice(0, 15),
    }));
    expect(overflow.width, `${path}: ${JSON.stringify(overflow)}`).toBeLessThanOrEqual(overflow.viewport);
    if (path === "/users" || path === "/config") {
      for (const theme of ["dark", "light"]) {
        await page.getByRole("combobox", { name: "Color theme" }).selectOption(theme);
        for (const width of [1280, 320]) {
          await page.setViewportSize({ width, height: 800 });
          await expect(page.locator("html")).toHaveAttribute("data-theme", theme);
          expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), `${theme} ${width}px ${path}`).toBe(true);
        }
      }
      await page.setViewportSize({ width: 1280, height: 900 });
    }
  }
  await page.setViewportSize({ width: 320, height: 568 });
  await page.getByText("More pages", { exact: true }).click();
  await expect(page.getByRole("link", { name: "System health", exact: true })).toBeVisible();
  expect(await page.evaluate(() => {
    const box = document.querySelector(".nav-menu")!.getBoundingClientRect();
    return box.left >= 0 && box.right <= innerWidth;
  })).toBe(true);
  await page.getByRole("link", { name: "Market regime", exact: true }).click();
  await page.getByLabel("Explain Market regime").click();
  await expect(page.getByText(/A summary of market conditions from price trend/)).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.getByRole("combobox", { name: "Color theme" }).selectOption("dark");
  await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
  await page.getByRole("combobox", { name: "Color theme" }).selectOption("light");
  await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
  await page.getByRole("link", { name: "Risk", exact: true }).click();
  await page.getByLabel("Reason", { exact: true }).fill("Emergency stop in isolated browser verification.");
  await page.getByRole("button", { name: "Activate kill switch" }).click();
  await page.getByRole("button", { name: "Turn kill switch off", exact: true }).click();
  const reset = page.getByRole("dialog", { name: "Turn kill switch off" });
  await expect(reset.getByRole("button", { name: "Confirm action" })).toBeDisabled();
  await reset.getByRole("button", { name: "Cancel" }).click();
  for (const theme of ["dark", "light"]) {
    await page.getByRole("combobox", { name: "Color theme" }).selectOption(theme);
    for (const width of [1280, 320]) {
      await page.setViewportSize({ width, height: 800 });
      await page.getByRole("button", { name: "Turn kill switch off", exact: true }).click();
      await expect(reset).toBeVisible();
      expect(await reset.evaluate((dialog) => {
        const box = dialog.getBoundingClientRect();
        return box.left >= 0 && box.right <= innerWidth;
      }), `${theme} ${width}px dialog`).toBe(true);
      await reset.getByRole("button", { name: "Cancel" }).click();
    }
  }
  const cookies = await context.cookies();
  expect(cookies.find((cookie) => cookie.name === "__Host-ats_session")).toMatchObject({ httpOnly: true, secure: true, sameSite: "Strict" });
  expect(await page.evaluate(() => Object.keys(localStorage))).toEqual(["ats_theme"]);
  expect(await page.evaluate(() => Object.keys(sessionStorage))).toEqual([]);
  expect(errors).toEqual([]);
});
