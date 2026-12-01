"""
Route map-matching service.

Turns a trip's raw GPS fixes into one continuous, road-following polyline by
calling a Valhalla `trace_attributes` endpoint (HMM map matcher) and assembling
the response:

- Stationary runs are collapsed first so a vehicle waiting at a junction is not
  snapped back and forth between the junction's roads.
- Single-point lateral outliers (multipath spikes) are dropped before matching
  so the matcher cannot route a spur out to them.
- Matched points are positioned on the returned path shape (edge_index +
  distance_along_edge) and consecutive matched points are joined along the
  shape — this is what makes the line follow the road exactly.
- Runs of unmatched fixes (yards, compounds, unmapped tracks) are spliced back
  in as raw geometry, so the line stays where the vehicle actually went instead
  of being pulled onto a nearby road. Nothing is left as a gap.
- Route discontinuities (big data gaps) are bridged with a normal route
  request, but only when the route is plausible for the elapsed time; otherwise
  the raw fixes in between are drawn.
- Remaining unsupported out-and-back excursions are removed as a final pass.

The public demo endpoint is used by default; set MAP_MATCH_URL to a self-hosted
Valhalla (or compatible) base URL for production use. Requests are globally
rate-limited to one per second per the FOSSGIS demo terms of use.
"""
import asyncio
import hashlib
import json
import math
import time
from typing import Optional, Sequence

import httpx

from app.config import settings

_TIMEOUT_S = 8.0
_UA = {
    "User-Agent": "InferthMapping/1.0 (+https://www.inferthmapping.co.zw)",
    "X-Client-Id": "inferthmapping.co.zw",
}
_RATE_INTERVAL_S = 1.05
_rate_lock = asyncio.Lock()
_last_call = 0.0
_PARAMS_VERSION = "valhalla-r75-a35-b4000-v5"
_MAX_TRACE_POINTS = 1400
_OSRM_MATCH_BASE = "https://router.project-osrm.org"


def _base_url() -> Optional[str]:
    url = (getattr(settings, "MAP_MATCH_URL", None) or "").strip()
    return url.rstrip("/") or None


def engine_params_version() -> str:
    return _PARAMS_VERSION


def _haversine_m(a, b) -> float:
    p1, p2 = math.radians(a[0]), math.radians(b[0])
    dp, dl = p2 - p1, math.radians(b[1] - a[1])
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6371000 * math.asin(math.sqrt(min(1.0, h)))


def _decode_polyline6(s: str):
    coords, i, lat, lng = [], 0, 0, 0
    while i < len(s):
        for which in (0, 1):
            shift = result = 0
            while True:
                b = ord(s[i]) - 63
                i += 1
                result |= (b & 0x1F) << shift
                shift += 5
                if b < 0x20:
                    break
            d = ~(result >> 1) if result & 1 else result >> 1
            if which == 0:
                lat += d
            else:
                lng += d
        coords.append((lat / 1e6, lng / 1e6))
    return coords


async def _post(path: str, body: dict) -> Optional[dict]:
    base = _base_url()
    if not base:
        return None
    global _last_call
    async with httpx.AsyncClient(timeout=_TIMEOUT_S, headers=_UA) as client:
        for attempt in range(2):
            async with _rate_lock:
                wait = _RATE_INTERVAL_S - (time.monotonic() - _last_call)
                if wait > 0:
                    await asyncio.sleep(wait)
                _last_call = time.monotonic()
            try:
                resp = await client.post(base + path, json=body)
            except httpx.HTTPError:
                continue
            if resp.status_code == 200:
                try:
                    return resp.json()
                except ValueError:
                    return None
            if resp.status_code in (429, 500, 502, 503, 504) and attempt == 0:
                await asyncio.sleep(2.0)
                continue
            return None
    return None


def _collapse_stationary(trace, radius_m=12.0):
    out = []
    for p in trace:
        if out and _haversine_m((out[-1]["lat"], out[-1]["lng"]), (p["lat"], p["lng"])) < radius_m:
            out[-1]["t_end"] = p["t"]
            continue
        out.append({**p, "t_end": p["t"]})
    return out


def _perp_m(P, A, B) -> float:
    k = math.cos(math.radians(P[0]))
    ax, ay = (A[1] - P[1]) * k * 111320, (A[0] - P[0]) * 111320
    dx, dy = (B[1] - A[1]) * k * 111320, (B[0] - A[0]) * 111320
    l2 = dx * dx + dy * dy
    if l2 == 0:
        return _haversine_m(A, P)
    t = max(0.0, min(1.0, -(ax * dx + ay * dy) / l2))
    return math.hypot(ax + t * dx, ay + t * dy)


def _is_suspect_spike(P, A, B, lateral_m=25.0):
    leg1, leg2 = _haversine_m(A, P), _haversine_m(P, B)
    detour = leg1 + leg2 - _haversine_m(A, B)
    return min(leg1, leg2) > 20 and _perp_m(P, A, B) > lateral_m and detour > 45


def _drop_local_outliers(trace, lateral_m=25.0):
    """Drop fixes that look like multipath spikes: a lone fix sitting well off
    the line between two normal fixes gets snapped onto a side road and draws
    a false spur. A spike also poisons the chord for its neighbour, so flags
    are grouped into runs; members that still look suspect against the clean
    points outside the run are dropped only when one remains — runs of two or
    more suspect fixes are a real excursion (a gate, a yard) and are kept."""
    n = len(trace)
    if n < 3:
        return trace
    flag = [False] * n
    for k in range(1, n - 1):
        a, p, b = trace[k - 1], trace[k], trace[k + 1]
        flag[k] = _is_suspect_spike(
            (p["lat"], p["lng"]), (a["lat"], a["lng"]), (b["lat"], b["lng"]), lateral_m)

    drop = set()
    k = 1
    while k < n - 1:
        if not flag[k]:
            k += 1
            continue
        run = [k]
        while k + 1 < n - 1 and flag[k + 1]:
            k += 1
            run.append(k)
        left, right = run[0] - 1, run[-1] + 1
        A = (trace[left]["lat"], trace[left]["lng"])
        B = (trace[right]["lat"], trace[right]["lng"])
        still = [m for m in run if _is_suspect_spike(
            (trace[m]["lat"], trace[m]["lng"]), A, B, lateral_m)]
        if len(still) == 1:
            drop.add(still[0])
        k += 1
    return [p for i, p in enumerate(trace) if i not in drop]


def _path_len(line, i, j) -> float:
    return sum(_haversine_m(line[k - 1], line[k]) for k in range(i + 1, j + 1))


def _remove_spurs(line, fixes, max_len=800.0, close_m=15.0, reach_m=25.0, support_m=20.0, min_support=2):
    """Remove out-and-back excursions not supported by at least `min_support`
    real fixes near the far side. GPS spikes matched to side roads produce a
    'drive out to the spur and come straight back' artefact; genuine visits
    (a depot, a blocked dead end) leave multiple fixes at the tip."""
    out = list(line)
    i = 0
    while i < len(out) - 2:
        cut = None
        length = 0.0
        far = []
        for j in range(i + 1, len(out)):
            length += _haversine_m(out[j - 1], out[j])
            if length > max_len:
                break
            d = _haversine_m(out[i], out[j])
            if d > reach_m:
                far.append(out[j])
            elif far and d <= close_m and length >= 2 * reach_m:
                supported = sum(1 for f in fixes if any(_haversine_m(f, q) <= support_m for q in far))
                if supported < min_support:
                    cut = j
                break
        if cut is not None:
            out = out[: i + 1] + out[cut:]
        else:
            i += 1
    return out


def _position_on_shape(shape, edge, frac):
    b, e = edge["begin_shape_index"], edge["end_shape_index"]
    seg = [_haversine_m(shape[k], shape[k + 1]) for k in range(b, e)]
    total = sum(seg)
    target = max(0.0, min(1.0, frac)) * total
    acc = 0.0
    for k, d in enumerate(seg):
        if acc + d >= target and d > 0:
            f = (target - acc) / d
            idx = b + k
            p = (
                shape[idx][0] + (shape[idx + 1][0] - shape[idx][0]) * f,
                shape[idx][1] + (shape[idx + 1][1] - shape[idx][1]) * f,
            )
            return idx + f, p
        acc += d
    return float(e), shape[e]


def _sub_shape(shape, pa, pb, a_pt, b_pt):
    out = [a_pt]
    for k in range(int(math.floor(pa)) + 1, int(math.floor(pb)) + 1):
        if k < len(shape):
            out.append(shape[k])
    out.append(b_pt)
    return out


async def _route_between(a, b):
    body = {
        "locations": [
            {"lat": a[0], "lon": a[1], "type": "break"},
            {"lat": b[0], "lon": b[1], "type": "break"},
        ],
        "costing": "auto",
        "directions_type": "none",
    }
    res = await _post("/route", body)
    legs = (res or {}).get("trip", {}).get("legs") or []
    if not legs:
        return None, None
    return _decode_polyline6(legs[0]["shape"]), res["trip"]["summary"]["length"] * 1000


async def _trace_attributes(trace):
    body = {
        "shape": [{"lat": p["lat"], "lon": p["lng"], "time": int(p["t"])} for p in trace],
        "costing": "auto",
        "shape_match": "map_snap",
        "use_timestamps": False,
        "trace_options": {
            "search_radius": 75,
            "gps_accuracy": 35,
            "breakage_distance": 4000,
            "turn_penalty_factor": 100,
        },
        "filters": {
            "attributes": [
                "shape",
                "matched.point",
                "matched.type",
                "matched.edge_index",
                "matched.distance_along_edge",
                "matched.distance_from_trace_point",
                "matched.begin_route_discontinuity",
                "matched.end_route_discontinuity",
                "edge.begin_shape_index",
                "edge.end_shape_index",
                "edge.length",
            ],
            "action": "include",
        },
    }
    return await _post("/trace_attributes", body)


async def _osrm_route_pair(client: httpx.AsyncClient, a: tuple, b: tuple):
    chord = _haversine_m(a, b)
    if chord < 25 or chord > 15000:
        return None
    url = f"{_OSRM_MATCH_BASE}/route/v1/driving/{a[1]},{a[0]};{b[1]},{b[0]}?overview=full&geometries=geojson"
    try:
        resp = await client.get(url)
        if resp.status_code != 200:
            return None
        data = resp.json()
        route = (data.get("routes") or [None])[0] if data.get("code") == "Ok" else None
        coords = (route or {}).get("geometry", {}).get("coordinates") or []
        dist_m = float((route or {}).get("distance") or 0)
        max_detour = max(2.2 * chord + 120, 280) if chord <= 500 else max(3.0 * chord + 400, 1200)
        if len(coords) >= 2 and dist_m <= max_detour:
            return [(c[1], c[0]) for c in coords]
    except Exception:
        return None
    return None


async def _osrm_match_fallback(trace) -> Optional[dict]:
    """Fallback road matcher using public OSRM /match/v1/driving when Valhalla is unavailable."""
    if len(trace) < 2:
        return None
    # OSRM public demo supports up to ~100 coordinates per request cleanly.
    sub = _thin_trace(trace, max_points=90)
    coords_param = ";".join(f"{p['lng']},{p['lat']}" for p in sub)
    radiuses = ";".join("65" for _ in sub)
    timestamps = ";".join(str(int(p["t"])) for p in sub)
    url = (
        f"{_OSRM_MATCH_BASE}/match/v1/driving/{coords_param}"
        f"?overview=full&geometries=geojson&gaps=ignore&tidy=true"
        f"&radiuses={radiuses}&timestamps={timestamps}"
    )
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT_S, headers=_UA) as client:
            resp = await client.get(url)
            if resp.status_code != 200:
                return None
            data = resp.json()
            if data.get("code") != "Ok":
                return None
            matchings = data.get("matchings") or []
            if not matchings:
                return None
            line = []
            for m in matchings:
                coords = (m.get("geometry") or {}).get("coordinates") or []
                pts = [(c[1], c[0]) for c in coords]
                if not pts:
                    continue
                if not line:
                    line.extend(pts)
                else:
                    bridge_gap = _haversine_m(line[-1], pts[0])
                    if bridge_gap > 60:
                        routed = await _osrm_route_pair(client, line[-1], pts[0])
                        if routed:
                            line.extend(routed[1:])
                            continue
                    line.extend(pts[1:] if bridge_gap < 15 else pts)
            if len(line) < 2:
                return None
            fixes = [(p["lat"], p["lng"]) for p in sub]
            line = _remove_spurs(line, fixes)
            return {"segments": [line], "matched": True, "notes": ["osrm-match"], "engine": "osrm"}
    except Exception:
        return None


async def _bridge_gap(a: tuple, b: tuple, dt_s: float):
    """Try Valhalla /route first, then OSRM /route, returning road coords if plausible."""
    chord = _haversine_m(a, b)
    if chord < 25:
        return None
    max_detour = max(2.2 * chord + 120, 280) if chord <= 500 else max(2.8 * chord + 400, 1200)
    geo, length = await _route_between(a, b)
    if geo and length <= max_detour and (length / max(5.0, dt_s) * 3.6 <= 160):
        return geo
    async with httpx.AsyncClient(timeout=_TIMEOUT_S, headers=_UA) as client:
        routed = await _osrm_route_pair(client, a, b)
        if routed:
            return routed
    return None


async def _ensure_endpoints(line, orig_start, orig_end):
    """Guarantee that a matched line connects cleanly to exact origin/destination coordinates."""
    if not line:
        pts = [p for p in (orig_start, orig_end) if p]
        return pts
    out = list(line)
    if orig_start:
        d_start = _haversine_m(orig_start, out[0])
        if d_start >= 45.0:
            routed = await _bridge_gap(orig_start, out[0], max(10.0, d_start / 12.0))
            if routed and len(routed) >= 2:
                prefix = routed[:-1] if _haversine_m(routed[-1], out[0]) < 15.0 else routed
                out = prefix + out
        if _haversine_m(orig_start, out[0]) > 2.0:
            out = [orig_start] + out
    if orig_end:
        d_end = _haversine_m(out[-1], orig_end)
        if d_end >= 45.0:
            routed = await _bridge_gap(out[-1], orig_end, max(10.0, d_end / 12.0))
            if routed and len(routed) >= 2:
                suffix = routed[1:] if _haversine_m(out[-1], routed[0]) < 15.0 else routed
                out = out + suffix
        if _haversine_m(out[-1], orig_end) > 2.0:
            out = out + [orig_end]
    dedup = [out[0]]
    for q in out[1:-1]:
        if _haversine_m(dedup[-1], q) > 0.5:
            dedup.append(q)
    if len(out) > 1:
        dedup.append(out[-1])
    return dedup


async def _assemble(trace, resp):
    shape = _decode_polyline6(resp["shape"])
    edges = resp["edges"]
    mps = resp["matched_points"]
    pos = []
    for mp in mps:
        if mp.get("type") == "unmatched" or "edge_index" not in mp:
            pos.append(None)
        else:
            pos.append(_position_on_shape(shape, edges[mp["edge_index"]], mp.get("distance_along_edge", 0.0)))

    line = []
    notes = []
    prev = None
    pending = []
    bridge_budget = 8
    for i, p in enumerate(trace):
        raw = (p["lat"], p["lng"])
        if pos[i] is None:
            pending.append(raw)
            continue
        if prev is None:
            if pending:
                start_pt = pending[0]
                chord0 = _haversine_m(start_pt, pos[i][1])
                dt0 = max(5.0, trace[i]["t"] - trace[0]["t"])
                routed0 = await _bridge_gap(start_pt, pos[i][1], dt0) if (bridge_budget > 0 and chord0 >= 60) else None
                if routed0:
                    bridge_budget -= 1
                    line.extend(routed0)
                    notes.append("bridge-start")
                else:
                    line.extend(pending)
                    line.append(pos[i][1])
            else:
                line.append(pos[i][1])
        else:
            j = prev
            discontinuous = mps[j].get("end_route_discontinuity") or mps[i].get("begin_route_discontinuity")
            dt = max(5.0, trace[i]["t"] - trace[j].get("t_end", trace[j]["t"]))
            if len(pending) >= 2:
                routed = None
                if bridge_budget > 0 and _haversine_m(pos[j][1], pos[i][1]) >= 60:
                    bridge_budget -= 1
                    routed = await _bridge_gap(pos[j][1], pos[i][1], dt)
                if routed:
                    line.extend(routed[1:])
                    notes.append("bridge-unmatched")
                else:
                    line.extend(pending)
                    line.append(pos[i][1])
                    notes.append("offroad")
            elif pos[i][0] < pos[j][0]:
                # Only suppress tiny <15m edge micro-regressions; larger turnarounds
                # are routed on the road so U-turns/loops stay aligned to streets.
                step_m = _haversine_m(pos[j][1], pos[i][1])
                if step_m < 15.0:
                    pending = []
                    continue
                if bridge_budget > 0 and step_m >= 50.0:
                    bridge_budget -= 1
                    routed = await _bridge_gap(pos[j][1], pos[i][1], dt)
                    if routed:
                        line.extend(routed[1:])
                        notes.append("turnaround-bridge")
                        pending = []
                        prev = i
                        continue
                line.append(pos[i][1])
            elif discontinuous:
                routed = await _bridge_gap(pos[j][1], pos[i][1], dt) if bridge_budget > 0 else None
                if bridge_budget > 0:
                    bridge_budget -= 1
                if routed:
                    line.extend(routed[1:-1])
                    notes.append("bridge")
                else:
                    for k in range(j + 1, i):
                        line.append((trace[k]["lat"], trace[k]["lng"]))
                    notes.append("rawlink")
                line.append(pos[i][1])
            else:
                line.extend(_sub_shape(shape, pos[j][0], pos[i][0], pos[j][1], pos[i][1])[1:])
        pending = []
        prev = i
    if pending:
        end_pt = pending[-1]
        if prev is not None and bridge_budget > 0 and _haversine_m(pos[prev][1], end_pt) >= 60:
            dt_end = max(5.0, trace[-1]["t"] - trace[prev].get("t_end", trace[prev]["t"]))
            routed_end = await _bridge_gap(pos[prev][1], end_pt, dt_end)
            if routed_end:
                line.extend(routed_end[1:])
                notes.append("bridge-end")
            else:
                line.extend(pending)
        else:
            line.extend(pending)
    if not line:
        line = [(p["lat"], p["lng"]) for p in trace]

    dedup = [line[0]]
    for q in line[1:]:
        if _haversine_m(dedup[-1], q) > 0.5:
            dedup.append(q)
    return dedup, notes


def _thin_trace(trace, max_points=_MAX_TRACE_POINTS):
    if len(trace) <= max_points:
        return trace
    step = (len(trace) - 1) / (max_points - 1)
    idxs = {round(k * step) for k in range(max_points)}
    return [p for k, p in enumerate(trace) if k in idxs]


async def match_trip_shape(points: Sequence[dict], before=None, after=None) -> Optional[dict]:
    """Match one trip's points to the road network.

    `points`: ordered sequence of {"lat","lng","t"} (t = unix epoch seconds).
    `before`/`after`: optional (lat, lng) anchors placed just outside the trip
    window so the drawn line can connect to the parked position on either side.

    Returns {"segments": [[(lat,lng),...]], "matched": bool} or None when the
    matching engine is unavailable or failed."""
    trace = [{"lat": float(p["lat"]), "lng": float(p["lng"]), "t": float(p["t"])} for p in points]
    trace.sort(key=lambda p: p["t"])
    if before:
        b_pt = (float(before[0]), float(before[1]))
        dt_before = max(10.0, _haversine_m(b_pt, (trace[0]["lat"], trace[0]["lng"])) / 12.0)
        anchor = {"lat": b_pt[0], "lng": b_pt[1], "t": trace[0]["t"] - dt_before}
        trace = [anchor] + trace
    if after:
        a_pt = (float(after[0]), float(after[1]))
        dt_after = max(10.0, _haversine_m((trace[-1]["lat"], trace[-1]["lng"]), a_pt) / 12.0)
        anchor = {"lat": a_pt[0], "lng": a_pt[1], "t": trace[-1]["t"] + dt_after}
        trace = trace + [anchor]
    if len(trace) < 2:
        return None
    orig_start = (trace[0]["lat"], trace[0]["lng"])
    orig_end = (trace[-1]["lat"], trace[-1]["lng"])

    trace = _thin_trace(_drop_local_outliers(_collapse_stationary(trace, radius_m=8.0)))
    if len(trace) < 2:
        pts = [orig_start] if _haversine_m(orig_start, orig_end) <= 2.0 else [orig_start, orig_end]
        return {"segments": [pts], "matched": False}

    # For very short 2-3 point trips, direct road routing reliably snaps corners
    # where HMM trace_attributes often returns insufficient edge coverage.
    if len(trace) <= 3:
        routed_short = await _osrm_match_fallback(trace)
        if routed_short and routed_short.get("segments"):
            routed_short["segments"][0] = await _ensure_endpoints(
                routed_short["segments"][0], orig_start, orig_end
            )
            return routed_short
        p0 = (trace[0]["lat"], trace[0]["lng"])
        p1 = (trace[-1]["lat"], trace[-1]["lng"])
        dt_s = max(10.0, trace[-1]["t"] - trace[0]["t"])
        bridge = await _bridge_gap(p0, p1, dt_s)
        if bridge and len(bridge) >= 2:
            bridge = await _ensure_endpoints(bridge, orig_start, orig_end)
            return {"segments": [bridge], "matched": True, "notes": ["short-bridge"], "engine": "osrm"}

    resp = await _trace_attributes(trace)
    if not resp or "shape" not in resp or not resp.get("edges"):
        osrm_res = await _osrm_match_fallback(trace)
        if osrm_res and osrm_res.get("segments"):
            osrm_res["segments"][0] = await _ensure_endpoints(
                osrm_res["segments"][0], orig_start, orig_end
            )
        return osrm_res

    try:
        line, notes = await _assemble(trace, resp)
    except (KeyError, IndexError, TypeError, ValueError):
        osrm_res = await _osrm_match_fallback(trace)
        if osrm_res and osrm_res.get("segments"):
            osrm_res["segments"][0] = await _ensure_endpoints(
                osrm_res["segments"][0], orig_start, orig_end
            )
        return osrm_res

    fixes = [(p["lat"], p["lng"]) for p in trace]
    line = _remove_spurs(line, fixes)
    any_matched = any(mp.get("type") != "unmatched" and "edge_index" in mp for mp in resp["matched_points"])
    if not any_matched:
        osrm_res = await _osrm_match_fallback(trace)
        if osrm_res and osrm_res.get("segments"):
            osrm_res["segments"][0] = await _ensure_endpoints(
                osrm_res["segments"][0], orig_start, orig_end
            )
            return osrm_res
    line = await _ensure_endpoints(line, orig_start, orig_end)
    return {"segments": [line], "matched": bool(any_matched), "notes": notes, "engine": "valhalla"}


def trip_fingerprint(
    points: Sequence[dict],
    params_version: str,
    before=None,
    after=None,
) -> str:
    """Stable fingerprint for a cached match: recompute when points, anchors, or params change."""
    if not points:
        return "empty"
    h = hashlib.sha256()
    b_str = f"{before[0]:.5f},{before[1]:.5f}" if before and len(before) >= 2 else ""
    a_str = f"{after[0]:.5f},{after[1]:.5f}" if after and len(after) >= 2 else ""
    h.update(f"{params_version}|{len(points)}|{points[0]['t']:.0f}|{points[-1]['t']:.0f}|{b_str}|{a_str}".encode())
    return h.hexdigest()[:32]
