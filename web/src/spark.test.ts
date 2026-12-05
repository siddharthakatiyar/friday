import { describe, expect, it } from "vitest";
import { bucketize, normalize } from "./sparkMath";

describe("activity sparkline", () => {
  it("counts events into equal buckets and ignores what is out of range", () => {
    expect(bucketize([0, 1, 9, 10, 25, -5], 5, 0, 10)).toEqual([2, 0, 0, 0, 2]);
    expect(bucketize([1, 2], 3, 5, 5)).toEqual([0, 0, 0]);
    expect(bucketize([], 0, 0, 10)).toEqual([]);
  });
  it("scales to the busiest bucket and leaves silence at zero", () => {
    expect(normalize([1, 2, 4])).toEqual([0.25, 0.5, 1]);
    expect(normalize([0, 0])).toEqual([0, 0]);
  });
});
