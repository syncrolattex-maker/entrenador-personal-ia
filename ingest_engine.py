"""
ingest_engine.py — Multi-device canonical ingestion and pure-Python parsers (.fit, .tcx, .gpx).
Zero external dependencies (Vercel-safe).
"""
import hashlib
import math
import struct
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple


SOURCE_PRIORITY_MAP: Dict[str, int] = {
    "garmin": 100,
    "fit": 95,
    "polar": 90,
    "coros": 90,
    "suunto": 90,
    "wahoo": 90,
    "apple": 80,
    "tcx": 80,
    "intervals": 70,
    "gpx": 60,
    "strava": 40,
    "manual": 20,
}

FIT_EPOCH_UTC = datetime(1989, 12, 31, 0, 0, 0, tzinfo=timezone.utc)

FIT_BASE_TYPES: Dict[int, Tuple[str, int, Any]] = {
    0x00: ("B", 1, 0xFF),      # enum
    0x01: ("b", 1, 0x7F),      # sint8
    0x02: ("B", 1, 0xFF),      # uint8
    0x83: ("h", 2, 0x7FFF),    # sint16
    0x84: ("H", 2, 0xFFFF),    # uint16
    0x85: ("i", 4, 0x7FFFFFFF),  # sint32
    0x86: ("I", 4, 0xFFFFFFFF),  # uint32
    0x07: ("s", 1, 0),         # string
    0x88: ("f", 4, None),      # float32
    0x89: ("d", 8, None),      # float64
    0x0A: ("B", 1, 0x00),      # uint8z
    0x8B: ("H", 2, 0x0000),    # uint16z
    0x8C: ("I", 4, 0x00000000),  # uint32z
    0x0D: ("B", 1, 0xFF),      # byte
}

FIT_MANUFACTURERS: Dict[int, str] = {
    1: "Garmin",
    7: "Polar",
    15: "Wahoo",
    23: "Suunto",
    32: "Wahoo",
    255: "Development",
    281: "Apple",
    294: "Coros",
}

FIT_SPORTS: Dict[int, str] = {
    0: "Otro",
    1: "Carrera",
    2: "Ciclismo",
    5: "Natación",
    11: "Senderismo",
    17: "Senderismo",
    20: "Fuerza",
}


def get_source_priority(source_name: Optional[str]) -> int:
    """Returns canonical source priority so higher-fidelity telemetry is never overwritten by lower-fidelity feeds."""
    s = str(source_name or "").strip().lower()
    if not s:
        return 50
    for key, prio in SOURCE_PRIORITY_MAP.items():
        if key in s:
            return prio
    return 50


def should_enrich_existing(existing_source: Optional[str], incoming_source: Optional[str]) -> bool:
    """True when incoming source has >= priority than existing source."""
    return get_source_priority(incoming_source) >= get_source_priority(existing_source)


def map_canonical_sport(raw_sport: Optional[str]) -> str:
    """Normalizes multi-vendor sport strings to AaronFit canonical sport categories."""
    s = str(raw_sport or "").strip().lower()
    if any(k in s for k in ("run", "trail", "treadmill", "carrera", "maraton", "jog")):
        return "Carrera"
    if any(k in s for k in ("cycl", "bik", "ride", "ciclismo", "spinning", "gravel", "mtb")):
        return "Ciclismo"
    if any(k in s for k in ("strength", "weight", "fuerza", "crossfit", "gym")):
        return "Fuerza"
    if any(k in s for k in ("swim", "natacion", "natación", "pool")):
        return "Natación"
    if any(k in s for k in ("hik", "walk", "senderismo", "trek", "mountaineering")):
        return "Senderismo"
    return "Otro"


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def _parse_iso_dt(val: Optional[str]) -> Optional[datetime]:
    if not val:
        return None
    txt = str(val).strip()
    if txt.endswith("Z"):
        txt = txt[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(txt)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _build_stream_from_trackpoints(points: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Builds polyline, splits, HR zones, elevation gain/loss, and chart_series from normalized trackpoints."""
    polyline: List[List[float]] = []
    chart_dist: List[float] = []
    chart_elev: List[Optional[float]] = []
    chart_hr: List[Optional[int]] = []
    chart_pace: List[Optional[float]] = []
    chart_speed: List[Optional[float]] = []
    chart_time: List[float] = []
    chart_cad: List[Optional[int]] = []
    chart_temp: List[Optional[float]] = []
    chart_power: List[Optional[float]] = []

    hr_counts = [0, 0, 0, 0, 0]
    hr_vals: List[int] = []
    cad_vals: List[int] = []
    pwr_vals: List[float] = []
    temp_vals: List[float] = []

    splits: List[Dict[str, Any]] = []
    current_km = 1
    split_start_t = 0.0
    split_hrs: List[int] = []
    split_elev_start: Optional[float] = None

    cum_dist_m = 0.0
    prev_lat: Optional[float] = None
    prev_lon: Optional[float] = None
    prev_t_s: Optional[float] = None
    prev_ele: Optional[float] = None
    elev_gain = 0.0
    elev_loss = 0.0
    last_ele: Optional[float] = None
    last_t_s = 0.0

    for pt in points:
        lat = pt.get("lat")
        lon = pt.get("lon")
        ele = pt.get("ele")
        t_s = pt.get("time_s")
        hr = pt.get("hr")
        cad = pt.get("cad")
        pwr = pt.get("pwr")
        temp = pt.get("temp")
        d_m = pt.get("dist_m")
        spd = pt.get("speed_mps")

        if lat is not None and lon is not None:
            polyline.append([round(float(lat), 6), round(float(lon), 6)])

        if d_m is not None:
            cum_dist_m = max(cum_dist_m, float(d_m))
        elif lat is not None and lon is not None and prev_lat is not None and prev_lon is not None:
            step_m = _haversine_m(prev_lat, prev_lon, float(lat), float(lon))
            if step_m < 5000.0:
                cum_dist_m += step_m

        if t_s is None:
            t_s = last_t_s + 1.0 if chart_time else 0.0
        t_s = float(t_s)

        if spd is None and prev_t_s is not None and t_s > prev_t_s and d_m is None and lat is not None and prev_lat is not None:
            step_m = _haversine_m(prev_lat, prev_lon, float(lat), float(lon))
            if step_m < 5000.0:
                spd = step_m / (t_s - prev_t_s)

        if ele is not None:
            ele = float(ele)
            if prev_ele is not None:
                diff = ele - prev_ele
                if diff > 0:
                    elev_gain += diff
                elif diff < 0:
                    elev_loss += abs(diff)
            prev_ele = ele
            last_ele = ele
            if split_elev_start is None:
                split_elev_start = ele

        if hr is not None and hr > 35:
            hr_i = int(round(hr))
            hr_vals.append(hr_i)
            split_hrs.append(hr_i)
            if hr_i < 125:
                hr_counts[0] += 1
            elif hr_i < 145:
                hr_counts[1] += 1
            elif hr_i < 160:
                hr_counts[2] += 1
            elif hr_i < 175:
                hr_counts[3] += 1
            else:
                hr_counts[4] += 1

        if cad is not None and cad > 0:
            cad_vals.append(int(round(cad)))
        if pwr is not None and pwr >= 0:
            pwr_vals.append(float(pwr))
        if temp is not None:
            temp_vals.append(float(temp))

        spd_f = float(spd) if spd is not None and spd > 0 else None
        pace_sec = round(1000.0 / spd_f, 1) if spd_f and spd_f > 0.3 else None

        chart_dist.append(round(cum_dist_m / 1000.0, 3))
        chart_elev.append(round(ele, 1) if ele is not None else None)
        chart_hr.append(int(round(hr)) if hr is not None else None)
        chart_speed.append(round(spd_f, 2) if spd_f is not None else None)
        chart_pace.append(pace_sec)
        chart_time.append(round(t_s, 1))
        chart_cad.append(int(round(cad)) if cad is not None else None)
        chart_temp.append(round(float(temp), 1) if temp is not None else None)
        chart_power.append(round(float(pwr), 1) if pwr is not None else None)

        if cum_dist_m >= current_km * 1000.0:
            split_dur = max(1.0, t_s - split_start_t)
            splits.append({
                "km": current_km,
                "time_sec": round(split_dur, 1),
                "pace_sec_km": round(split_dur, 1),
                "avg_hr": round(sum(split_hrs) / len(split_hrs)) if split_hrs else None,
                "elev_diff": round((ele - split_elev_start), 1) if (ele is not None and split_elev_start is not None) else None,
            })
            current_km += 1
            split_start_t = t_s
            split_hrs = []
            split_elev_start = ele

        if lat is not None and lon is not None:
            prev_lat, prev_lon = float(lat), float(lon)
        prev_t_s = t_s
        last_t_s = t_s

    total_hr_pts = sum(hr_counts)
    hr_zones = [
        {"zone": f"Z{i + 1}", "pct": round((c / total_hr_pts) * 100, 1)}
        for i, c in enumerate(hr_counts)
    ] if total_hr_pts > 0 else []

    n_pts = len(chart_dist)
    if n_pts > 2000:
        step = n_pts / 2000.0
        idxs = [int(i * step) for i in range(2000)]
        chart_dist = [chart_dist[i] for i in idxs]
        chart_elev = [chart_elev[i] for i in idxs]
        chart_hr = [chart_hr[i] for i in idxs]
        chart_pace = [chart_pace[i] for i in idxs]
        chart_speed = [chart_speed[i] for i in idxs]
        chart_time = [chart_time[i] for i in idxs]
        chart_cad = [chart_cad[i] for i in idxs]
        chart_temp = [chart_temp[i] for i in idxs]
        chart_power = [chart_power[i] for i in idxs]

    return {
        "polyline": polyline,
        "splits": splits,
        "hr_zones": hr_zones,
        "distance_km": round(cum_dist_m / 1000.0, 2),
        "duration_min": round(last_t_s / 60.0, 1) if last_t_s > 0 else 0.0,
        "elevation_gain": round(elev_gain, 1),
        "elevation_loss": round(elev_loss, 1),
        "avg_hr": round(sum(hr_vals) / len(hr_vals)) if hr_vals else None,
        "max_hr": max(hr_vals) if hr_vals else None,
        "avg_cadence": round(sum(cad_vals) / len(cad_vals)) if cad_vals else None,
        "avg_power_w": round(sum(pwr_vals) / len(pwr_vals), 1) if pwr_vals else None,
        "avg_temp_c": round(sum(temp_vals) / len(temp_vals), 1) if temp_vals else None,
        "chart_series": {
            "dist_km": chart_dist,
            "elevation_m": chart_elev,
            "hr": chart_hr,
            "pace_sec": chart_pace,
            "speed_mps": chart_speed,
            "time_sec": chart_time,
            "cadence": chart_cad,
            "temp_c": chart_temp,
            "power_w": chart_power,
        },
    }


def _stable_external_id(prefix: str, seed_text: str, raw_bytes: bytes) -> str:
    digest = hashlib.sha256(seed_text.encode("utf-8") + raw_bytes[:2048]).hexdigest()[:16]
    return f"{prefix}_{digest}"


def _format_pace_str(sport: str, dist_km: float, dur_min: float) -> Optional[str]:
    if sport == "Carrera" and dist_km > 0.1 and dur_min > 0:
        sec_per_km = (dur_min * 60.0) / dist_km
        return f"{int(sec_per_km // 60)}:{int(sec_per_km % 60):02d} min/km"
    return None


def parse_gpx_bytes(
    data: bytes,
    filename: str = "",
    user_id: str = "aaron",
    source_override: Optional[str] = None,
) -> Dict[str, Any]:
    """Parses GPX 1.0/1.1 XML into canonical AaronFit activity + telemetry stream."""
    try:
        root = ET.fromstring(data.decode("utf-8", errors="replace"))
    except ET.ParseError as exc:
        raise ValueError(f"Archivo GPX inválido ({exc}).") from exc

    if not root.tag.lower().endswith("gpx"):
        raise ValueError("El archivo XML no corresponde a un GPX válido.")

    name = filename or "Entrenamiento GPX"
    raw_sport = ""
    creator = root.attrib.get("creator") or "GPX Import"
    start_dt: Optional[datetime] = None
    trackpoints: List[Dict[str, Any]] = []

    for elem in root.iter():
        tag = elem.tag.split("}")[-1].lower()
        if tag == "trk":
            for child in elem:
                ctag = child.tag.split("}")[-1].lower()
                if ctag == "name" and child.text and child.text.strip():
                    name = child.text.strip()
                elif ctag == "type" and child.text and child.text.strip():
                    raw_sport = child.text.strip()
        elif tag == "trkpt":
            try:
                lat = float(elem.attrib["lat"])
                lon = float(elem.attrib["lon"])
            except (KeyError, ValueError):
                continue
            ele = None
            t_dt = None
            hr = None
            cad = None
            pwr = None
            temp = None
            for sub in elem.iter():
                stag = sub.tag.split("}")[-1].lower()
                txt = (sub.text or "").strip()
                if not txt:
                    continue
                if stag == "ele":
                    try:
                        ele = float(txt)
                    except ValueError:
                        pass
                elif stag == "time":
                    t_dt = _parse_iso_dt(txt)
                elif stag == "hr":
                    try:
                        hr = float(txt)
                    except ValueError:
                        pass
                elif stag == "cad":
                    try:
                        cad = float(txt)
                    except ValueError:
                        pass
                elif stag in ("power", "watts"):
                    try:
                        pwr = float(txt)
                    except ValueError:
                        pass
                elif stag == "atemp":
                    try:
                        temp = float(txt)
                    except ValueError:
                        pass

            if start_dt is None and t_dt is not None:
                start_dt = t_dt
            t_s = (t_dt - start_dt).total_seconds() if (t_dt is not None and start_dt is not None) else None
            trackpoints.append({
                "lat": lat,
                "lon": lon,
                "ele": ele,
                "time_s": t_s,
                "hr": hr,
                "cad": cad,
                "pwr": pwr,
                "temp": temp,
            })

    if not trackpoints:
        raise ValueError("El archivo GPX no contiene puntos de ruta (<trkpt>).")

    stream = _build_stream_from_trackpoints(trackpoints)
    sport = map_canonical_sport(raw_sport or name)
    fecha = start_dt.date().isoformat() if start_dt else datetime.now(timezone.utc).date().isoformat()
    fuente = source_override or "GPX File"
    ext_id = _stable_external_id("gpx", f"{user_id}:{fecha}:{stream['distance_km']}:{name}", data)

    import analytics_engine
    moving_info = analytics_engine.compute_moving_time_from_series(stream["chart_series"], sport=sport)
    moving_min = moving_info["moving_duration_min"] if moving_info and moving_info["moving_duration_min"] > 0 else stream["duration_min"]
    elapsed_min = moving_info["elapsed_duration_min"] if moving_info else stream["duration_min"]
    pace_str = (moving_info or {}).get("avg_moving_pace_str") or _format_pace_str(sport, stream["distance_km"], moving_min)

    activity = {
        "id": ext_id,
        "user_id": user_id,
        "fecha": fecha,
        "start_local": start_dt.isoformat() if start_dt else fecha,
        "tipo": sport,
        "nombre": name,
        "duracion_min": moving_min,
        "distancia_km": stream["distance_km"],
        "desnivel_m": stream["elevation_gain"],
        "desnivel_negativo_m": stream["elevation_loss"],
        "frecuencia_cardiaca_media": stream["avg_hr"],
        "frecuencia_cardiaca_max": stream["max_hr"],
        "ritmo_medio": pace_str,
        "cadencia_media": stream["avg_cadence"],
        "avg_power_w": stream["avg_power_w"],
        "avg_temp_c": stream["avg_temp_c"],
        "moving_duration_min": moving_min,
        "elapsed_duration_min": elapsed_min,
        "device_name": creator[:80],
        "polyline": stream["polyline"],
        "fuente": fuente,
    }
    return {"activity": activity, "stream": stream}


def parse_tcx_bytes(
    data: bytes,
    filename: str = "",
    user_id: str = "aaron",
    source_override: Optional[str] = None,
) -> Dict[str, Any]:
    """Parses Garmin TCX XML into canonical AaronFit activity + telemetry stream."""
    try:
        root = ET.fromstring(data.decode("utf-8", errors="replace"))
    except ET.ParseError as exc:
        raise ValueError(f"Archivo TCX inválido ({exc}).") from exc

    if "trainingcenterdatabase" not in root.tag.lower():
        raise ValueError("El archivo XML no corresponde a un TCX válido.")

    raw_sport = ""
    act_id_text = ""
    calories = 0
    creator_name = "TCX Import"
    start_dt: Optional[datetime] = None
    trackpoints: List[Dict[str, Any]] = []

    for elem in root.iter():
        tag = elem.tag.split("}")[-1].lower()
        if tag == "activity":
            raw_sport = elem.attrib.get("Sport") or raw_sport
        elif tag == "id" and elem.text and not act_id_text:
            act_id_text = elem.text.strip()
            if start_dt is None:
                start_dt = _parse_iso_dt(act_id_text)
        elif tag == "calories" and elem.text:
            try:
                calories += int(float(elem.text.strip()))
            except ValueError:
                pass
        elif tag == "creator":
            for child in elem:
                if child.tag.split("}")[-1].lower() == "name" and child.text:
                    creator_name = child.text.strip()
        elif tag == "trackpoint":
            lat = lon = ele = d_m = hr = cad = pwr = None
            t_dt = None
            for sub in elem.iter():
                stag = sub.tag.split("}")[-1].lower()
                txt = (sub.text or "").strip()
                if not txt:
                    continue
                if stag == "time":
                    t_dt = _parse_iso_dt(txt)
                elif stag == "latitudedegrees":
                    try:
                        lat = float(txt)
                    except ValueError:
                        pass
                elif stag == "longitudedegrees":
                    try:
                        lon = float(txt)
                    except ValueError:
                        pass
                elif stag == "altitudemeters":
                    try:
                        ele = float(txt)
                    except ValueError:
                        pass
                elif stag == "distancemeters":
                    try:
                        d_m = float(txt)
                    except ValueError:
                        pass
                elif stag == "cadence":
                    try:
                        cad = float(txt)
                    except ValueError:
                        pass
                elif stag == "watts":
                    try:
                        pwr = float(txt)
                    except ValueError:
                        pass
                elif stag == "value":
                    # HeartRateBpm/Value
                    try:
                        hr = float(txt)
                    except ValueError:
                        pass
            if start_dt is None and t_dt is not None:
                start_dt = t_dt
            t_s = (t_dt - start_dt).total_seconds() if (t_dt is not None and start_dt is not None) else None
            trackpoints.append({
                "lat": lat,
                "lon": lon,
                "ele": ele,
                "dist_m": d_m,
                "time_s": t_s,
                "hr": hr,
                "cad": cad,
                "pwr": pwr,
            })

    if not trackpoints:
        raise ValueError("El archivo TCX no contiene puntos (<Trackpoint>).")

    stream = _build_stream_from_trackpoints(trackpoints)
    sport = map_canonical_sport(raw_sport or filename)
    fecha = start_dt.date().isoformat() if start_dt else datetime.now(timezone.utc).date().isoformat()
    name = filename.rsplit(".", 1)[0] if filename else f"{sport} TCX"
    fuente = source_override or "TCX File"
    ext_id = _stable_external_id("tcx", f"{user_id}:{act_id_text}:{fecha}:{stream['distance_km']}", data)

    import analytics_engine
    moving_info = analytics_engine.compute_moving_time_from_series(stream["chart_series"], sport=sport)
    moving_min = moving_info["moving_duration_min"] if moving_info and moving_info["moving_duration_min"] > 0 else stream["duration_min"]
    elapsed_min = moving_info["elapsed_duration_min"] if moving_info else stream["duration_min"]
    pace_str = (moving_info or {}).get("avg_moving_pace_str") or _format_pace_str(sport, stream["distance_km"], moving_min)

    activity = {
        "id": ext_id,
        "user_id": user_id,
        "fecha": fecha,
        "start_local": start_dt.isoformat() if start_dt else fecha,
        "tipo": sport,
        "nombre": name,
        "duracion_min": moving_min,
        "distancia_km": stream["distance_km"],
        "desnivel_m": stream["elevation_gain"],
        "desnivel_negativo_m": stream["elevation_loss"],
        "frecuencia_cardiaca_media": stream["avg_hr"],
        "frecuencia_cardiaca_max": stream["max_hr"],
        "calorias": calories or None,
        "ritmo_medio": pace_str,
        "cadencia_media": stream["avg_cadence"],
        "avg_power_w": stream["avg_power_w"],
        "moving_duration_min": moving_min,
        "elapsed_duration_min": elapsed_min,
        "device_name": creator_name[:80],
        "polyline": stream["polyline"],
        "fuente": fuente,
    }
    return {"activity": activity, "stream": stream}


def _decode_fit_field(raw: bytes, base_type: int, endian: str) -> Any:
    info = FIT_BASE_TYPES.get(base_type)
    if not info:
        return None
    fmt_char, unit_sz, invalid_val = info
    if fmt_char == "s":
        return raw.split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip() or None
    if len(raw) < unit_sz:
        return None
    val = struct.unpack(f"{endian}{fmt_char}", raw[:unit_sz])[0]
    if invalid_val is not None and val == invalid_val:
        return None
    if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
        return None
    return val


def parse_fit_bytes(
    data: bytes,
    filename: str = "",
    user_id: str = "aaron",
    source_override: Optional[str] = None,
) -> Dict[str, Any]:
    """Pure-Python binary FIT protocol parser for multi-brand watches (Garmin, Wahoo, Polar, Coros, Suunto)."""
    if len(data) < 14:
        raise ValueError("Archivo FIT demasiado corto o corrupto.")
    header_size = data[0]
    if header_size not in (12, 14) or data[8:12] != b".FIT":
        raise ValueError("Cabecera FIT inválida (firma .FIT ausente).")
    data_size = struct.unpack("<I", data[4:8])[0]
    end_offset = min(len(data), header_size + data_size)
    pos = header_size

    local_defs: Dict[int, Dict[str, Any]] = {}
    file_info: Dict[str, Any] = {}
    session_info: Dict[str, Any] = {}
    trackpoints: List[Dict[str, Any]] = []
    start_ts_fit: Optional[int] = None
    last_ts_fit: Optional[int] = None

    while pos < end_offset:
        rec_hdr = data[pos]
        pos += 1
        if rec_hdr & 0x80:
            # Compressed timestamp header
            local_num = (rec_hdr >> 5) & 0x03
            time_offset = rec_hdr & 0x1F
            if last_ts_fit is not None:
                ts_val = (last_ts_fit & ~0x1F) + time_offset
                if time_offset < (last_ts_fit & 0x1F):
                    ts_val += 32
                last_ts_fit = ts_val
            defn = local_defs.get(local_num)
            if not defn:
                break
            is_defn = False
        else:
            is_defn = bool(rec_hdr & 0x40)
            has_dev = bool(rec_hdr & 0x20)
            local_num = rec_hdr & 0x0F
            if is_defn:
                if pos + 5 > end_offset:
                    break
                arch = data[pos + 1]
                endian = ">" if arch == 1 else "<"
                global_num = struct.unpack(f"{endian}H", data[pos + 2:pos + 4])[0]
                num_fields = data[pos + 4]
                pos += 5
                fields = []
                for _ in range(num_fields):
                    if pos + 3 > end_offset:
                        break
                    fields.append((data[pos], data[pos + 1], data[pos + 2]))
                    pos += 3
                dev_fields = []
                if has_dev and pos < end_offset:
                    num_dev = data[pos]
                    pos += 1
                    for _ in range(num_dev):
                        if pos + 3 > end_offset:
                            break
                        dev_fields.append((data[pos], data[pos + 1], data[pos + 2]))
                        pos += 3
                local_defs[local_num] = {
                    "endian": endian,
                    "global_num": global_num,
                    "fields": fields,
                    "dev_fields": dev_fields,
                }
                continue
            defn = local_defs.get(local_num)
            if not defn:
                break

        endian = defn["endian"]
        global_num = defn["global_num"]
        msg_vals: Dict[int, Any] = {}
        for f_num, f_size, f_type in defn["fields"]:
            if pos + f_size > end_offset:
                pos = end_offset
                break
            raw_slice = data[pos:pos + f_size]
            pos += f_size
            msg_vals[f_num] = _decode_fit_field(raw_slice, f_type, endian)
        for _, df_size, _ in defn["dev_fields"]:
            pos = min(end_offset, pos + df_size)

        if global_num == 0:
            # file_id
            file_info.update(msg_vals)
        elif global_num == 18:
            # session
            session_info.update(msg_vals)
        elif global_num == 20:
            # record
            ts_raw = msg_vals.get(253)
            if isinstance(ts_raw, int):
                last_ts_fit = ts_raw
            else:
                ts_raw = last_ts_fit
            if start_ts_fit is None and isinstance(ts_raw, int):
                start_ts_fit = ts_raw
            t_s = float(ts_raw - start_ts_fit) if (isinstance(ts_raw, int) and start_ts_fit is not None) else None

            lat_sc = msg_vals.get(0)
            lon_sc = msg_vals.get(1)
            lat = (lat_sc * (180.0 / (2 ** 31))) if isinstance(lat_sc, int) else None
            lon = (lon_sc * (180.0 / (2 ** 31))) if isinstance(lon_sc, int) else None

            alt_raw = msg_vals.get(78) if msg_vals.get(78) is not None else msg_vals.get(2)
            ele = (alt_raw / 5.0 - 500.0) if isinstance(alt_raw, int) else None

            dist_raw = msg_vals.get(5)
            dist_m = (dist_raw / 100.0) if isinstance(dist_raw, int) else None

            spd_raw = msg_vals.get(73) if msg_vals.get(73) is not None else msg_vals.get(6)
            spd_mps = (spd_raw / 1000.0) if isinstance(spd_raw, int) else None

            hr = msg_vals.get(3)
            cad = msg_vals.get(4)
            pwr = msg_vals.get(7)
            temp = msg_vals.get(13)
            trackpoints.append({
                "lat": lat,
                "lon": lon,
                "ele": ele,
                "dist_m": dist_m,
                "speed_mps": spd_mps,
                "time_s": t_s,
                "hr": hr,
                "cad": cad,
                "pwr": pwr,
                "temp": temp,
            })

    if not trackpoints and not session_info:
        raise ValueError("El archivo FIT no contiene datos de sesión ni registros.")

    stream = _build_stream_from_trackpoints(trackpoints) if trackpoints else {
        "polyline": [], "splits": [], "hr_zones": [], "distance_km": 0.0, "duration_min": 0.0,
        "elevation_gain": 0.0, "elevation_loss": 0.0, "avg_hr": None, "max_hr": None,
        "avg_cadence": None, "avg_power_w": None, "avg_temp_c": None, "chart_series": {},
    }

    manuf_id = file_info.get(1)
    manuf_name = FIT_MANUFACTURERS.get(manuf_id, "FIT Device")
    sport_id = session_info.get(5)
    sport = FIT_SPORTS.get(sport_id, map_canonical_sport(filename))

    sess_start_ts = session_info.get(2) or start_ts_fit
    start_dt = (FIT_EPOCH_UTC + timedelta(seconds=int(sess_start_ts))) if isinstance(sess_start_ts, int) else None
    fecha = start_dt.date().isoformat() if start_dt else datetime.now(timezone.utc).date().isoformat()

    elapsed_ms = session_info.get(7)
    timer_ms = session_info.get(8)
    dist_cm = session_info.get(9)

    dur_min = round(timer_ms / 60000.0, 1) if isinstance(timer_ms, int) else stream["duration_min"]
    elapsed_min = round(elapsed_ms / 60000.0, 1) if isinstance(elapsed_ms, int) else dur_min
    dist_km = round(dist_cm / 100000.0, 2) if isinstance(dist_cm, int) else stream["distance_km"]
    elev_gain = float(session_info.get(22)) if session_info.get(22) is not None else stream["elevation_gain"]
    elev_loss = float(session_info.get(23)) if session_info.get(23) is not None else stream["elevation_loss"]
    avg_hr = session_info.get(16) if session_info.get(16) is not None else stream["avg_hr"]
    max_hr = session_info.get(17) if session_info.get(17) is not None else stream["max_hr"]
    avg_pwr = float(session_info.get(20)) if session_info.get(20) is not None else stream["avg_power_w"]
    calories = session_info.get(11)

    name = filename.rsplit(".", 1)[0] if filename else f"{sport} ({manuf_name})"
    fuente = source_override or f"{manuf_name} FIT"
    ext_id = _stable_external_id("fit", f"{user_id}:{fecha}:{dist_km}:{dur_min}:{manuf_name}", data)

    activity = {
        "id": ext_id,
        "user_id": user_id,
        "fecha": fecha,
        "start_local": start_dt.isoformat() if start_dt else fecha,
        "tipo": sport,
        "nombre": name,
        "duracion_min": dur_min,
        "distancia_km": dist_km,
        "desnivel_m": elev_gain,
        "desnivel_negativo_m": elev_loss,
        "frecuencia_cardiaca_media": avg_hr,
        "frecuencia_cardiaca_max": max_hr,
        "calorias": calories,
        "ritmo_medio": _format_pace_str(sport, dist_km, dur_min),
        "cadencia_media": stream["avg_cadence"],
        "avg_power_w": avg_pwr,
        "avg_temp_c": stream["avg_temp_c"],
        "moving_duration_min": dur_min,
        "elapsed_duration_min": elapsed_min,
        "device_name": manuf_name,
        "polyline": stream["polyline"],
        "fuente": fuente,
    }
    return {"activity": activity, "stream": stream}


def parse_activity_file(
    filename: str,
    data: bytes,
    user_id: str = "aaron",
    source_override: Optional[str] = None,
) -> Dict[str, Any]:
    """Auto-detects .fit / .tcx / .gpx and returns canonical activity + stream."""
    if not data:
        raise ValueError("El archivo está vacío.")
    lower = str(filename or "").strip().lower()
    if lower.endswith(".fit") or (len(data) >= 12 and data[8:12] == b".FIT"):
        return parse_fit_bytes(data, filename=filename, user_id=user_id, source_override=source_override)
    if lower.endswith(".tcx") or b"<TrainingCenterDatabase" in data[:1024]:
        return parse_tcx_bytes(data, filename=filename, user_id=user_id, source_override=source_override)
    if lower.endswith(".gpx") or b"<gpx" in data[:1024].lower():
        return parse_gpx_bytes(data, filename=filename, user_id=user_id, source_override=source_override)
    raise ValueError("Formato no soportado. Usa archivos .fit, .tcx o .gpx.")


def fetch_dem_elevations(coords: List[Tuple[float, float]], timeout: int = 10) -> Optional[List[float]]:
    """Queries Open-Meteo Elevation DEM API in batches of up to 90 coordinates."""
    if not coords:
        return None
    import requests
    out: List[float] = []
    for start in range(0, len(coords), 90):
        chunk = coords[start:start + 90]
        lats = ",".join(f"{lat:.5f}" for lat, _ in chunk)
        lons = ",".join(f"{lon:.5f}" for _, lon in chunk)
        try:
            r = requests.get(
                "https://api.open-meteo.com/v1/elevation",
                params={"latitude": lats, "longitude": lons},
                timeout=timeout,
            )
            if r.status_code != 200:
                return None
            payload = r.json()
            elevs = payload.get("elevation") if isinstance(payload, dict) else None
            if not isinstance(elevs, list) or len(elevs) != len(chunk):
                return None
            out.extend(float(v) for v in elevs)
        except Exception:
            return None
    return out


def correct_elevation_with_dem(
    polyline: Optional[List[List[float]]],
    target_length: Optional[int] = None,
    hysteresis_m: float = 3.0,
) -> Optional[Dict[str, Any]]:
    """
    Replaces noisy GPS elevation using DEM lookups over sampled polyline coordinates,
    interpolates back to target_length, and computes hysteresis-filtered gain/loss.
    """
    pts = [
        (float(p[0]), float(p[1]))
        for p in (polyline or [])
        if isinstance(p, (list, tuple)) and len(p) >= 2 and p[0] is not None and p[1] is not None
    ]
    if len(pts) < 2:
        return None

    max_samples = 90
    if len(pts) <= max_samples:
        sample_idxs = list(range(len(pts)))
    else:
        step = (len(pts) - 1) / float(max_samples - 1)
        sample_idxs = [int(round(i * step)) for i in range(max_samples)]
    sampled_coords = [pts[i] for i in sample_idxs]

    sampled_elevs = fetch_dem_elevations(sampled_coords)
    if not sampled_elevs or len(sampled_elevs) != len(sampled_coords):
        return None

    out_len = int(target_length) if (target_length and target_length >= 2) else len(pts)
    interpolated: List[float] = []
    if out_len == len(sampled_elevs):
        interpolated = [round(v, 1) for v in sampled_elevs]
    else:
        for i in range(out_len):
            pos = (i / float(max(1, out_len - 1))) * (len(sampled_elevs) - 1)
            lo = int(math.floor(pos))
            hi = min(len(sampled_elevs) - 1, lo + 1)
            frac = pos - lo
            val = sampled_elevs[lo] * (1.0 - frac) + sampled_elevs[hi] * frac
            interpolated.append(round(val, 1))

    import analytics_engine
    metrics = analytics_engine.compute_elevation_metrics(interpolated, hysteresis_m=hysteresis_m)
    return {
        "elevation_gain": metrics["elevation_gain"],
        "elevation_loss": metrics["elevation_loss"],
        "min_elevation_m": metrics["min_elevation_m"],
        "max_elevation_m": metrics["max_elevation_m"],
        "elevation_source": "dem_corrected",
        "elevations_m": interpolated,
        "sampled_points": len(sampled_coords),
    }
