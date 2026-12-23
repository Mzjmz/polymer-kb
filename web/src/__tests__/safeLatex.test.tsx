import { render } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import {
  formatUnitDisplayText,
  renderMathExpression,
  renderSafeLatex,
} from "../utils/safeLatex";

describe("formatUnitDisplayText", () => {
  it("normalizes plain unit notations without breaking LaTeX formulas", () => {
    expect(formatUnitDisplayText("密度 1.25 g/cm3，冲击 8.4 kJ/m2，温度 23 degC")).toBe(
      "密度 1.25 g/cm³，冲击 8.4 kJ/m²，温度 23 °C",
    );
    expect(formatUnitDisplayText("体积电阻率 1e14 Ohm*cm，范围 10\\~20")).toBe(
      "体积电阻率 1e14 Ω·cm，范围 10~20",
    );
    expect(formatUnitDisplayText("密度 g/cm^3 与 kJ/m^{2}")).toBe(
      "密度 g/cm³ 与 kJ/m²",
    );
    expect(formatUnitDisplayText("质量 $W_{1}$ 与浓度 $m_{MC1}$")).toBe(
      "质量 $W_{1}$ 与浓度 $m_{MC1}$",
    );
  });
});

describe("renderSafeLatex", () => {
  it("renders the exact Screenshot 1 paragraph with zero raw LaTeX tokens", () => {
    const sample =
      "称量不含/含微胶囊的预浸料质量分别为 $W_{1}$ 、$W_{2}$ 。由于本研究中环氧树脂中的微胶囊含量较低（ $\\leqslant$ 6.0%），不同微胶囊含量的环氧树脂的黏度变化不大，其对纤维布的浸润情况基本一致，因此，可通过下列公式近似计算该微胶囊预混浓度下复合材料中微胶囊的实际浓度（ $m_{MC1}$ ）:";

    const { container } = render(<>{renderSafeLatex(sample, "shot1")}</>);
    const text = container.textContent ?? "";

    expect(text).toContain("W1");
    expect(text).toContain("W2");
    expect(text).toContain("≤");
    expect(text).toContain("6.0%");
    expect(text).toContain("mMC1");
    expect(text).not.toContain("$W_{1}$");
    expect(text).not.toContain("$W_{2}$");
    expect(text).not.toContain("\\leqslant");
    expect(text).not.toContain("$m_{MC1}$");

    const subs = Array.from(container.querySelectorAll("sub")).map((el) => el.textContent);
    expect(subs).toEqual(["1", "2", "MC1"]);

    const vars = Array.from(container.querySelectorAll("var.math-var")).map((el) => el.textContent);
    expect(vars).toEqual(["W", "W", "m"]);

    const inlineSpans = container.querySelectorAll("span.math-inline");
    expect(inlineSpans.length).toBe(4);
    expect(inlineSpans[0].getAttribute("title")).toBe("$W_{1}$");
    expect(inlineSpans[2].getAttribute("title")).toBe("$\\leqslant$");
    expect(inlineSpans[3].getAttribute("title")).toBe("$m_{MC1}$");
  });

  it("renders display fractions, percentages, and aria-label", () => {
    const formula = "$$\\frac{W_2 - W_1}{W_2} \\times 100\\%$$";
    const { container } = render(<>{renderSafeLatex(formula, "frac")}</>);

    const display = container.querySelector("div.math-display");
    expect(display).not.toBeNull();
    expect(display?.getAttribute("role")).toBe("math");
    expect(display?.getAttribute("aria-label")).toBe(formula);

    const frac = display?.querySelector(".math-frac");
    expect(frac).not.toBeNull();
    expect(frac?.querySelector(".math-frac-num")?.textContent).toBe("W2 - W1");
    expect(frac?.querySelector(".math-frac-den")?.textContent).toBe("W2");
    expect(display?.textContent).toContain("× 100%");
  });

  it("renders square roots with and without optional index", () => {
    const { container } = render(
      <>{renderSafeLatex("$\\sqrt{x^2 + y^2}$ 和 $\\sqrt[3]{8}$", "root")}</>,
    );

    const sqrts = container.querySelectorAll(".math-sqrt");
    expect(sqrts.length).toBe(2);
    expect(sqrts[0].querySelector(".math-sqrt-idx")).toBeNull();
    expect(sqrts[0].querySelector(".math-sqrt-body")?.textContent).toBe("x2 + y2");
    expect(sqrts[0].querySelector("sup")?.textContent).toBe("2");

    expect(sqrts[1].querySelector(".math-sqrt-idx")?.textContent).toBe("3");
    expect(sqrts[1].querySelector(".math-sqrt-body")?.textContent).toBe("8");
  });

  it("renders Greek letters, chemical formulas, temperature degrees, and combined scripts", () => {
    const { container } = render(
      <>
        {renderSafeLatex(
          "$\\alpha$-晶型，$\\Delta H_m$，$\\mathrm{CO_2}$，$T_{\\mathrm{g}}$ = 150 $^{\\circ}\\mathrm{C}$，$x_i^2$，$10^{-3}$，$^{[1-3]}$",
          "chem",
        )}
      </>,
    );

    const text = container.textContent ?? "";
    expect(text).toContain("α-晶型");
    expect(text).toContain("Δ Hm");
    expect(text).toContain("CO2");
    expect(text).toContain("Tg");
    expect(text).toContain("°C");
    expect(text).not.toContain("\\circ");
    expect(text).not.toContain("\\mathrm");
    expect(container.querySelector(".math-rm")?.textContent).toBe("CO2");

    const scripts = container.querySelector(".math-scripts");
    expect(scripts).not.toBeNull();
    expect(scripts?.querySelector("sub")?.textContent).toBe("i");
    expect(scripts?.querySelector("sup")?.textContent).toBe("2");

    expect(text).toContain("10-3");
    expect(text).toContain("[1-3]");
  });

  it("renders formatting commands, delimiters, and spaces safely", () => {
    const { container } = render(
      <>
        {renderMathExpression(
          "\\left(\\mathbf{F} \\right) \\cdot \\overline{x} \\, \\hat{n} \\quad \\tilde{v} \\vec{r} \\geqslant 0",
          "fmt",
          false,
        )}
      </>,
    );

    expect(container.querySelector("strong")?.textContent).toBe("F");
    expect(container.querySelector(".math-overline")?.textContent).toBe("x");
    const text = container.textContent ?? "";
    expect(text).toContain("·");
    expect(text).toContain("n\u0302");
    expect(text).toContain("v\u0303");
    expect(text).toContain("r\u20D7");
    expect(text).toContain("≥ 0");
    expect(text).not.toContain("\\left");
    expect(text).not.toContain("\\right");
  });

  it("preserves currency prose, unclosed dollars, and escaped dollars literally", () => {
    const { container } = render(
      <>
        {renderSafeLatex(
          "Price is $50 to $100; lone $unclosed; escaped \\$100; costs $50 and $100.",
          "curr",
        )}
      </>,
    );

    expect(container.querySelector(".math-inline")).toBeNull();
    expect(container.textContent).toBe(
      "Price is $50 to $100; lone $unclosed; escaped $100; costs $50 and $100.",
    );
  });

  it("does not misparse inline math across blank lines", () => {
    const { container } = render(
      <>{renderSafeLatex("第一段 $a\n\n第二段 b$", "blank")}</>,
    );
    expect(container.querySelector(".math-inline")).toBeNull();
    expect(container.textContent).toContain("$a");
    expect(container.textContent).toContain("b$");
  });

  it("neutralizes XSS payloads inside math expressions strictly as text nodes", () => {
    const { container } = render(
      <>{renderSafeLatex("$<img src=x onerror=alert(1)>$", "xss")}</>,
    );

    expect(container.querySelector("img")).toBeNull();
    expect(container.querySelector("script")).toBeNull();
    expect(container.textContent).toContain("<img src=x onerror=alert(1)>");
  });

  it("terminates cleanly on deeply nested braces and unknown commands", () => {
    const deep = "${{{{{{{{{{x}}}}}}}}}}$";
    expect(() => render(<>{renderSafeLatex(deep, "deep")}</>)).not.toThrow();

    const { container } = render(
      <>{renderSafeLatex("$\\unknowncmd{z}$", "unk")}</>,
    );
    expect(container.textContent).toContain("\\unknowncmd");
    expect(container.textContent).toContain("z");
  });

  it("P2-1: does not misparse currency ranges/lists ($50~$100, $50;$100, $50k-$80k, $50–$100) as inline math", () => {
    const sample =
      "Ranges: $50~$100, $50;$100, $50k-$80k, $50–$100, $1.5M~$2.5M, $50/$100, $50～$100.";
    const { container } = render(<>{renderSafeLatex(sample, "p21")}</>);

    expect(container.querySelector(".math-inline")).toBeNull();
    expect(container.textContent).toBe(sample);

    // Ensure genuine math containing `=`, `^`, `_`, or LaTeX commands still parses.
    const { container: mathContainer } = render(
      <>{renderSafeLatex("$50=50$ 和 $2^3$ 和 $a_1$ 和 $50\\sim 100$", "p21-math")}</>,
    );
    expect(mathContainer.querySelectorAll(".math-inline").length).toBe(4);
  });

  it("P2-3: treats even backslash counts before $ as literal backslashes + math delimiter", () => {
    const { container } = render(
      <>{renderSafeLatex("\\\\$W_1$ 与 \\$100 与 \\\\\\$200", "p23-bs")}</>,
    );

    const inlineMaths = container.querySelectorAll(".math-inline");
    expect(inlineMaths.length).toBe(1);
    expect(inlineMaths[0].getAttribute("title")).toBe("$W_1$");
    expect(inlineMaths[0].querySelector("sub")?.textContent).toBe("1");
    expect(container.textContent).toBe("\\\\W1 与 $100 与 \\\\$200");
  });
});
