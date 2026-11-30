/**
 * Region focus and physical land loader for the Map layout: when locations are selected, the map is reprojected and
 * framed around their regions, with the rest of the world still drawn as context.
 */
import type { GeoPermissibleObjects, GeoProjection } from 'd3-geo';
import { geoRobinson } from 'd3-geo-projection';
import { feature } from 'topojson-client';
import type { GeometryCollection, Topology } from 'topojson-specification';
import type { LocationMapping } from '../../types';

type LonLat = [number, number];

/** What each region's map frames: [west, south, east, north] in degrees. Land outside it may still be drawn. */
const REGION_VIEWS: Record<string, [number, number, number, number]> = {
  Africa: [-20, -36, 60, 38],
  Asia: [25, -11, 150, 55],
  Europe: [-25, 34, 55, 71],
  Oceania: [110, -48, 180, -5],
  'North America': [-170, 7, -50, 72],
  'South America': [-82, -56, -34, 13],
};
const ALL_REGIONS = Object.keys(REGION_VIEWS);
const MAX_FOCUSED_REGIONS = 3; // more than this is close to the whole world, which the world map shows better

/** The regions to focus for the selected locations; [] means show the whole world. */
export function focusedRegions(selectedLocations: readonly string[], locationMapping: LocationMapping): string[] {
  if (selectedLocations.length === 0) return [];
  const regionOf = new Map(Object.values(locationMapping).map(c => [c.name, c.region]));
  const regions = [...new Set(selectedLocations.map(c => regionOf.get(c) ?? ''))];
  if (regions.some(r => !ALL_REGIONS.includes(r)) || regions.length > MAX_FOCUSED_REGIONS) return [];
  return regions.sort();
}

/** The middle of the shortest stretch of longitude holding every point, so a span across the 180° line stays whole. */
function centralLongitude(points: LonLat[]) {
  const lons = points.map(p => ((p[0] + 540) % 360) - 180).sort((x, y) => x - y);
  let gapEnd = 0, widest = lons[0] + 360 - lons[lons.length - 1];
  for (let i = 1; i < lons.length; i++) {
    if (lons[i] - lons[i - 1] > widest) { widest = lons[i] - lons[i - 1]; gapEnd = i; }
  }
  const start = lons[gapEnd];
  return start + (360 - widest) / 2;
}

/**
 * The world map's Robinson, re-centred on the regions' longitude (north stays up) and framed on their views plus
 * `selection`: whatever is selected must be in view, even if it lies outside its region's usual frame.
 */
export function regionProjection(regions: string[], extent: [[number, number], [number, number]], selection: LonLat[] = []): GeoProjection {
  const frame: LonLat[] = [...selection];
  for (const region of regions) {
    const [w, s, e, n] = REGION_VIEWS[region];
    for (let i = 0; i <= 8; i++) {
      const lon = w + ((e - w) * i) / 8;
      const lat = s + ((n - s) * i) / 8;
      frame.push([lon, s], [lon, n], [w, lat], [e, lat]);
    }
  }
  return geoRobinson().rotate([-centralLongitude(frame), 0]).fitExtent(extent, { type: 'MultiPoint', coordinates: frame });
}

/** Whether a point lies outside the given regions' usual frames (and so has to widen the map). */
export function outsideRegionViews(regions: string[], [lon, lat]: LonLat) {
  return !regions.some(region => {
    const [w, s, e, n] = REGION_VIEWS[region];
    return lon >= w && lon <= e && lat >= s && lat <= n;
  });
}

type WorldLandTopology = Topology<{ land: GeometryCollection }>;

// World land geometry: loaded once from the 50m physical-land topology on first use of the Map layout.
let landPromise: Promise<GeoPermissibleObjects> | null = null;
export function loadLand(): Promise<GeoPermissibleObjects> {
  landPromise ??= import('world-atlas/land-50m.json')
    .then(m => {
      const topo = (m.default ?? m) as unknown as WorldLandTopology;
      return feature(topo, topo.objects.land) as GeoPermissibleObjects;
    })
    .catch(err => {
      landPromise = null;
      throw err;
    });
  return landPromise;
}
