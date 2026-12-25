import { expect, test } from "@playwright/test";

const LIVE_URL = process.env.POLYMER_KB_LIVE_URL?.trim().replace(/\/+$/, "");

const WAVE12_FAMILIES = [
  "PPA",
  "PPS",
  "LCP",
  "PEI",
  "ABS",
  "POM",
  "PBT",
  "PA12",
  "PA11",
  "PA46",
  "PA612",
  "PA9T",
  "PA10T",
  "PES",
  "PPSU",
  "PMMA",
  "PTFE",
];

test.describe("live gateway E2E", () => {
  test.skip(
    !LIVE_URL,
    "Set POLYMER_KB_LIVE_URL (e.g. http://127.0.0.1:8013) to run live gateway E2E checks.",
  );

  test("validates health, 34x26 explorer, live catalog, and workbench tab state retention", async ({
    page,
    request,
  }) => {
    const pageErrors: string[] = [];
    const serverErrors: string[] = [];
    page.on("pageerror", (err) => {
      pageErrors.push(err.message);
    });
    page.on("response", (resp) => {
      if (resp.status() >= 500) {
        serverErrors.push(`${resp.status()} ${resp.url()}`);
      }
    });

    // 1. Live gateway health and catalog overview API
    const readyResp = await request.get(`${LIVE_URL}/readyz`);
    expect(readyResp.status()).toBe(200);

    const overviewResp = await request.get(`${LIVE_URL}/api/v1/catalog/overview`);
    expect(overviewResp.status()).toBe(200);
    const overview = (await overviewResp.json()) as {
      polymer_families?: string[];
      property_vocabulary?: Array<{ property_name_std: string }>;
      db_name?: string;
    };
    expect(overview.polymer_families?.length).toBe(34);
    expect(overview.property_vocabulary?.length).toBe(26);
    for (const fam of WAVE12_FAMILIES) {
      expect(overview.polymer_families).toContain(fam);
    }

    await page.goto(`${LIVE_URL}/`, { waitUntil: "networkidle" });
    await expect(page.getByLabel("输入材料问题")).toBeVisible();

    // 2. /explorer exposes all 34 families and 26 standard properties
    await page.goto(`${LIVE_URL}/explorer`, { waitUntil: "networkidle" });
    const familySelect = page.locator("#exp-family-select");
    await expect(familySelect).toBeVisible();
    const familyValues = await familySelect
      .locator("option")
      .evaluateAll((opts) => opts.map((o) => (o as HTMLOptionElement).value).filter(Boolean));
    expect(familyValues.length).toBe(34);
    for (const fam of WAVE12_FAMILIES) {
      expect(familyValues).toContain(fam);
    }

    const propSelect = page.getByLabel("第 1 条标准物性");
    await expect(propSelect.locator("option")).toHaveCount(26);
    await expect(propSelect.locator("optgroup[label='加工性能']")).toHaveCount(1);

    // 3. /catalog loads live documents (embeds PdfUploadPanel) with zero frozen v1 banners
    const catalogDocsResp = page.waitForResponse(
      (resp) => resp.url().includes("/api/v1/catalog/documents") && resp.status() === 200,
    );
    await page.goto(`${LIVE_URL}/catalog`, { waitUntil: "networkidle" });
    await catalogDocsResp;
    await expect(page.getByText(/34\s*材料家族覆盖分布/)).toBeVisible();
    await expect(page.locator(".frozen-v1-banner")).toHaveCount(0);

    // 4. /workbench exposes all 5 sub-tabs, zero frozen v1 banners on write tabs, and retains ModeDTab input
    await page.goto(`${LIVE_URL}/workbench`, { waitUntil: "networkidle" });
    const tabs = page.getByRole("tablist", { name: "实验与审核子模块" }).getByRole("tab");
    await expect(tabs).toHaveCount(5);

    const draftText = "评估 PPA 体系提高玻璃纤维含量对拉伸强度与 HDT 的影响";
    const modeDInput = page.getByLabel("输入实验方案推理问题");
    const emptyProjectsState = page.getByText("当前作用域下暂无实验课题");
    await expect(modeDInput.or(emptyProjectsState)).toBeVisible();

    const hasProjects = await modeDInput.isVisible();
    if (hasProjects) {
      await modeDInput.fill(draftText);
    } else {
      await expect(emptyProjectsState).toBeVisible();
    }

    // Clone Run tab: verify no frozen v1 banner
    await page.getByRole("tab", { name: /批次克隆微调/ }).click();
    await expect(
      page.locator('[aria-label="批次克隆微调表单"], [aria-label="湿实验实测结果回填"]').or(
        page.getByText("暂无可克隆的实验课题"),
      ),
    ).toBeVisible();
    await expect(page.locator(".frozen-v1-banner")).toHaveCount(0);

    // Import tab: verify no frozen v1 banner
    await page.getByRole("tab", { name: "周报与表格导入" }).click();
    await expect(page.getByRole("tab", { name: "周报与表格导入" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    await expect(page.locator(".frozen-v1-banner")).toHaveCount(0);

    // Return to Mode D tab and confirm input state preservation when projects exist
    await page.getByRole("tab", { name: /实验方案助手/ }).click();
    if (hasProjects) {
      await expect(modeDInput).toHaveValue(draftText);
    } else {
      await expect(emptyProjectsState).toBeVisible();
    }

    expect(pageErrors).toEqual([]);
    expect(serverErrors).toEqual([]);
  });
});
