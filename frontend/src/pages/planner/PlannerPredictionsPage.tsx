import { useMemo, useState } from "react";
import { BrainCircuit, Crosshair } from "lucide-react";

import { ChartCard } from "../../components/planner/ChartCard";
import { PredictedStationsMap } from "../../components/planner/PredictedStationsMap";
import { TopBar } from "../../components/planner/TopBar";
import { ScreenState } from "../../components/common/ScreenState";
import { useChargers } from "../../hooks/useApiData";
import { useAsync } from "../../hooks/useAsync";
import { getPredictedStations, getStationModelInfo, predictStationAt } from "../../services/api";
import type { PointPrediction, PredictionFeature } from "../../types";
import { getErrorMessage } from "../../utils/errors";
import { probabilityColor } from "../../utils/predictions";

const LIMIT = 20;

const MODEL_LABEL: Record<string, string> = {
  logistic_regression: "Logistic regression",
  random_forest: "Random forest",
  gradient_boosting: "Gradient boosting",
};

function pct(value: number): string {
  return `${Math.round(value * 100)}%`;
}

function formatFeature(f: PredictionFeature): string {
  if (f.key.startsWith("dist_")) return `${f.value.toFixed(2)} km`;
  if (f.key === "nearest_substation_kv") return f.value > 0 ? `${f.value.toFixed(0)} kV` : "Unknown";
  return f.value.toFixed(0);
}

function categoryLabel(category: string): string {
  return category.replace(/_/g, " ");
}

function FeatureList({ features }: { features: PredictionFeature[] }) {
  return (
    <dl className="grid grid-cols-2 gap-x-4 gap-y-2 text-xs">
      {features.map((f) => (
        <div key={f.key}>
          <dt className="text-vo-muted">{f.label}</dt>
          <dd className="font-mono font-semibold text-vo-text">{formatFeature(f)}</dd>
        </div>
      ))}
    </dl>
  );
}

export function PlannerPredictionsPage() {
  const predictions = useAsync(() => getPredictedStations(LIMIT), []);
  const modelInfo = useAsync(() => getStationModelInfo(), []);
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

  const info = modelInfo.data;
  const topImportance = (info?.feature_importance ?? []).filter((f) => f.importance > 0).slice(0, 8);
  const maxImportance = Math.max(0.0001, ...topImportance.map((f) => f.importance));

  return (
    <div className="min-h-screen bg-vo-bg pb-12 text-vo-text">
      <TopBar title="Predicted Stations" />
      <div className="mx-auto max-w-7xl space-y-6 px-6 py-6">
        <div>
          <h1 className="flex items-center space-x-2 text-xl font-bold text-vo-text">
            <BrainCircuit className="h-5 w-5 text-vo-accent" />
            <span>ML Charging Station Prediction</span>
          </h1>
          <p className="mt-0.5 max-w-3xl text-xs text-vo-muted">
            A model trained on where Bengaluru's public chargers already exist (OpenChargeMap), using only the
            surroundings of each location: nearby POIs, metro and bus stations, substations and locality density.
            Listed sites have no charger within 1 km but look like places that usually get one.
          </p>
        </div>

        <ScreenState loading={modelInfo.loading} error={modelInfo.error}>
          {info ? (
            <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
              {[
                { label: "Test ROC-AUC", value: info.test_roc_auc.toFixed(3), hint: "Ranking quality on held-out areas" },
                { label: "Precision", value: pct(info.test_precision), hint: "Predicted stations that were real" },
                { label: "Recall", value: pct(info.test_recall), hint: "Real stations the model found" },
                { label: "F1 score", value: info.test_f1.toFixed(3), hint: `Threshold 0.5, ${info.n_test} test samples` },
              ].map((m) => (
                <article key={m.label} className="rounded-2xl border border-vo-border bg-vo-surface px-5 py-4">
                  <p className="text-[12px] text-vo-muted">{m.label}</p>
                  <p className="mt-2 font-mono text-[28px] font-semibold leading-none text-vo-text">{m.value}</p>
                  <p className="mt-2 text-[11px] text-vo-muted">{m.hint}</p>
                </article>
              ))}
            </div>
          ) : null}
        </ScreenState>

        <div className="grid gap-6 lg:grid-cols-[minmax(0,1fr)_380px]">
          <section className="overflow-hidden rounded-2xl border border-vo-border bg-vo-surface">
            <div className="flex items-center justify-between px-5 pb-3 pt-4">
              <div>
                <h2 className="text-[14px] font-semibold text-vo-text">Prediction map</h2>
                <p className="mt-0.5 text-[11px] text-vo-muted">
                  Numbered pins are predictions, small dots are existing chargers. Click anywhere to score that point.
                </p>
              </div>
              <div className="flex items-center gap-3 text-[11px] text-vo-muted">
                {[
                  { c: probabilityColor(0.6), l: "50%+" },
                  { c: probabilityColor(0.4), l: "30-50%" },
                  { c: probabilityColor(0.1), l: "<30%" },
                ].map((x) => (
                  <span key={x.l} className="flex items-center gap-1">
                    <span className="h-2.5 w-2.5 rounded-full" style={{ background: x.c }} />
                    {x.l}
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
              <h2 className="text-[14px] font-semibold text-vo-text">Top predicted sites</h2>
              <p className="mt-0.5 text-[11px] text-vo-muted">Unserved candidate sites, at least 1 km apart</p>
            </div>
            <div className="vo-scroll min-h-0 flex-1 overflow-auto px-3 pb-3">
              <ScreenState
                loading={predictions.loading}
                error={predictions.error}
                empty={!predictions.loading && (predictions.data?.length ?? 0) === 0}
                emptyMessage="No predictions available."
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
                        <div className="flex items-start justify-between gap-3">
                          <div className="min-w-0">
                            <p className="truncate text-xs font-semibold text-vo-text">
                              <span className="mr-1.5 font-mono text-vo-muted">{p.rank}.</span>
                              {p.name}
                            </p>
                            <p className="mt-0.5 text-[11px] text-vo-muted">
                              <span className="capitalize">{categoryLabel(p.category)}</span>
                              {p.nearest_charger_km != null ? ` · nearest charger ${p.nearest_charger_km.toFixed(1)} km` : ""}
                            </p>
                          </div>
                          <span
                            className="shrink-0 font-mono text-xs font-bold"
                            style={{ color: probabilityColor(p.probability) }}
                          >
                            {pct(p.probability)}
                          </span>
                        </div>
                        <div className="mt-2 h-1 overflow-hidden rounded-full bg-vo-border">
                          <div
                            className="h-full rounded-full"
                            style={{ width: pct(p.probability), background: probabilityColor(p.probability) }}
                          />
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
          <ChartCard title={selected ? selected.name : "Selected site"} meta="WHY THE MODEL SCORED IT">
            {selected ? (
              <div className="space-y-3">
                <p className="text-xs text-vo-soft">
                  Predicted probability{" "}
                  <span className="font-mono font-bold" style={{ color: probabilityColor(selected.probability) }}>
                    {pct(selected.probability)}
                  </span>
                  , {categoryLabel(selected.category)} at {selected.latitude.toFixed(4)}, {selected.longitude.toFixed(4)}.
                </p>
                <FeatureList features={selected.key_features} />
              </div>
            ) : (
              <p className="text-xs text-vo-muted">Pick a site from the list or the map.</p>
            )}
          </ChartCard>

          <ChartCard title="Check any location" meta="CLICK ON THE MAP">
            {checking ? (
              <p className="text-xs text-vo-muted">Scoring location…</p>
            ) : checkError ? (
              <p className="text-xs text-vo-red">{checkError}</p>
            ) : checked ? (
              <div className="space-y-3">
                <div className="flex items-center gap-2 text-xs text-vo-soft">
                  <Crosshair className="h-3.5 w-3.5" />
                  <span>
                    {checked.latitude.toFixed(4)}, {checked.longitude.toFixed(4)}:{" "}
                    <span className="font-mono font-bold" style={{ color: probabilityColor(checked.probability) }}>
                      {pct(checked.probability)}
                    </span>{" "}
                    {checked.predicted_station ? "predicted station location" : "not predicted as a station location"}
                    {checked.already_served && checked.nearest_charger_km != null
                      ? `, already served (charger ${checked.nearest_charger_km.toFixed(2)} km away)`
                      : ""}
                  </span>
                </div>
                <FeatureList features={checked.key_features} />
              </div>
            ) : (
              <p className="text-xs text-vo-muted">Click anywhere inside Bengaluru on the map to get a prediction.</p>
            )}
          </ChartCard>
        </div>

        {info ? (
          <div className="grid gap-6 lg:grid-cols-2">
            <ChartCard title="Feature importance" meta="PERMUTATION, DROP IN TEST ROC-AUC">
              <ul className="space-y-2">
                {topImportance.map((f) => (
                  <li key={f.feature} className="text-xs">
                    <div className="flex justify-between text-vo-soft">
                      <span>{f.label}</span>
                      <span className="font-mono">{f.importance.toFixed(3)}</span>
                    </div>
                    <div className="mt-1 h-1.5 overflow-hidden rounded-full bg-vo-border">
                      <div
                        className="h-full rounded-full bg-[#4F6F9F]"
                        style={{ width: `${(f.importance / maxImportance) * 100}%` }}
                      />
                    </div>
                  </li>
                ))}
              </ul>
            </ChartCard>

            <ChartCard title="Model training" meta={`SELECTED: ${(MODEL_LABEL[info.model_name] ?? info.model_name).toUpperCase()}`}>
              <div className="space-y-4 text-xs">
                <table className="w-full text-left">
                  <thead>
                    <tr className="border-b border-vo-border font-mono uppercase text-vo-muted">
                      <th className="pb-2 font-semibold">Model</th>
                      <th className="pb-2 font-semibold">Spatial CV ROC-AUC</th>
                    </tr>
                  </thead>
                  <tbody className="text-vo-soft">
                    {Object.entries(info.cv_results).map(([name, r]) => (
                      <tr key={name} className={name === info.model_name ? "font-semibold text-vo-text" : ""}>
                        <td className="py-1.5">{MODEL_LABEL[name] ?? name}</td>
                        <td className="py-1.5 font-mono">
                          {r.mean_roc_auc.toFixed(3)} ± {r.std_roc_auc.toFixed(3)}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
                <div className="grid grid-cols-2 gap-3 text-vo-soft">
                  <p>
                    Samples: <span className="font-mono text-vo-text">{info.n_samples}</span> ({info.n_positive} real
                    chargers, {info.n_negative} negatives)
                  </p>
                  <p>
                    Split: <span className="font-mono text-vo-text">{info.n_train}</span> train /{" "}
                    <span className="font-mono text-vo-text">{info.n_test}</span> test by area
                  </p>
                  <p>
                    Confusion: TP {info.confusion_matrix.tp}, FP {info.confusion_matrix.fp}, FN{" "}
                    {info.confusion_matrix.fn}, TN {info.confusion_matrix.tn}
                  </p>
                  <p>Trained {new Date(info.trained_at).toLocaleDateString()}</p>
                </div>
              </div>
            </ChartCard>
          </div>
        ) : null}
      </div>
    </div>
  );
}
