import { expect, test } from "vitest";
import { nextFrom, signInFor } from "../src/account/gate.ts";

const back = (address: string) => nextFrom(new URL(signInFor(address), "http://x").search);

test("signing in leads back to the address asked for", () => {
  for (const address of ["/nitt/", "/jobs/", "/jobs/?q=c%2B%2B&city=Pune&job=a+b"]) expect(back(address)).toBe(address);
});

test("it never leads out of Lynx, or back to itself", () => {
  for (const address of ["", "//evil.example/", "https://evil.example/jobs/", "/\\evil.example", "javascript:alert(1)", "/sign-in/", "/nitt/../x", "/jobsx/"]) {
    expect(back(address)).toBe("/jobs/");
  }
  expect(nextFrom("")).toBe("/jobs/");
});
