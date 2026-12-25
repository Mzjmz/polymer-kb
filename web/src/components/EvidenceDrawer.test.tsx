import { describe, expect, it } from "vitest";
import { extractBboxesForPage } from "./EvidenceDrawer";

describe("EvidenceDrawer extractBboxesForPage bbox scaling", () => {
  it("does not double-scale MinerU normalized 0..1000 coordinates when page_size is present", () => {
    const boxes = extractBboxesForPage(
      [{ page: 2, coords: [120, 240, 500, 800], page_size: [595, 842] }],
      2,
      2,
      "normalized_1000",
    );
    expect(boxes).toEqual([{ x0: 120, y0: 240, x1: 500, y1: 800 }]);
  });

  it("scales coordinates when entry explicitly declares coord_space = 'pdf_points'", () => {
    const boxes = extractBboxesForPage(
      [
        {
          page: 2,
          coords: [59.5, 84.2, 297.5, 421],
          page_size: [595, 842],
          coord_space: "pdf_points",
        },
      ],
      2,
      2,
      "normalized_1000",
    );
    expect(boxes).toHaveLength(1);
    expect(boxes[0].x0).toBeCloseTo(100, 4);
    expect(boxes[0].y0).toBeCloseTo(100, 4);
    expect(boxes[0].x1).toBeCloseTo(500, 4);
    expect(boxes[0].y1).toBeCloseTo(500, 4);
  });

  it("scales coordinates when entry explicitly declares coord_space = 'pixels'", () => {
    const boxes = extractBboxesForPage(
      [
        {
          page: 1,
          coords: [120, 200, 600, 1000],
          page_size: [1200, 2000],
          coord_space: "pixels",
        },
      ],
      1,
      1,
      "normalized_1000",
    );
    expect(boxes).toHaveLength(1);
    expect(boxes[0].x0).toBeCloseTo(100, 4);
    expect(boxes[0].y0).toBeCloseTo(100, 4);
    expect(boxes[0].x1).toBeCloseTo(500, 4);
    expect(boxes[0].y1).toBeCloseTo(500, 4);
  });

  it("scales coordinates when maxCoord exceeds 1001 even under default normalized_1000 header", () => {
    const boxes = extractBboxesForPage(
      [{ page: 3, coords: [165.4, 233.9, 827, 1169.5], page_size: [1654, 2339] }],
      3,
      3,
      "normalized_1000",
    );
    expect(boxes).toHaveLength(1);
    expect(boxes[0].x0).toBeCloseTo(100, 4);
    expect(boxes[0].y0).toBeCloseTo(100, 4);
    expect(boxes[0].x1).toBeCloseTo(500, 4);
    expect(boxes[0].y1).toBeCloseTo(500, 4);
  });

  it("scales coordinates when bboxSpace response header is not normalized_1000", () => {
    const boxes = extractBboxesForPage(
      [{ page: 2, coords: [59.5, 84.2, 297.5, 421], page_size: [595, 842] }],
      2,
      2,
      "pdf_points",
    );
    expect(boxes).toHaveLength(1);
    expect(boxes[0].x0).toBeCloseTo(100, 4);
    expect(boxes[0].y0).toBeCloseTo(100, 4);
    expect(boxes[0].x1).toBeCloseTo(500, 4);
    expect(boxes[0].y1).toBeCloseTo(500, 4);
  });

  it("respects entry coord_space='normalized_1000' even when bboxSpace header differs", () => {
    const boxes = extractBboxesForPage(
      [
        {
          page: 2,
          coords: [150, 250, 750, 900],
          page_size: [595, 842],
          coord_space: "normalized_1000",
        },
      ],
      2,
      2,
      "pdf_points",
    );
    expect(boxes).toEqual([{ x0: 150, y0: 250, x1: 750, y1: 900 }]);
  });
});
