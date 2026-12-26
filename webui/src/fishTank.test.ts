import { expect, test } from "vitest";
import { whoIsIn } from "./fishTank";

test("who is in the tank, counted and in people's words", () => {
  expect(whoIsIn(["koi", "koi", "koi", "4 minnow"])).toBe("3 koi and 4 minnows");
  expect(whoIsIn(["octopus", "lionfish", "tang", "6 chromis"])).toBe("an octopus, a lionfish, a tang and 6 chromis");
  expect(whoIsIn(["whale-shark", "moray", "9 lantern"])).toBe("a whale shark, a moray eel and 9 lanternfish");
  expect(whoIsIn(["goldfish", "goldfish", "goldfish"])).toBe("3 goldfish");
  expect(whoIsIn(["jellyfish"])).toBe("a jellyfish");
  expect(whoIsIn([])).toBe("");
});
