import type { BuildRecommendation } from "../types";

/** Marker / text colour for a build recommendation. */
export function recommendationColor(r: BuildRecommendation): string {
  return r === "BUILD A STATION" ? "#2F7D5B" : "#6B7A90";
}
