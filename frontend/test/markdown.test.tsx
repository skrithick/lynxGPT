import { renderToStaticMarkup } from "react-dom/server";
import { expect, test } from "vitest";
import { Markdown } from "../src/lib/markdown.tsx";

const html = (source: string, cite?: (n: number) => string | null) =>
  renderToStaticMarkup(<Markdown source={source} cite={cite} />);

test("headings, lists, paragraphs and bold", () => {
  expect(html("# Fees\nPay **now**\nor later\n\n- a\n\n- b\n3. c")).toBe(
    "<h3>Fees</h3><p>Pay <strong>now</strong> or later</p><ul><li>a</li><li>b</li></ul><ol start=\"3\"><li>c</li></ol>");
});

test("HTML in a text stays text", () => {
  const out = html('<img src=x onerror="alert(1)"> <script>x</script>');
  expect(out).not.toMatch(/<(img|script)/);
  expect(out).toContain("&lt;script&gt;");
});

test("only web links are links", () => {
  expect(html("[a](https://nitt.edu/x)")).toContain('href="https://nitt.edu/x"');
  expect(html("see https://nitt.edu/x.")).toContain('href="https://nitt.edu/x"');
  expect(html("[a](javascript:alert(1)) [b](data:text/html,x)")).not.toContain("href");
});

test("a citation may be replaced, an unknown one stays", () => {
  const out = html("so [1] and [9]", (n) => (n === 1 ? "ONE" : null));
  expect(out).toContain("ONE");
  expect(out).toContain("[9]");
});
