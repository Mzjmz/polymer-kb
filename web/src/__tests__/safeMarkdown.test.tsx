import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { renderSafeMarkdown } from "../utils/safeMarkdown";

describe("renderSafeMarkdown", () => {
  it("renders bold, inline code, bullet/ordered lists, and paragraphs cleanly", () => {
    const md = [
      "玻纤增强 **PA66** 具有更高 `modulus`。",
      "",
      "- 条目一 [doc_alpha|blk_001|p.3]",
      "- 条目二 [doc_beta|blk_002|p.5]",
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
          ],
          onOpenEvidence,
        })}
      </>,
    );

    expect(screen.getByText("PA66").tagName).toBe("STRONG");
    expect(screen.getByText("modulus").tagName).toBe("CODE");
    expect(screen.getByText("第一步")).toBeInTheDocument();
    expect(screen.getByText("第二步")).toBeInTheDocument();

    const verifiedBtn = screen.getByRole("button", { name: /PA66_Glass.*p\.3/ });
    expect(verifiedBtn).not.toHaveClass("cite-btn-unverified");
    fireEvent.click(verifiedBtn);
    expect(onOpenEvidence).toHaveBeenCalledWith({
      blockId: "blk_001",
      titleHint: "PA66_Glass_Fiber_Study_2025.pdf",
    });

    const unverifiedBtn = screen.getByRole("button", { name: /Unverified.*p\.5/ });
    expect(unverifiedBtn).toHaveClass("cite-btn-unverified");
    expect(unverifiedBtn).toHaveTextContent("未核验");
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
    const btn = screen.getByRole("button", { name: /doc_alpha.*p\.3/ });
    expect(btn).toHaveClass("cite-btn-unverified");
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
    expect(screen.getByRole("button", { name: /PC_FR_Paper.*p\.7/ })).toBeInTheDocument();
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
    const validBtn = screen.getByRole("button", { name: /Real\.pdf.*p\.3/ });
    const badPageBtn = screen.getByRole("button", { name: /doc_alpha.*p\.99/ });
    expect(validBtn).not.toHaveClass("cite-btn-unverified");
    expect(badPageBtn).toHaveClass("cite-btn-unverified");
  });
});
