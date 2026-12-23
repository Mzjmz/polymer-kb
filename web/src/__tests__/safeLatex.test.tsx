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

  it("W8-06: renders whitelisted bare <sup>/<sub> tags inline alongside LaTeX math", () => {
    const sample =
      "复合材料研究<sup>1-5</sup>表明<sup>6</sup>，阻燃效率<sup>7</sup>与配方<sup>6,8</sup>有关；化学式 CO<sub>2</sub> 与质量 $W_{1}$。";
    const { container } = render(<>{renderSafeLatex(sample, "w806-sup")}</>);

    const sups = Array.from(container.querySelectorAll("sup.text-sup")).map((el) => el.textContent);
    expect(sups).toEqual(["1-5", "6", "7", "6,8"]);

    const subs = Array.from(container.querySelectorAll("sub.text-sub")).map((el) => el.textContent);
    expect(subs).toEqual(["2"]);

    const mathSub = container.querySelector(".math-inline sub");
    expect(mathSub?.textContent).toBe("1");

    expect(container.textContent).not.toContain("<sup>");
    expect(container.textContent).not.toContain("<sub>");
    expect(container.textContent).not.toContain("$W_{1}$");
  });

  it("W8-06: normalizes RSC/MinerU PUA and standard Unicode ligatures including wrapped <sup>", () => {
    const sample =
      "<sup>\ue104</sup>ammable <sup>\ue103</sup>ns o\ue09den \ue103lm \ue104ow \uf02a \ufb00 \ufb01 \ufb02 \ufb03 \ufb04 \ufb05 \ufb06";
    const { container } = render(<>{renderSafeLatex(sample, "w806-lig")}</>);

    expect(container.querySelector("sup")).toBeNull();
    expect(container.textContent).toBe("flammable fins often film flow * ff fi fl ffi ffl st st");

    // Case-insensitive whitespace-tolerant wrapped PUA ligature
    const { container: upperContainer } = render(
      <>{renderSafeLatex("<SUP> \ue104 </SUP>ame", "w806-lig-up")}</>,
    );
    expect(upperContainer.querySelector("sup")).toBeNull();
    expect(upperContainer.textContent).toBe("flame");
  });

  it("W8-06: unescapes Markdown \\* outside math spans", () => {
    const sample = "Octavio Fenollar \\* and double \\\\* kept and math $x^*$";
    const { container } = render(<>{renderSafeLatex(sample, "w806-star")}</>);

    expect(container.textContent).toBe("Octavio Fenollar * and double \\\\* kept and math x*");
  });

  it("W8-06: keeps non-whitelisted HTML and attributed <sup>/<sub> strictly escaped as text", () => {
    const sample =
      "<sup onclick=alert(1)>x</sup> <sub class=\"bad\">y</sub> <script>alert(1)</script> <img src=x onerror=alert(2)> <a href=\"https://evil.test\">link</a> <b>bold</b> <sup></sup> <sup>a<b>c</sup>";
    const { container } = render(<>{renderSafeLatex(sample, "w806-xss")}</>);

    expect(container.querySelector("sup")).toBeNull();
    expect(container.querySelector("sub")).toBeNull();
    expect(container.querySelector("script")).toBeNull();
    expect(container.querySelector("img")).toBeNull();
    expect(container.querySelector("a")).toBeNull();
    expect(container.querySelector("b")).toBeNull();
    expect(container.textContent).toBe(sample);
  });

  it("W8-06: renders display Equation (2) with \\tag{2} and \\tag*{...} cleanly", () => {
    const eq2 =
      "$$\nm _ {\\mathrm{MC1}} = \\frac {9 (W _ {2} - W _ {1})}{W _ {\\text {总}}} \\times 100 \\%\\tag{2}\n$$";
    const { container } = render(<>{renderSafeLatex(eq2, "w806-eq2")}</>);

    const display = container.querySelector("div.math-display.has-tag");
    expect(display).not.toBeNull();
    expect(display?.getAttribute("role")).toBe("math");
    expect(display?.getAttribute("aria-label")).toBe(eq2);

    const body = display?.querySelector(".math-display-body");
    const tag = display?.querySelector(".math-tag");
    expect(body).not.toBeNull();
    expect(tag?.textContent).toBe("(2)");

    const frac = body?.querySelector(".math-frac");
    expect(frac?.querySelector(".math-frac-num")?.textContent).toBe("9 (W2 - W1)");
    expect(frac?.querySelector(".math-frac-den")?.textContent).toBe("W总");
    expect(frac?.querySelector(".math-frac-den .math-rm")?.textContent).toBe("总");
    expect(body?.textContent).toContain("× 100 %");

    const rawText = container.textContent ?? "";
    expect(rawText).not.toContain("\\tag");
    expect(rawText).not.toContain("\\frac");
    expect(rawText).not.toContain("\\mathrm");
    expect(rawText).not.toContain("\\text");
    expect(rawText).not.toContain("$");

    // Starred \tag*{A} omits surrounding parentheses
    const { container: starredContainer } = render(
      <>{renderSafeLatex("$$E = mc^2 \\tag*{A}$$", "w806-tag-star")}</>,
    );
    expect(starredContainer.querySelector(".math-tag")?.textContent).toBe("A");
    expect(starredContainer.querySelector(".math-display-body")?.textContent).toBe("E = mc2");

    // Inline \tag{3} renders inline cleanly
    const { container: inlineContainer } = render(
      <>{renderSafeLatex("$E = mc^2 \\tag{3}$", "w806-tag-inline")}</>,
    );
    expect(inlineContainer.textContent).toContain("(3)");
    expect(inlineContainer.textContent).not.toContain("\\tag");
  });

  it("P1-6: does not misparse currency with inline <sup> tags ($50<sup>1</sup> to $100) as math", () => {
    const { container } = render(
      <>{renderSafeLatex("$50<sup>1</sup> to $100", "p16-curr-sup")}</>,
    );

    expect(container.querySelector(".math-inline")).toBeNull();
    const sup = container.querySelector("sup.text-sup");
    expect(sup?.textContent).toBe("1");
    expect(sup?.previousSibling?.textContent).toBe("$50");
    expect(sup?.nextSibling?.textContent).toBe(" to $100");
    expect(container.textContent).toBe("$501 to $100");

    // Also without whitespace before "to"
    const { container: tightContainer } = render(
      <>{renderSafeLatex("$50<sup>1</sup>to $100", "p16-curr-sup-tight")}</>,
    );
    expect(tightContainer.querySelector(".math-inline")).toBeNull();
    expect(tightContainer.querySelector("sup.text-sup")?.textContent).toBe("1");
    expect(tightContainer.textContent).toBe("$501to $100");
  });
});
