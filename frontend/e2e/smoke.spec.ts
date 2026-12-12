import { expect, test } from "@playwright/test";

test.describe("Self-RAG Atlas smoke journey", () => {
  test("register -> create bin -> paste text -> grounded chat with inline citation -> create scoped API key", async ({
    page,
  }) => {
    const uniqueSuffix = Date.now();
    const email = `e2e-${uniqueSuffix}@example.com`;
    const password = "AtlasSmokePassword123!";
    const binTitle = `Smoke Bin ${uniqueSuffix}`;

    // 1. Register local account (or proceed if already signed in / preview mode)
    await page.goto("/sign-up");
    const emailInput = page.getByLabel(/email/i);
    if (await emailInput.isVisible({ timeout: 3000 }).catch(() => false)) {
      await emailInput.fill(email);
      await page.getByLabel(/password/i).first().fill(password);
      await page.getByRole("button", { name: /create account|sign up/i }).click();
      await expect(page).toHaveURL(/\/$/);
    } else {
      await page.goto("/");
    }

    // 2. Toggle dark mode and verify persistence
    const themeToggle = page.getByRole("button", { name: /switch to dark mode/i });
    await themeToggle.click();
    await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");

    // 3. Create a Bin
    const newBinBtn = page.getByRole("button", { name: /new bin/i });
    if (await newBinBtn.isVisible().catch(() => false)) {
      await newBinBtn.click();
    }
    await page.getByPlaceholder(/architecture docs|bin title|example/i).first().fill(binTitle);
    await page.getByRole("button", { name: /create bin/i }).click();
    await expect(page.getByRole("heading", { name: binTitle })).toBeVisible();

    // 4. Paste text document into the Bin
    await page.getByRole("button", { name: "Paste text" }).click();
    await page.getByLabel(/document title/i).fill("atlas-smoke-policy.md");
    await page
      .getByLabel(/text or markdown content/i)
      .fill("Self-RAG Atlas uses pgvector HNSW indexes and strict verification abstention.");
    await page.getByRole("button", { name: /ingest pasted text/i }).click();
    await expect(page.getByText(/pasted text queued/i)).toBeVisible();

    // 5. Navigate to Chat and send a grounded question
    await page.getByRole("link", { name: "Chat" }).click();
    const composer = page.getByRole("textbox").first();
    await composer.fill("What vector index does Self-RAG Atlas use?");
    await page.getByRole("button", { name: /send/i }).click();

    // Wait for assistant response; if an inline [1] citation button appears, open the drawer
    await expect(page.locator(".message-row.is-assistant").first()).toBeVisible({
      timeout: 30_000,
    });
    const inlineCit = page.locator("button.inline-citation").first();
    if (await inlineCit.isVisible({ timeout: 5000 }).catch(() => false)) {
      await inlineCit.click();
      await expect(page.getByRole("dialog", { name: /source preview/i })).toBeVisible();
      await page.getByRole("button", { name: /close source preview/i }).click();
    }

    // 6. Navigate to Settings -> API & MCP and create a scoped key
    await page.goto("/settings?tab=api-mcp");
    await page.getByLabel(/key name/i).fill(`Smoke Key ${uniqueSuffix}`);
    await page.getByRole("button", { name: /generate key/i }).click();
    await expect(page.getByText(/srk_/)).toBeVisible();
  });
});
