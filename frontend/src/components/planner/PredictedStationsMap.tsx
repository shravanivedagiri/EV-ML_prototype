import { useEffect, useRef } from "react";
import { Map as MapLibreMap, Marker } from "maplibre-gl";

import type { Charger, PredictedStation } from "../../types";
import { hasValidCoordinates } from "../../utils/chargerFilters";
import { getLightBasemapStyle } from "../../utils/mapStyle";
import { probabilityColor } from "../../utils/predictions";

const BENGALURU: [number, number] = [77.5946, 12.9716];
const BBMP = { minLat: 12.8334905, maxLat: 13.1426196, minLon: 77.4598797, maxLon: 77.7840639 };

interface PredictedStationsMapProps {
  predictions: PredictedStation[];
  chargers: Charger[];
  selectedId: string | null;
  checkedPoint: { latitude: number; longitude: number } | null;
  onSelect: (id: string) => void;
  onMapClick: (lat: number, lon: number) => void;
}

export function PredictedStationsMap({
  predictions,
  chargers,
  selectedId,
  checkedPoint,
  onSelect,
  onMapClick,
}: PredictedStationsMapProps) {
  const containerRef = useRef<HTMLDivElement>(null);
  const mapRef = useRef<MapLibreMap | null>(null);
  const predictionMarkers = useRef<Marker[]>([]);
  const chargerMarkers = useRef<Marker[]>([]);
  const checkedMarker = useRef<Marker | null>(null);
  const onSelectRef = useRef(onSelect);
  const onMapClickRef = useRef(onMapClick);
  useEffect(() => {
    onSelectRef.current = onSelect;
    onMapClickRef.current = onMapClick;
  }, [onSelect, onMapClick]);

  useEffect(() => {
    if (!containerRef.current) return;
    const map = new MapLibreMap({
      container: containerRef.current,
      style: getLightBasemapStyle(),
      center: BENGALURU,
      zoom: 10.6,
      maxBounds: [
        [77.38, 12.78],
        [77.86, 13.2],
      ],
      attributionControl: { compact: true },
    });
    mapRef.current = map;
    const observer = new ResizeObserver(() => map.resize());
    observer.observe(containerRef.current);
    map.on("click", (event) => {
      const target = event.originalEvent.target as HTMLElement | null;
      if (target?.closest("[data-prediction-id]")) return;
      const { lat, lng } = event.lngLat;
      if (lat >= BBMP.minLat && lat <= BBMP.maxLat && lng >= BBMP.minLon && lng <= BBMP.maxLon) {
        onMapClickRef.current(lat, lng);
      }
    });
    return () => {
      observer.disconnect();
      map.remove();
      mapRef.current = null;
    };
  }, []);

  useEffect(() => {
    const map = mapRef.current;
    if (!map) return;
    chargerMarkers.current.forEach((m) => m.remove());
    chargerMarkers.current = chargers.filter(hasValidCoordinates).map((c) => {
      const el = document.createElement("span");
      el.className = "block h-2 w-2 rounded-full border border-white bg-[#4F6F9F]/70";
      el.title = `Existing charger: ${c.name}`;
      return new Marker({ element: el }).setLngLat([c.longitude, c.latitude]).addTo(map);
    });
  }, [chargers]);

  useEffect(() => {
    const map = mapRef.current;
    if (!map) return;
    predictionMarkers.current.forEach((m) => m.remove());
    predictionMarkers.current = predictions.map((p) => {
      const el = document.createElement("button");
      el.type = "button";
      el.dataset.predictionId = p.id;
      const selected = p.id === selectedId;
      const size = selected ? 30 : 24;
      el.className = "block cursor-pointer border-none bg-transparent p-0";
      el.title = `${p.name} (${Math.round(p.probability * 100)}%)`;
      el.innerHTML = `<span style="display:flex;align-items:center;justify-content:center;width:${size}px;height:${size}px;border-radius:9999px;background:${probabilityColor(p.probability)};color:#fff;font:700 11px/1 ui-monospace,monospace;border:2px solid ${selected ? "#111827" : "#fff"};box-shadow:0 1px 3px rgba(0,0,0,.25)">${p.rank}</span>`;
      el.addEventListener("click", (event) => {
        event.stopPropagation();
        onSelectRef.current(p.id);
      });
      return new Marker({ element: el }).setLngLat([p.longitude, p.latitude]).addTo(map);
    });
  }, [predictions, selectedId]);

  useEffect(() => {
    const map = mapRef.current;
    if (!map) return;
    const selected = predictions.find((p) => p.id === selectedId);
    if (selected) {
      map.flyTo({ center: [selected.longitude, selected.latitude], zoom: 13.5, duration: 700 });
    }
  }, [selectedId, predictions]);

  useEffect(() => {
    const map = mapRef.current;
    checkedMarker.current?.remove();
    checkedMarker.current = null;
    if (!map || !checkedPoint) return;
    const el = document.createElement("span");
    el.className = "block h-4 w-4 rounded-full border-2 border-white bg-[#111827] shadow";
    checkedMarker.current = new Marker({ element: el }).setLngLat([checkedPoint.longitude, checkedPoint.latitude]).addTo(map);
  }, [checkedPoint]);

  return <div ref={containerRef} className="h-full w-full" />;
}
