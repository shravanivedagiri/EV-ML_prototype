import { useMemo, useState } from "react";
import { BrainCircuit, Crosshair } from "lucide-react";

import { ChartCard } from "../../components/planner/ChartCard";
import { PredictedStationsMap } from "../../components/planner/PredictedStationsMap";
import { TopBar } from "../../components/planner/TopBar";
import { ScreenState } from "../../components/common/ScreenState";
import { useChargers } from "../../hooks/useApiData";
import { useAsync } from "../../hooks/useAsync";
import { getPredictedStations, predictStationAt } from "../../services/api";
import type { BuildRecommendation, PointPrediction, PredictionFeature } from "../../types";
import { getErrorMessage } from "../../utils/errors";
import { haversineKm } from "../../utils/geo";
import { recommendationColor } from "../../utils/predictions";

const LIMIT = 20;

// A free map click within this radius of an already-scored candidate pin is
// treated as "that pin", not a fresh prediction. Candidate scores are peaked
// around their exact coordinate (distance-to-charger/substation/POI features
// change fast over a few hundred metres), so without this a click a short
// way off a pin marked BUILD can land in a different, unfavourable feature
// neighbourhood and come back DO NOT BUILD — same spot visually, opposite
// answer, which reads as "Check any location" being broken.
const SNAP_KM = 0.15;

function categoryLabel(category: string): string {
  return category.replace(/_/g, " ");
}

function formatFeatureValue(feature: PredictionFeature): string {
  if (feature.key.endsWith("_km")) return `${feature.value.toFixed(2)} km`;
  if (feature.key.endsWith("_kv")) return `${feature.value.toFixed(0)} kV`;
  return feature.value.toFixed(0);
}

function RecommendationBadge({ value }: { value: BuildRecommendation }) {
  const color = recommendationColor(value);
  return (
    <span
      className="inline-block shrink-0 rounded-md border px-2 py-0.5 font-mono text-[10px] font-bold tracking-wide"
      style={{ color, borderColor: color }}
    >
      {value}
    </span>
  );
}

function PredictionMetrics({
  probability,
  features,
}: {
  probability: number;
  features: PredictionFeature[];
}) {
  return (
    <div className="space-y-2.5">
      <div>
        <div className="mb-1 flex items-center justify-between text-[11px] text-vo-muted">
          <span>Build probability</span>
          <span className="font-mono font-semibold text-vo-text">{Math.round(probability * 100)}%</span>
        </div>
        <div className="h-1.5 w-full overflow-hidden rounded-full bg-vo-bg">
          <div
            className="h-full rounded-full"
            style={{
              width: `${Math.round(probability * 100)}%`,
              background: probability >= 0.5 ? "#2F7D5B" : "#6B7A90",
            }}
          />
        </div>
      </div>
      <ul className="space-y-1">
        {features.map((f) => (
          <li key={f.key} className="flex items-center justify-between gap-3 text-[11px]">
            <span className="text-vo-muted">{f.label}</span>
            <span className="shrink-0 font-mono font-medium text-vo-text">{formatFeatureValue(f)}</span>
          </li>
        ))}
      </ul>
    </div>
  );
}

export function PlannerPredictionsPage() {
  const predictions = useAsync(() => getPredictedStations(LIMIT), []);
  const { data: chargers } = useChargers();

  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [checked, setChecked] = useState<PointPrediction | null>(null);
  const [checking, setChecking] = useState(false);
  const [checkError, setCheckError] = useState<string | null>(null);

  const selected = useMemo(
    () => predictions.data?.find((p) => p.id === selectedId) ?? null,
    [predictions.data, selectedId],
  );

  function handleMapClick(lat: number, lon: number) {
    // Reuse an already-scored candidate's own result when the click is
    // effectively on that pin, instead of recomputing for a slightly
    // different point and risking a mismatched answer. See SNAP_KM above.
    const nearby = (predictions.data ?? [])
      .map((p) => ({ p, km: haversineKm(lat, lon, p.latitude, p.longitude) }))
      .sort((a, b) => a.km - b.km)[0];
    if (nearby && nearby.km <= SNAP_KM) {
      setChecking(false);
      setCheckError(null);
      setChecked({
        latitude: nearby.p.latitude,
        longitude: nearby.p.longitude,
        probability: nearby.p.probability,
        predicted_station: nearby.p.recommendation === "BUILD A STATION",
        recommendation: nearby.p.recommendation,
        nearest_charger_km: nearby.p.nearest_charger_km,
        already_served: false,
        key_features: nearby.p.key_features,
      });
      return;
    }

    setChecking(true);
    setCheckError(null);
    predictStationAt(lat, lon)
      .then(setChecked)
      .catch((err: unknown) => {
        setChecked(null);
        setCheckError(getErrorMessage(err));
      })
      .finally(() => setChecking(false));
  }

  return (
    <div className="min-h-screen bg-vo-bg pb-12 text-vo-text">
      <TopBar title="Predicted Stations" />
      <div className="mx-auto max-w-7xl space-y-6 px-6 py-6">
        <div>
          <h1 className="flex items-center space-x-2 text-xl font-bold text-vo-text">
            <BrainCircuit className="h-5 w-5 text-vo-accent" />
            <span>New Charging Station Recommendations</span>
          </h1>
          <p className="mt-0.5 max-w-3xl text-xs text-vo-muted">
            Pick a listed site or click anywhere on the map to see whether a new charging station should be built there.
          </p>
        </div>

        <div className="grid gap-6 lg:grid-cols-[minmax(0,1fr)_380px]">
          <section className="overflow-hidden rounded-2xl border border-vo-border bg-vo-surface">
            <div className="flex items-center justify-between px-5 pb-3 pt-4">
              <div>
                <h2 className="text-[14px] font-semibold text-vo-text">Recommendation map</h2>
                <p className="mt-0.5 text-[11px] text-vo-muted">
                  Numbered pins are candidate sites, small dots are existing chargers. Click anywhere to check that point.
                </p>
              </div>
              <div className="flex items-center gap-3 text-[11px] text-vo-muted">
                {(["BUILD A STATION", "DO NOT BUILD A STATION"] as const).map((r) => (
                  <span key={r} className="flex items-center gap-1">
                    <span className="h-2.5 w-2.5 rounded-full" style={{ background: recommendationColor(r) }} />
                    {r === "BUILD A STATION" ? "Build" : "Do not build"}
                  </span>
                ))}
              </div>
            </div>
            <div className="h-[520px]">
              <PredictedStationsMap
                predictions={predictions.data ?? []}
                chargers={chargers ?? []}
                selectedId={selectedId}
                checkedPoint={checked}
                onSelect={setSelectedId}
                onMapClick={handleMapClick}
              />
            </div>
          </section>

          <section className="flex max-h-[600px] flex-col rounded-2xl border border-vo-border bg-vo-surface">
            <div className="px-5 pb-3 pt-4">
              <h2 className="text-[14px] font-semibold text-vo-text">Candidate sites</h2>
              <p className="mt-0.5 text-[11px] text-vo-muted">Sites without a nearby charger, at least 1 km apart</p>
            </div>
            <div className="vo-scroll min-h-0 flex-1 overflow-auto px-3 pb-3">
              <ScreenState
                loading={predictions.loading}
                error={predictions.error}
                empty={!predictions.loading && (predictions.data?.length ?? 0) === 0}
                emptyMessage="No candidate sites available."
              >
                <ul className="space-y-1.5">
                  {(predictions.data ?? []).map((p) => (
                    <li key={p.id}>
                      <button
                        type="button"
                        onClick={() => setSelectedId(p.id)}
                        className={`w-full rounded-xl border px-3 py-2.5 text-left transition-colors ${
                          p.id === selectedId
                            ? "border-vo-accent/40 bg-vo-bg"
                            : "border-transparent hover:border-vo-border hover:bg-vo-bg"
                        }`}
                      >
                        <p className="truncate text-xs font-semibold text-vo-text">
                          <span className="mr-1.5 font-mono text-vo-muted">{p.rank}.</span>
                          {p.name}
                        </p>
                        <div className="mt-1 flex items-center justify-between gap-3">
                          <span className="text-[11px] capitalize text-vo-muted">{categoryLabel(p.category)}</span>
                          <RecommendationBadge value={p.recommendation} />
                        </div>
                      </button>
                    </li>
                  ))}
                </ul>
              </ScreenState>
            </div>
          </section>
        </div>

        <div className="grid gap-6 lg:grid-cols-2">
          <ChartCard title={selected ? selected.name : "Selected site"} meta="RECOMMENDATION">
            {selected ? (
              <div className="space-y-3">
                <p className="text-xs capitalize text-vo-soft">
                  {categoryLabel(selected.category)} at {selected.latitude.toFixed(4)}, {selected.longitude.toFixed(4)}
                </p>
                <RecommendationBadge value={selected.recommendation} />
                <PredictionMetrics probability={selected.probability} features={selected.key_features} />
              </div>
            ) : (
              <p className="text-xs text-vo-muted">Pick a site from the list or the map.</p>
            )}
          </ChartCard>

          <ChartCard title="Check any location" meta="CLICK ON THE MAP">
            {checking ? (
              <p className="text-xs text-vo-muted">Checking location…</p>
            ) : checkError ? (
              <p className="text-xs text-vo-red">{checkError}</p>
            ) : checked ? (
              <div className="space-y-3">
                <div className="flex items-center gap-2 text-xs text-vo-soft">
                  <Crosshair className="h-3.5 w-3.5" />
                  <span>
                    {checked.latitude.toFixed(4)}, {checked.longitude.toFixed(4)}
                  </span>
                </div>
                <RecommendationBadge value={checked.recommendation} />
                {checked.already_served ? (
                  <p className="text-[11px] text-vo-muted">
                    Within {checked.nearest_charger_km?.toFixed(2)} km of an existing charger — already served.
                  </p>
                ) : null}
                <PredictionMetrics probability={checked.probability} features={checked.key_features} />
              </div>
            ) : (
              <p className="text-xs text-vo-muted">Click anywhere inside Bengaluru on the map to get a recommendation.</p>
            )}
          </ChartCard>
        </div>
      </div>
    </div>
  );
}
