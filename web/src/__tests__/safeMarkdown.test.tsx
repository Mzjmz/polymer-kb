import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { shortenFileName } from "../utils/format";
import { makeCitationKey, renderSafeMarkdown } from "../utils/safeMarkdown";

describe("renderSafeMarkdown", () => {
  it("renders bold, inline code, ordered/bullet lists, and compact ordered citation badges", () => {
    const md = [
      "玻纤增强 **PA66** 具有更高 `modulus`。",
      "",
      "- 条目一 [doc_alpha|blk_001|p.3]",
      "- 条目二 [doc_beta|blk_002|p.5]",
      "- 条目三 [doc_gamma|blk_003|p.8]",
      "",
      "1. 第一步",
      "2. 第二步",
    ].join("\n");

    const onOpenEvidence = vi.fn();
    render(
      <>
        {renderSafeMarkdown(md, {
          citations: [
            {
              doc_id: "doc_alpha",
              block_id: "blk_001",
              page_no: 3,
              evidence_role: "mechanism_evidence",
              verified: true,
              file_name: "PA66_Glass_Fiber_Study_2025.pdf",
            },
            {
              doc_id: "doc_beta",
              block_id: "blk_002",
              page_no: 5,
              evidence_role: "mechanism_evidence",
              verified: false,
              file_name: "Unverified_Source.pdf",
            },
            {
              doc_id: "doc_gamma",
              block_id: "blk_003",
              page_no: 8,
              evidence_role: "gated_structured_fact",
              verified: true,
              file_name: "PA66_TDS_2025.pdf",
            },
          ],
          onOpenEvidence,
        })}
      </>,
    );

    expect(screen.getByText("PA66").tagName).toBe("STRONG");
    expect(screen.getByText("modulus").tagName).toBe("CODE");
    expect(screen.getByText("第一步")).toBeInTheDocument();
    expect(screen.getByText("第二步")).toBeInTheDocument();

    const verifiedBtn = screen.getByRole("button", { name: /引用 \[1\].*PA66_Glass_Fiber_Study_2025\.pdf.*第 3 页/ });
    expect(verifiedBtn).toHaveClass("cite-ref-badge", "is-lit");
    expect(verifiedBtn).not.toHaveClass("is-unverified");
    expect(verifiedBtn).toHaveTextContent("[1]");
    fireEvent.click(verifiedBtn);
    expect(onOpenEvidence).toHaveBeenCalledWith({
      blockId: "blk_001",
      titleHint: "PA66_Glass_Fiber_Study_2025.pdf",
    });

    const unverifiedBtn = screen.getByRole("button", { name: /引用 \[2\].*Unverified_Source\.pdf.*第 5 页/ });
    expect(unverifiedBtn).toHaveClass("cite-ref-badge", "is-unverified");
    expect(unverifiedBtn).toHaveTextContent("[2]");
    expect(unverifiedBtn).toHaveTextContent("未核验");

    const gatedBtn = screen.getByRole("button", { name: /引用 \[3\].*PA66_TDS_2025\.pdf.*第 8 页/ });
    expect(gatedBtn).toHaveClass("cite-ref-badge", "is-gated");
    expect(gatedBtn).toHaveTextContent("[3]");
  });

  it("respects an external citationIndexMap and falls back to p.N for unmapped citations", () => {
    const indexMap = new Map<string, number>([
      [makeCitationKey("doc_a", "blk_1", 2), 4],
    ]);
    render(
      <>
        {renderSafeMarkdown("对照 [doc_a|blk_1|p.2] 与未映射 [doc_x|blk_9|p.7]。", {
          citations: [
            {
              doc_id: "doc_a",
              block_id: "blk_1",
              page_no: 2,
              evidence_role: "literature_text",
              verified: true,
              file_name: "Alpha.pdf",
            },
          ],
          citationIndexMap: indexMap,
        })}
      </>,
    );

    expect(screen.getByRole("button", { name: /引用 \[4\].*Alpha\.pdf/ })).toHaveTextContent("[4]");
    expect(screen.getByRole("button", { name: /doc_x.*第 7 页/ })).toHaveTextContent("p.7");
  });

  it("wraps adjacent citation badges and trailing punctuation inside .cite-nowrap", () => {
    const md = "氮磷协效可提升成炭稳定性 [doc_1|blk_1|p.2][doc_2|blk_2|p.4]。后续分析继续 [doc_1|blk_1|p.2] ；";
    const { container } = render(
      <>
        {renderSafeMarkdown(md, {
          citations: [
            {
              doc_id: "doc_1",
              block_id: "blk_1",
              page_no: 2,
              evidence_role: "literature_text",
              verified: true,
              file_name: "Paper1.pdf",
            },
            {
              doc_id: "doc_2",
              block_id: "blk_2",
              page_no: 4,
              evidence_role: "literature_text",
              verified: true,
              file_name: "Paper2.pdf",
            },
          ],
        })}
      </>,
    );

    const wraps = container.querySelectorAll(".cite-nowrap");
    expect(wraps.length).toBe(2);
    expect(wraps[0].textContent).toBe("[1][2]。");
    expect(wraps[0].querySelectorAll("button.cite-ref-badge").length).toBe(2);
    expect(wraps[1].textContent).toBe("[1]；");
  });

  it("binds closing brackets/quotes and bold-ending citations without wrapping the bold sentence in .cite-nowrap", () => {
    const longBold =
      "氮磷协效超支化阻燃剂在气相自由基淬灭与凝聚相致密炭层形成两个维度均显著提升环氧树脂阻燃性能";
    const md = `协同效应显著（参见[doc_1|blk_1|p.2]）。且**${longBold}[doc_2|blk_2|p.4]**。`;
    const { container } = render(
      <>
        {renderSafeMarkdown(md, {
          citations: [
            {
              doc_id: " doc_1 ",
              block_id: " blk_1 ",
              page_no: 2,
              evidence_role: "literature_text",
              verified: true,
              file_name: "Paper1.pdf",
            },
            {
              doc_id: "doc_2",
              block_id: "blk_2",
              page_no: 4,
              evidence_role: "literature_text",
              verified: true,
              file_name: "Paper2.pdf",
            },
          ],
        })}
      </>,
    );

    const wraps = container.querySelectorAll(".cite-nowrap");
    expect(wraps.length).toBe(2);
    expect(wraps[0].textContent).toBe("[1]）。");
    expect(wraps[0].querySelector("button.cite-ref-badge")).not.toHaveClass("is-unverified");

    const strong = container.querySelector("strong");
    expect(strong).not.toBeNull();
    expect(strong?.closest(".cite-nowrap")).toBeNull();
    expect(strong).toContainElement(wraps[1] as HTMLElement);
    expect(wraps[1].textContent).toBe("[2]。");
    expect(strong?.textContent).toContain(longBold);
  });

  it("keeps bold intact and does not cross-wrap when bold ending in citation is followed by another citation", () => {
    const md = "**关键结论[doc_1|blk_1|p.2]**[doc_2|blk_2|p.4]。";
    const { container } = render(
      <>
        {renderSafeMarkdown(md, {
          citations: [
            {
              doc_id: "doc_1",
              block_id: "blk_1",
              page_no: 2,
              evidence_role: "literature_text",
              verified: true,
              file_name: "Paper1.pdf",
            },
            {
              doc_id: "doc_2",
              block_id: "blk_2",
              page_no: 4,
              evidence_role: "literature_text",
              verified: true,
              file_name: "Paper2.pdf",
            },
          ],
        })}
      </>,
    );

    const strong = container.querySelector("strong");
    expect(strong).not.toBeNull();
    expect(strong?.closest(".cite-nowrap")).toBeNull();
    const wraps = container.querySelectorAll(".cite-nowrap");
    expect(wraps.length).toBe(1);
    expect(wraps[0].textContent).toBe("[2]。");
  });

  it("supports recursive inline parsing inside bold spans", () => {
    render(
      <>
        {renderSafeMarkdown("**核心结论：成炭率显著提升 [doc_b|blk_b|p.6]**。", {
          citations: [
            {
              doc_id: "doc_b",
              block_id: "blk_b",
              page_no: 6,
              evidence_role: "literature_text",
              verified: true,
              file_name: "Char_Study.pdf",
            },
          ],
        })}
      </>,
    );

    const strong = screen.getByText(/核心结论/).closest("strong");
    expect(strong).not.toBeNull();
    const btn = screen.getByRole("button", { name: /引用 \[1\].*Char_Study\.pdf.*第 6 页/ });
    expect(strong).toContainElement(btn);
    expect(btn).toHaveTextContent("[1]");
  });

  it("renders markdown headings (#..### as h3, #### as h4) with inline formatting", () => {
    const md = [
      "### 1. **气相**阻燃机理",
      "段落说明内容。",
      "#### 1.1 自由基捕获 `PO·`",
      "细节描述。",
    ].join("\n");
    const { container } = render(<>{renderSafeMarkdown(md)}</>);

    const h3 = container.querySelector("h3");
    const h4 = container.querySelector("h4");
    expect(h3).not.toBeNull();
    expect(h3?.textContent).toBe("1. 气相阻燃机理");
    expect(h3?.querySelector("strong")?.textContent).toBe("气相");
    expect(h4).not.toBeNull();
    expect(h4?.textContent).toBe("1.1 自由基捕获 PO·");
    expect(h4?.querySelector("code")?.textContent).toBe("PO·");
  });

  it("renders 2+ space indented nested lists accurately", () => {
    const md = [
      "- 主机理",
      "  - 气相淬灭",
      "  - 凝聚相成炭",
      "- 次机理",
      "  1. 稀释效应",
      "  2. 吸热分解",
    ].join("\n");
    const { container } = render(<>{renderSafeMarkdown(md)}</>);

    const rootUl = container.querySelector(".prose > ul");
    expect(rootUl).not.toBeNull();
    const nestedUl = rootUl?.querySelector("li > ul");
    expect(nestedUl).not.toBeNull();
    expect(nestedUl?.querySelectorAll(":scope > li").length).toBe(2);
    expect(nestedUl?.textContent).toContain("气相淬灭");
    expect(nestedUl?.textContent).toContain("凝聚相成炭");

    const nestedOl = rootUl?.querySelector("li > ol");
    expect(nestedOl).not.toBeNull();
    expect(nestedOl?.querySelectorAll(":scope > li").length).toBe(2);
    expect(nestedOl?.textContent).toContain("稀释效应");
  });

  it("neutralizes raw HTML and XSS payloads strictly as text nodes", () => {
    const payload =
      '安全文本 <script>window.__xss=1</script> <img src=x onerror="alert(1)"> <a href="javascript:alert(2)">click</a>';
    const { container } = render(<>{renderSafeMarkdown(payload)}</>);

    expect(container.querySelector("script")).toBeNull();
    expect(container.querySelector("img")).toBeNull();
    expect(container.querySelector("a")).toBeNull();
    expect(container.textContent).toContain("<script>window.__xss=1</script>");
    expect(container.textContent).toContain("<img src=x onerror=");
  });

  it("does not mark a mismatched block_id on the same doc/page as verified", () => {
    render(
      <>
        {renderSafeMarkdown("疑似幻觉引用 [doc_alpha|WRONG_BLK|p.3]", {
          citations: [
            {
              doc_id: "doc_alpha",
              block_id: "blk_real",
              page_no: 3,
              evidence_role: "literature_text",
              verified: true,
              file_name: "Real.pdf",
            },
          ],
        })}
      </>,
    );
    const btn = screen.getByRole("button", { name: /doc_alpha.*第 3 页/ });
    expect(btn).toHaveClass("cite-ref-badge", "is-unverified");
  });

  it("cleans orphan punctuation lines, leading delimiters, and malformed endings", () => {
    const dirty = [
      "阻燃剂在气相中捕获自由基；。",
      "• 。",
      "- 。",
      "。",
      "；",
      "- ；[028_doc|blk_6|p.6]。",
      "- ；有效说明文本 [028_doc|blk_7|p.7]，。",
    ].join("\n");

    const { container } = render(
      <>
        {renderSafeMarkdown(dirty, {
          citations: [
            {
              doc_id: "028_doc",
              block_id: "blk_7",
              page_no: 7,
              evidence_role: "literature_text",
              verified: true,
              file_name: "PC_FR_Paper.pdf",
            },
          ],
        })}
      </>,
    );

    const text = container.textContent ?? "";
    expect(text).toContain("阻燃剂在气相中捕获自由基。");
    expect(text).not.toContain("；。");
    expect(text).not.toContain("，。");
    expect(text).toContain("有效说明文本");
    expect(text).not.toContain("；有效说明文本");
    // Citation-only orphan bullet dropped when substantive prose exists
    expect(text).not.toContain("blk_6");
    expect(container.querySelectorAll("li").length).toBe(1);
    expect(screen.getByRole("button", { name: /PC_FR_Paper\.pdf.*第 7 页/ })).toBeInTheDocument();
  });

  it("preserves leading decimals (.5 MPa) and requires exact page_no match for verified inline citations", () => {
    const md = ".5 MPa 低载荷下可观察到明显变化 [doc_alpha|blk_real|p.3] 与疑似页码幻觉 [doc_alpha|blk_real|p.99]。";
    const { container } = render(
      <>
        {renderSafeMarkdown(md, {
          citations: [
            {
              doc_id: "doc_alpha",
              block_id: "blk_real",
              page_no: 3,
              evidence_role: "literature_text",
              verified: true,
              file_name: "Real.pdf",
            },
          ],
        })}
      </>,
    );
    expect(container.textContent).toContain(".5 MPa");
    const validBtn = screen.getByRole("button", { name: /Real\.pdf.*第 3 页/ });
    const badPageBtn = screen.getByRole("button", { name: /doc_alpha.*第 99 页/ });
    expect(validBtn).not.toHaveClass("is-unverified");
    expect(badPageBtn).toHaveClass("is-unverified");
  });

  it("renders inline and display LaTeX while keeping code spans isolated", () => {
    const md = [
      "微胶囊质量为 $W_{1}$、$W_{2}$，且含量 $\\leqslant$ 6.0%，**关键变量 $m_{MC1}$**[doc_m|blk_m|p.4]。",
      "",
      "代码示例：`$W_{raw}$` 不应渲染公式，价格 $50 to $100 保持原样，转义 \\$20 保持美元符号。",
      "",
      "$$",
      "\\frac{W_2 - W_1}{W_2} \\times 100\\%",
      "$$",
    ].join("\n");

    const { container } = render(
      <>
        {renderSafeMarkdown(md, {
          citations: [
            {
              doc_id: "doc_m",
              block_id: "blk_m",
              page_no: 4,
              evidence_role: "mechanism_evidence",
              verified: true,
              file_name: "Microcapsule_2025.pdf",
            },
          ],
        })}
      </>,
    );

    const inlineMaths = container.querySelectorAll("span.math-inline");
    expect(inlineMaths.length).toBe(4);
    expect(container.querySelector("strong")?.textContent).toContain("mMC1");
    expect(container.querySelector("strong sub")?.textContent).toBe("MC1");
    expect(container.querySelector("code")?.textContent).toBe("$W_{raw}$");
    expect(container.textContent).toContain("$50 to $100");
    expect(container.textContent).toContain("$20");
    expect(container.textContent).toContain("≤");
    expect(container.textContent).not.toContain("\\leqslant");

    const displayMath = container.querySelector("div.math-display");
    expect(displayMath).not.toBeNull();
    expect(displayMath?.getAttribute("role")).toBe("math");
    expect(displayMath?.querySelector(".math-frac-num")?.textContent).toBe("W2 - W1");
    expect(displayMath?.querySelector(".math-frac-den")?.textContent).toBe("W2");
    expect(displayMath?.textContent).toContain("× 100%");
    expect(screen.getByRole("button", { name: /引用 \[1\].*Microcapsule_2025\.pdf/ })).toBeInTheDocument();
  });

  it("P2-2: keeps headings, bullets, and orphan cleanup intact on unclosed $$ and escaped \\$$", () => {
    const truncated = [
      "$$",
      "a + b",
      "### 截断后的标题",
      "- 。",
      "- 有效条目",
      "\\$$",
      "### 转义后标题",
    ].join("\n");

    const { container } = render(<>{renderSafeMarkdown(truncated)}</>);
    expect(container.querySelector("div.math-display")).toBeNull();
    const headings = Array.from(container.querySelectorAll("h3")).map((h) => h.textContent);
    expect(headings).toEqual(["截断后的标题", "转义后标题"]);
    const items = Array.from(container.querySelectorAll("li")).map((li) => li.textContent);
    expect(items).toEqual(["有效条目"]);
  });

  it("P2-2: renders multi-line $$...$$ followed by trailing citation badge on closing line", () => {
    const md = [
      "$$",
      "a + b",
      "$$ [doc_1|blk_1|p.1]",
    ].join("\n");

    const { container } = render(
      <>
        {renderSafeMarkdown(md, {
          citations: [
            {
              doc_id: "doc_1",
              block_id: "blk_1",
              page_no: 1,
              evidence_role: "mechanism_evidence",
              verified: true,
              file_name: "Formula_Paper.pdf",
            },
          ],
        })}
      </>,
    );

    const displayMath = container.querySelector("div.math-display");
    expect(displayMath).not.toBeNull();
    expect(displayMath?.getAttribute("role")).toBe("math");
    expect(displayMath?.getAttribute("aria-label")).toBe("$$\na + b\n$$");
    expect(displayMath?.textContent).toBe("a + b");
    expect(container.textContent).not.toContain("$$");

    const citeBtn = screen.getByRole("button", { name: /引用 \[1\].*Formula_Paper\.pdf.*第 1 页/ });
    expect(citeBtn).toBeInTheDocument();
    expect(citeBtn).not.toHaveClass("is-unverified");
  });

  it("P2-2: does not let escaped \\$$ close a real multi-line display math block early", () => {
    const md = [
      "$$",
      "a + b",
      "\\$$",
      "c + d",
      "$$",
      "### 后续标题",
    ].join("\n");

    const { container } = render(<>{renderSafeMarkdown(md)}</>);
    const displayMath = container.querySelector("div.math-display");
    expect(displayMath).not.toBeNull();
    expect(displayMath?.textContent).toContain("a + b");
    expect(displayMath?.textContent).toContain("c + d");
    expect(container.querySelector("h3")?.textContent).toBe("后续标题");
  });

  it("P2-3: handles even backslash \\\\$W_1$ and bold **$W^{*}$** (and inline code with *) cleanly", () => {
    const md = "\\\\$W_1$ 与 \\$100 与 **$W^{*}$** 与 **`a*b` $x^{*}$**";
    const { container } = render(<>{renderSafeMarkdown(md)}</>);

    const inlineMaths = container.querySelectorAll("span.math-inline");
    expect(inlineMaths.length).toBe(3);
    expect(inlineMaths[0].getAttribute("title")).toBe("$W_1$");
    expect(inlineMaths[0].querySelector("sub")?.textContent).toBe("1");

    const strongs = container.querySelectorAll("strong");
    expect(strongs.length).toBe(2);
    expect(strongs[0].querySelector("span.math-inline")?.getAttribute("title")).toBe("$W^{*}$");
    expect(strongs[0].querySelector("sup")?.textContent).toBe("*");
    expect(strongs[1].querySelector("code")?.textContent).toBe("a*b");
    expect(strongs[1].querySelector("span.math-inline")?.getAttribute("title")).toBe("$x^{*}$");
    expect(container.textContent).toContain("\\\\W1 与 $100");
  });

  it("P1-6: emits .math-display.has-tag and .math-tag for \\tag{N} in display blocks and inline $$ fallback", () => {
    const { container } = render(
      <>{renderSafeMarkdown("$$E = mc^2 \\tag{2}$$", {})}</>,
    );
    const display = container.querySelector("div.math-display.has-tag");
    expect(display).not.toBeNull();
    expect(display?.querySelector(".math-display-body")?.textContent).toBe("E = mc2");
    expect(display?.querySelector(".math-tag")?.textContent).toBe("(2)");
    expect(container.textContent).not.toContain("\\tag");

    // Inline $$...$$ fallback inside a paragraph also emits .has-tag
    const { container: inlineContainer } = render(
      <>{renderSafeMarkdown("公式如下 $$a + b = c \\tag{3}$$ 结束。", {})}</>,
    );
    const inlineDisplay = inlineContainer.querySelector(".math-display.has-tag");
    expect(inlineDisplay).not.toBeNull();
    expect(inlineDisplay?.querySelector(".math-tag")?.textContent).toBe("(3)");
    expect(inlineDisplay?.querySelector(".math-display-body")?.textContent).toBe("a + b = c");

    // Currency with <sup> stays prose in markdown too
    const { container: currContainer } = render(
      <>{renderSafeMarkdown("$50<sup>1</sup> to $100", {})}</>,
    );
    expect(currContainer.querySelector(".math-inline")).toBeNull();
    expect(currContainer.querySelector("sup.text-sup")?.textContent).toBe("1");
    expect(currContainer.textContent).toBe("$501 to $100");
  });

  it("P2-2: renders bare <sup>/<sub>, PUA ligatures, and \\* in plain text while isolating code and XSS", () => {
    const md = [
      "阻燃研究<sup>1-5</sup>中 CO<sub>2</sub> 与 <sup>\ue104</sup>ammable、o\ue09den、Octavio \\* 与 \\\\* 保留。",
      "",
      "代码隔离：`<sup>1</sup>` 与 `<sup>\ue104</sup>` 与 `o\ue09den` 与 `\\*` 保持原样。",
      "",
      "安全边界：<script>alert(1)</script> <sup onclick=alert(2)>bad</sup>",
    ].join("\n");

    const { container } = render(<>{renderSafeMarkdown(md)}</>);

    expect(container.querySelector("sup.text-sup")?.textContent).toBe("1-5");
    expect(container.querySelector("sub.text-sub")?.textContent).toBe("2");
    expect(container.textContent).toContain("flammable");
    expect(container.textContent).toContain("often");
    expect(container.textContent).toContain("Octavio * 与 \\\\* 保留");

    const codes = Array.from(container.querySelectorAll("code")).map((el) => el.textContent);
    expect(codes).toEqual(["<sup>1</sup>", "<sup>\ue104</sup>", "o\ue09den", "\\*"]);

    expect(container.querySelector("script")).toBeNull();
    expect(container.querySelectorAll("sup").length).toBe(1);
    expect(container.textContent).toContain("<script>alert(1)</script>");
    expect(container.textContent).toContain("<sup onclick=alert(2)>bad</sup>");
  });
});

describe("shortenFileName", () => {
  it("preserves extension and never produces double dots when truncating", () => {
    const res1 = shortenFileName("004_epoxy_nitrogen_phosphorus_synthesis..pdf", 26);
    expect(res1.endsWith(".pdf")).toBe(true);
    expect(res1).not.toContain("..pdf");
    expect(res1).not.toContain("….");

    const res2 = shortenFileName("012_polymer_flame_retardant_mechanism_analysis.pdf", 24);
    expect(res2.endsWith(".pdf")).toBe(true);
    expect(res2).not.toContain("..pdf");
    expect(res2).toContain("…");
    expect(shortenFileName("short.pdf", 24)).toBe("short.pdf");
    expect(shortenFileName(null)).toBe("未命名文档");
  });
});
