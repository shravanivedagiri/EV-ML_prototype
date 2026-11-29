/** Marker / text colour for an ML station-prediction probability (0-1). */
export function probabilityColor(p: number): string {
  if (p >= 0.5) return "#2F7D5B";
  if (p >= 0.3) return "#B7863A";
  return "#6B7A90";
}
