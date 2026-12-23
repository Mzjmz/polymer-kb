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
});
