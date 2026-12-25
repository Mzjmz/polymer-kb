import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { buildHttpStructuredError } from "../api/client";
import type { GatedPropertyFact } from "../api/types";
import { EvidenceDrawer } from "../components/EvidenceDrawer";
import { ExplorerPage } from "../pages/ExplorerPage";
import { PortalProvider, usePortal } from "../state/PortalContext";
import { buildComparisonXlsxBytes, buildGradeComparisonMatrix } from "../utils/exportCompare";
import { renderSafeMarkdown } from "../utils/safeMarkdown";

function makeFact(overrides: Partial<GatedPropertyFact> = {}): GatedPropertyFact {
  return {
    prop_id: "p_1",
    doc_id: "doc_1",
    doc_revision: "rev_1",
    block_id: "blk_1",
    grade_id: "g_1",
    canonical_grade: "PA66-A",
    polymer_family: "PA66",
    manufacturer: "TestMfr",
    property_category: "mechanical",
    property_name_std: "tensile_strength",
    property_name_raw: "拉伸强度",
    value_role: "typical",
    raw_value_str: "195",
    raw_unit: "MPa",
    value_relation: "exact",
    si_lower: 195,
    si_lower_inclusive: true,
    si_upper: 195,
    si_upper_inclusive: true,
    is_approximate: false,
    si_unit: "MPa",
    enum_value_std: null,
    trust_level: "expert_verified",
    review_status: "approved",
    scope_tag: "public",
    match_certainty: "strict_guaranteed",
    predicate_idx: 0,
    conditions: {
      test_standard_raw: null,
      test_standard_family: null,
      specimen_code: null,
      condition_state: "dry",
      condition_temp_c: null,
      condition_humidity_pct: null,
      condition_load_mpa: null,
      condition_thickness_mm: null,
      condition_frequency_hz: null,
      condition_extra_json: {},
    },
    citation: {
      doc_id: "doc_1",
      block_id: "blk_1",
      evidence_quote: null,
      evidence_page: 2,
      evidence_bbox: null,
      source_row_idx: null,
      source_col_idx: null,
      bound_col_header: null,
      bound_footnote_markers: [],
    },
    ...overrides,
  };
}

function readStoredZipTexts(bytes: Uint8Array): Map<string, string> {
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  const decoder = new TextDecoder();
  const map = new Map<string, string>();
  let offset = 0;
  while (offset + 30 <= bytes.byteLength) {
    const sig = view.getUint32(offset, true);
    if (sig !== 0x04034b50) break;
    const size = view.getUint32(offset + 18, true);
    const nameLen = view.getUint16(offset + 26, true);
    const extraLen = view.getUint16(offset + 28, true);
    const nameStart = offset + 30;
    const dataStart = nameStart + nameLen + extraLen;
    const name = decoder.decode(bytes.subarray(nameStart, nameStart + nameLen));
    map.set(name, decoder.decode(bytes.subarray(dataStart, dataStart + size)));
    offset = dataStart + size;
  }
  return map;
}

describe("Wave 14-A Slice A4", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    window.sessionStorage.clear();
  });

  it("P0-8: exportCompare keeps '5 MPa [干态]' when '195 MPa [干态]' is already in the same cell", () => {
    const facts: GatedPropertyFact[] = [
      makeFact({
        prop_id: "p_195",
        block_id: "blk_195",
        raw_value_str: "195",
        si_lower: 195,
        si_upper: 195,
      }),
      makeFact({
        prop_id: "p_5",
        block_id: "blk_5",
        raw_value_str: "5",
        si_lower: 5,
        si_upper: 5,
      }),
      makeFact({
        prop_id: "p_single",
        grade_id: "g_2",
        canonical_grade: "PA66-B",
        block_id: "blk_b",
        raw_value_str: "180",
        si_lower: 180,
        si_upper: 180,
      }),
    ];

    const matrix = buildGradeComparisonMatrix(facts);
    const rowA = matrix.rows.find((r) => r.canonicalGrade === "PA66-A")!;
    expect(rowA.cells.tensile_strength.entries).toEqual(["195 MPa [干态]", "5 MPa [干态]"]);
    expect(rowA.cells.tensile_strength.display).toBe("195 MPa [干态] / 5 MPa [干态]");
    expect(rowA.cells.tensile_strength.numericValue).toBeNull();

    const rowB = matrix.rows.find((r) => r.canonicalGrade === "PA66-B")!;
    expect(rowB.cells.tensile_strength.numericValue).toBe(180);

    const xlsx = buildComparisonXlsxBytes(facts);
    const zipEntries = readStoredZipTexts(xlsx);
    const sheet1 = zipEntries.get("xl/worksheets/sheet1.xml") ?? "";
    const sheet2 = zipEntries.get("xl/worksheets/sheet2.xml") ?? "";
    expect(sheet1).toContain("195 MPa [干态] / 5 MPa [干态]");
    expect(sheet1).toContain("含多值/文本，统计请见明细表");
    expect(sheet1).toMatch(/t="n"><v>180<\/v><\/c>/);
    // sheet2 retains all atomic numeric detail rows
    expect(sheet2).toMatch(/t="n"><v>195<\/v><\/c>/);
    expect(sheet2).toMatch(/t="n"><v>5<\/v><\/c>/);
  });

  it("P0-10: client.ts splits 403 x3, handles 413 upload limit, and parses 429 Retry-After", () => {
    const errRole = buildHttpStructuredError({
      status: 403,
      payload: { error: { code: "FORBIDDEN_ROLE", message: "admin role required" } },
      scope: "public",
      requestId: "r1",
    });
    expect(errRole.step).toBe("操作权限不足");
    expect(errRole.reason).toContain("reviewer/admin");
    expect(errRole.needsCredentials).toBe(true);

    const errPage = buildHttpStructuredError({
      status: 403,
      payload: { detail: "page_out_of_block_window" },
      scope: "public",
      requestId: "r2",
    });
    expect(errPage.step).toBe("页码超出允许范围");
    expect(errPage.needsCredentials).toBe(false);

    const errScope = buildHttpStructuredError({
      status: 403,
      payload: { detail: "scope denied" },
      scope: "project:secret",
      requestId: "r3",
    });
    expect(errScope.step).toBe("查询被拒绝");
    expect(errScope.reason).toContain("project:secret");
    expect(errScope.needsCredentials).toBe(true);

    // [m8] FORBIDDEN_SCOPE mentioning "role" must NOT be misclassified as FORBIDDEN_ROLE
    const errScopeWithRoleWord = buildHttpStructuredError({
      status: 403,
      payload: { error: { code: "FORBIDDEN_SCOPE", message: "caller role cannot access scope project:alpha" } },
      scope: "project:alpha",
      requestId: "r3b",
    });
    expect(errScopeWithRoleWord.step).toBe("查询被拒绝");
    expect(errScopeWithRoleWord.reason).toContain("project:alpha");

    const err413 = buildHttpStructuredError({
      status: 413,
      payload: { detail: "file too large" },
      scope: "public",
      requestId: "r4",
      path: "/api/v1/documents/upload",
    });
    expect(err413.status).toBe(413);
    expect(err413.step).toBe("上传文件超过大小上限");
    expect(err413.reason).toContain("30 MiB");
    expect(err413.reason).toContain("10 MiB");

    const errQueue = buildHttpStructuredError({
      status: 429,
      payload: { detail: "upload queue is full" },
      scope: "public",
      requestId: "r5",
      retryAfter: "15",
      path: "/api/v1/documents/upload",
    });
    expect(errQueue.step).toBe("上传队列已满");
    expect(errQueue.nextStep).toContain("15 秒");

    const errRate = buildHttpStructuredError({
      status: 429,
      payload: { error: { code: "TOO_MANY_REQUESTS", message: "rate limit" } },
      scope: "public",
      requestId: "r6",
      retryAfter: "7",
    });
    expect(errRate.step).toBe("请求触发限流");
    expect(errRate.nextStep).toContain("7 秒");

    const errConc = buildHttpStructuredError({
      status: 429,
      payload: { detail: "busy" },
      scope: "public",
      requestId: "r7",
      retryAfter: "4",
    });
    expect(errConc.step).toBe("查询暂未受理");
    expect(errConc.nextStep).toContain("4 秒");
  });

  it("P1: safeMarkdown renders GFM tables, italic, fenced code, blockquote, hr, 4-segment citations, and blocks XSS", () => {
    const onOpenEvidence = vi.fn();
    const md = [
      "### 配方对比方案",
      "",
      "| 组分 | 用量 (wt%) | 参考文献 |",
      "| :--- | :---: | ---: |",
      "| **PA66** | 65 | [外部文献|doc_lit|blk_lit|p.4] |",
      "| *GF30* | 30 | 算式 2 * 3 与 `a|b` |",
      "",
      "> 备注：*斜体强调* 与 <script>window.__xss=1</script> <img src=x onerror=\"alert(1)\">",
      "",
      "```python",
      "ratio = 65 / 30",
      "print('<script>bad()</script>')",
      "```",
      "",
      "---",
      "",
      "结尾校验 [doc_lit|blk_lit|p.4]。",
    ].join("\n");

    const { container } = render(
      <>
        {renderSafeMarkdown(md, {
          citations: [
            {
              doc_id: "doc_lit",
              block_id: "blk_lit",
              page_no: 4,
              evidence_role: "literature_text",
              verified: true,
              file_name: "FR_PA66_Study.pdf",
            },
          ],
          onOpenEvidence,
        })}
      </>,
    );

    // GFM table
    const table = container.querySelector(".md-table-wrap > table.md-table");
    expect(table).not.toBeNull();
    expect(table?.querySelectorAll("thead th").length).toBe(3);
    expect(table?.querySelectorAll("tbody tr").length).toBe(2);
    expect(table?.querySelector("tbody tr td strong")?.textContent).toBe("PA66");
    expect(table?.querySelector("tbody tr:nth-child(2) td em")?.textContent).toBe("GF30");
    expect(table?.querySelector("tbody tr:nth-child(2) td code")?.textContent).toBe("a|b");
    expect(table?.textContent).toContain("2 * 3");

    // 4-segment Mode D citation inside table cell is clickable
    const citeBtns = screen.getAllByRole("button", { name: /FR_PA66_Study\.pdf.*第 4 页/ });
    expect(citeBtns.length).toBe(2);
    fireEvent.click(citeBtns[0]);
    expect(onOpenEvidence).toHaveBeenCalledWith({
      blockId: "blk_lit",
      titleHint: "FR_PA66_Study.pdf",
    });

    // Blockquote, italic, fenced code, hr
    expect(container.querySelector("blockquote.md-blockquote em")?.textContent).toBe("斜体强调");
    expect(container.querySelector("pre.md-code-block code")?.textContent).toContain("ratio = 65 / 30");
    expect(container.querySelector("hr.md-hr")).not.toBeNull();

    // Zero XSS sinks
    expect(container.querySelector("script")).toBeNull();
    expect(container.querySelector("img")).toBeNull();
  });

  it("M7: preserves paired unit multiplication stars like Ohm*cm and Ohm*m while rendering real italic", () => {
    const md = "电阻率 1e14 Ohm*cm，换算后 1e12 Ohm*m，同时 *斜体重点* 与 备注：*强调*。";
    const { container } = render(<>{renderSafeMarkdown(md)}</>);
    const ems = Array.from(container.querySelectorAll("em")).map((el) => el.textContent);
    expect(ems).toEqual(["斜体重点", "强调"]);
    expect(container.textContent).toContain("1e14 Ohm*cm");
    expect(container.textContent).toContain("1e12 Ohm*m");
  });

  it("m7: EvidenceDrawer preserves page-tagged bbox entries when paging across multi-page blocks", async () => {
    const fakePng = new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10]);
    if (!URL.createObjectURL) {
      Object.defineProperty(URL, "createObjectURL", { value: () => "blob:mock-mp", writable: true });
    } else {
      vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:mock-mp");
    }
    if (!URL.revokeObjectURL) {
      Object.defineProperty(URL, "revokeObjectURL", { value: () => {}, writable: true });
    } else {
      vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
    }

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/readyz")) {
        return new Response(
          JSON.stringify({
            status: "ok",
            postgres_ok: true,
            index_ok: true,
            retrieval_backend: "milvus",
            documents_ready: 1,
            active_blocks: 10,
            searchable_properties: 1,
            outbox_pending: 0,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/api/v1/catalog/overview")) {
        return new Response(
          JSON.stringify({
            scope_tag: "public",
            profile: "v1",
            db_name: "polymer_kb",
            collection_name: "col",
            capabilities: {
              mcp_http_enabled: false,
              mcp_endpoint: "/mcp",
              openai_compat_enabled: false,
              auth_mode: "none",
            },
            counts: {
              documents_ready: 1,
              documents_total: 1,
              grades_total: 1,
              active_blocks: 10,
              searchable_properties: 1,
              open_reviews: 0,
              outbox_pending: 0,
            },
            family_distribution: [],
            doc_type_distribution: [],
            polymer_families: [],
            property_vocabulary: [],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/page-image")) {
        const match = /page_no=(\d+)/.exec(url);
        const pg = match ? match[1] : "2";
        return new Response(fakePng, {
          status: 200,
          headers: {
            "Content-Type": "image/png",
            "X-PDF-Page-No": pg,
            "X-PDF-Page-Count": "5",
            "X-PDF-Page-Width": "300",
            "X-PDF-Page-Height": "400",
            "X-PDF-BBox-Space": "normalized_1000",
          },
        });
      }
      if (url.includes("/api/v1/evidence/blk_mp")) {
        return new Response(
          JSON.stringify({
            found: true,
            block_id: "blk_mp",
            doc_id: "doc_mp",
            file_name: "multipage.pdf",
            page_no: 2,
            page_span: [2, 3],
            block_type: "table",
            parse_status: "ok",
            scope_tag: "public",
            content_text: "table text",
            bbox: [
              { page: 2, coords: [100, 100, 400, 300] },
              { page: 3, coords: [120, 120, 500, 380] },
            ],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response("{}", { status: 404 });
    });

    const Trigger: React.FC = () => {
      const { openEvidence } = usePortal();
      return (
        <button type="button" onClick={() => openEvidence({ blockId: "blk_mp" })}>
          open-mp-drawer
        </button>
      );
    };

    const { container } = render(
      <MemoryRouter>
        <PortalProvider>
          <Trigger />
          <EvidenceDrawer />
        </PortalProvider>
      </MemoryRouter>,
    );

    fireEvent.click(screen.getByRole("button", { name: "open-mp-drawer" }));
    fireEvent.click(await screen.findByRole("tab", { name: "原 PDF 页红框定位" }));
    await waitFor(() => {
      expect(container.querySelectorAll("svg.pdf-bbox-svg rect").length).toBe(1);
    });

    // Page to p.3 (has its own bbox entry) -> bbox stays rendered for p.3!
    fireEvent.click(screen.getByRole("button", { name: "下一页" }));
    await screen.findByRole("button", { name: "回到证据页（第 2 页）" });
    await waitFor(() => {
      const rect = container.querySelector("svg.pdf-bbox-svg rect");
      expect(rect).not.toBeNull();
      expect(rect?.getAttribute("x")).toBe("120");
    });

    // Page to p.4 (no bbox entry) -> bbox clears
    fireEvent.click(screen.getByRole("button", { name: "下一页" }));
    await waitFor(() => {
      expect(container.querySelectorAll("svg.pdf-bbox-svg rect").length).toBe(0);
    });
  });

  it("P0-9: ExplorerPage queries single grade with predicates=[] without forcing tensile_strength >= 0", async () => {
    let capturedBody: { grades?: unknown; predicates?: unknown } | null = null;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/readyz")) {
        return new Response(
          JSON.stringify({
            status: "ok",
            postgres_ok: true,
            index_ok: true,
            retrieval_backend: "milvus",
            documents_ready: 1,
            active_blocks: 10,
            searchable_properties: 2,
            outbox_pending: 0,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/api/v1/catalog/overview")) {
        return new Response(
          JSON.stringify({
            scope_tag: "public",
            profile: "v1",
            db_name: "polymer_kb",
            collection_name: "col",
            capabilities: {
              mcp_http_enabled: false,
              mcp_endpoint: "/mcp",
              openai_compat_enabled: false,
              auth_mode: "none",
            },
            counts: {
              documents_ready: 1,
              documents_total: 1,
              grades_total: 1,
              active_blocks: 10,
              searchable_properties: 2,
              open_reviews: 0,
              outbox_pending: 0,
            },
            family_distribution: [],
            doc_type_distribution: [],
            polymer_families: ["PA66"],
            property_vocabulary: [
              {
                property_name_std: "tensile_strength",
                si_unit: "MPa",
                is_enum: false,
                enum_values: [],
                display_name_zh: "拉伸强度",
              },
            ],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/api/v1/query/properties")) {
        capturedBody = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
        return new Response(
          JSON.stringify({
            abstained: false,
            abstention_reason: null,
            rows: [makeFact({ canonical_grade: "Ultramid A3EG6" })],
            buckets: [],
            pareto_grade_ids: [],
            cross_document_synthesis_warning: false,
            multi_condition_bucket_warning: false,
            multi_source_values: false,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response("{}", { status: 404 });
    });

    render(
      <MemoryRouter initialEntries={["/explorer?grade=Ultramid+A3EG6"]}>
        <PortalProvider>
          <Routes>
            <Route path="/explorer" element={<ExplorerPage />} />
          </Routes>
        </PortalProvider>
      </MemoryRouter>,
    );

    expect(await screen.findByText(/当前按牌号查看全部已收录物性/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "立即查询该牌号" }));

    await waitFor(() => {
      expect(capturedBody).not.toBeNull();
    });
    expect(capturedBody!).toMatchObject({
      grades: ["Ultramid A3EG6"],
      predicates: [],
    });
  });

  it("P0-7: EvidenceDrawer shows return-to-evidence-page button when paged away and clears bbox", async () => {
    const fakePng = new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10]);
    if (!URL.createObjectURL) {
      Object.defineProperty(URL, "createObjectURL", { value: () => "blob:mock-pdf", writable: true });
    } else {
      vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:mock-pdf");
    }
    if (!URL.revokeObjectURL) {
      Object.defineProperty(URL, "revokeObjectURL", { value: () => {}, writable: true });
    } else {
      vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
    }

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/readyz")) {
        return new Response(
          JSON.stringify({
            status: "ok",
            postgres_ok: true,
            index_ok: true,
            retrieval_backend: "milvus",
            documents_ready: 1,
            active_blocks: 10,
            searchable_properties: 1,
            outbox_pending: 0,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/api/v1/catalog/overview")) {
        return new Response(
          JSON.stringify({
            scope_tag: "public",
            profile: "v1",
            db_name: "polymer_kb",
            collection_name: "col",
            capabilities: {
              mcp_http_enabled: false,
              mcp_endpoint: "/mcp",
              openai_compat_enabled: false,
              auth_mode: "none",
            },
            counts: {
              documents_ready: 1,
              documents_total: 1,
              grades_total: 1,
              active_blocks: 10,
              searchable_properties: 1,
              open_reviews: 0,
              outbox_pending: 0,
            },
            family_distribution: [],
            doc_type_distribution: [],
            polymer_families: [],
            property_vocabulary: [],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/page-image")) {
        const match = /page_no=(\d+)/.exec(url);
        const pg = match ? match[1] : "2";
        return new Response(fakePng, {
          status: 200,
          headers: {
            "Content-Type": "image/png",
            "X-PDF-Page-No": pg,
            "X-PDF-Page-Count": "5",
            "X-PDF-Page-Width": "300",
            "X-PDF-Page-Height": "400",
            "X-PDF-BBox-Space": "normalized_1000",
          },
        });
      }
      if (url.includes("/api/v1/evidence/blk_pdf")) {
        return new Response(
          JSON.stringify({
            found: true,
            block_id: "blk_pdf",
            doc_id: "doc_pdf",
            file_name: "sample.pdf",
            page_no: 2,
            page_span: [2],
            block_type: "text",
            parse_status: "ok",
            scope_tag: "public",
            content_text: "evidence text",
            bbox: [100, 100, 400, 300],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response("{}", { status: 404 });
    });

    const Trigger: React.FC = () => {
      const { openEvidence } = usePortal();
      return (
        <button type="button" onClick={() => openEvidence({ blockId: "blk_pdf" })}>
          open-drawer
        </button>
      );
    };

    const { container } = render(
      <MemoryRouter>
        <PortalProvider>
          <Trigger />
          <EvidenceDrawer />
        </PortalProvider>
      </MemoryRouter>,
    );

    fireEvent.click(screen.getByRole("button", { name: "open-drawer" }));
    fireEvent.click(await screen.findByRole("tab", { name: "原 PDF 页红框定位" }));
    await waitFor(() => {
      expect(container.querySelectorAll("svg.pdf-bbox-svg rect").length).toBe(1);
    });

    // Page to p.3 -> bbox disappears and quick return button appears
    fireEvent.click(screen.getByRole("button", { name: "下一页" }));
    const backBtn = await screen.findByRole("button", { name: "回到证据页（第 2 页）" });
    await waitFor(() => {
      expect(container.querySelectorAll("svg.pdf-bbox-svg rect").length).toBe(0);
    });

    fireEvent.click(backBtn);
    await waitFor(() => {
      expect(container.querySelectorAll("svg.pdf-bbox-svg rect").length).toBe(1);
    });
  });
});
