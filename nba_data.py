from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from decimal import Decimal, ROUND_HALF_UP
import re
from typing import Any

import requests

CURRENT_SEASON = "2026-27"

SEARCH_URL = (
    "https://site.web.api.espn.com/apis/common/v3/search"
)
BY_ATHLETE_URL = (
    "https://site.web.api.espn.com/apis/common/v3/sports/basketball/nba/statistics/byathlete"
)
GAMELOG_URL = (
    "https://site.web.api.espn.com/apis/common/v3/sports/basketball/nba/athletes/{athlete_id}/gamelog"
)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 "
        "Chrome/126.0.0.0 Mobile Safari/537.36"
    ),
    "Accept": "application/json",
    "Cache-Control": "no-cache",
}

SEASON_TO_ESPN_YEAR = {
    "2024-25": 2025,
    "2025-26": 2026,
    "2026-27": 2027,
}

_PLAYER_CACHE: dict[str, list[dict[str, Any]]] = {}
_BY_ATHLETE_PAGES_CACHE: dict[int, list[dict[str, Any]]] = {}
_SEARCH_CACHE: dict[tuple[str, int], list[dict[str, Any]]] = {}
_STATS_CACHE: dict[tuple[str, int], dict[str, Any] | None] = {}


def _round_stat(val: float | int | None, decimals: int = 1) -> float:
    """Rounds half-up (standard sports-site rounding) rather than Python half-to-even."""
    if val is None:
        return 0.0
    try:
        d = Decimal(str(float(val)))
        if d.is_nan() or d.is_infinite():
            return 0.0
        quantum = Decimal("0." + ("0" * decimals)) if decimals > 0 else Decimal("1")
        return float(d.quantize(quantum, rounding=ROUND_HALF_UP))
    except Exception:
        return round(float(val or 0.0), decimals)


def season_to_espn_year(season: str) -> int:
    """Maps '2026-27' -> 2027 (ESPN uses the ending year of the NBA season)."""
    clean = (season or CURRENT_SEASON).strip()
    if clean in SEASON_TO_ESPN_YEAR:
        return SEASON_TO_ESPN_YEAR[clean]

    match = re.match(r"^(\d{4})\s*-\s*(\d{2,4})$", clean)
    if match:
        start_year = int(match.group(1))
        end_part = match.group(2)
        if len(end_part) == 2:
            century = (start_year // 100) * 100
            end_year = century + int(end_part)
            if end_year < start_year:
                end_year += 100
            return end_year
        return int(end_part)

    if clean.isdigit():
        return int(clean)

    return 2027


def _parse_float(val: Any) -> float | None:
    if val is None:
        return None
    s = str(val).strip()
    if s in ("", "-", "--", "N/A", "nan", "NaN"):
        return None
    s = s.rstrip("%")
    try:
        return float(s)
    except ValueError:
        return None


def _parse_made_att(val: Any) -> tuple[float | None, float | None]:
    """Parses ESPN combined fields like '8-15' or '8/15' into (made, attempted)."""
    if val is None:
        return None, None
    s = str(val).strip()
    if "-" in s:
        parts = s.split("-", 1)
    elif "/" in s:
        parts = s.split("/", 1)
    else:
        return None, None
    made = _parse_float(parts[0])
    att = _parse_float(parts[1])
    return made, att


def _row_to_stat_dict(labels: list[str], values: list[Any]) -> dict[str, Any]:
    mapping: dict[str, Any] = {}
    for idx, lbl in enumerate(labels):
        if idx < len(values):
            mapping[lbl.upper()] = values[idx]
    return mapping


def _get_byathlete_payloads(
    espn_year: int,
    timeout: float = 15.0,
    bypass_cache: bool = False,
) -> list[dict[str, Any]]:
    """Fetches and caches paginated byathlete responses for a given ESPN season year."""
    if not bypass_cache and espn_year in _BY_ATHLETE_PAGES_CACHE and _BY_ATHLETE_PAGES_CACHE[espn_year]:
        return _BY_ATHLETE_PAGES_CACHE[espn_year]

    payloads: list[dict[str, Any]] = []
    seen_page_ids: set[tuple[str, ...]] = set()

    try:
        for page in range(1, 16):
            resp = requests.get(
                BY_ATHLETE_URL,
                params={"limit": 200, "page": page, "season": espn_year},
                headers=HEADERS,
                timeout=timeout,
            )
            resp.raise_for_status()
            data = resp.json()
            extracted = _extract_athletes_from_byathlete_payload(data)
            if not extracted:
                break

            page_sig = tuple(p["id"] for p in extracted[:25])
            if page_sig in seen_page_ids:
                break
            seen_page_ids.add(page_sig)

            payloads.append(data)

            pagination = data.get("pagination") or {}
            total_pages = pagination.get("pages")
            if isinstance(total_pages, int) and page >= total_pages:
                break
    except Exception as e:
        print(f"[STATS] ESPN byathlete fetch error (season_year={espn_year}): {e}", flush=True)

    if payloads:
        _BY_ATHLETE_PAGES_CACHE[espn_year] = payloads
    elif bypass_cache and espn_year in _BY_ATHLETE_PAGES_CACHE:
        return _BY_ATHLETE_PAGES_CACHE[espn_year]
    return payloads


def _extract_athletes_from_byathlete_payload(payload: dict[str, Any]) -> list[dict[str, Any]]:
    roster: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for entry in payload.get("athletes") or []:
        ath = entry.get("athlete") or entry
        ath_id = str(ath.get("id") or entry.get("id") or "").strip()
        full_name = str(ath.get("displayName") or ath.get("fullName") or "").strip()
        if not ath_id or not full_name or ath_id in seen_ids:
            continue
        seen_ids.add(ath_id)
        parts = full_name.split(" ", 1)
        roster.append({
            "id": ath_id,
            "full_name": full_name,
            "first_name": str(ath.get("firstName") or parts[0]).strip(),
            "last_name": str(
                ath.get("lastName") or (parts[1] if len(parts) > 1 else "")
            ).strip(),
            "is_active": True,
        })
    return roster


def _extract_season_avg_from_payload(
    payload: dict[str, Any],
    target_id: str,
    season: str,
    espn_year: int,
) -> dict[str, Any] | None:
    """Extracts pre-computed season averages (including FGA/FTA) from a byathlete payload."""
    top_labels = [str(x).strip().upper() for x in (payload.get("labels") or [])]

    for entry in payload.get("athletes") or []:
        ath = entry.get("athlete") or entry
        ath_id = str(ath.get("id") or entry.get("id") or "").strip()
        if ath_id != target_id:
            continue

        row_labels = [str(x).strip().upper() for x in (entry.get("labels") or top_labels)]
        stat_groups = (
            entry.get("categories")
            or entry.get("statistics")
            or entry.get("stats")
            or []
        )

        row: dict[str, Any] = {}
        if isinstance(stat_groups, list) and stat_groups and not isinstance(stat_groups[0], dict):
            row.update(_row_to_stat_dict(row_labels, stat_groups))
        else:
            stack: list[Any] = [stat_groups]
            while stack:
                curr = stack.pop()
                if isinstance(curr, dict):
                    curr_labels = [
                        str(x).strip().upper() for x in (curr.get("labels") or row_labels)
                    ]
                    curr_stats = curr.get("stats")
                    if (
                        isinstance(curr_stats, list)
                        and curr_stats
                        and not isinstance(curr_stats[0], dict)
                    ):
                        row.update(_row_to_stat_dict(curr_labels, curr_stats))
                    for v in curr.values():
                        if isinstance(v, (dict, list)):
                            stack.append(v)
                elif isinstance(curr, list):
                    stack.extend(curr)

        if not row:
            return None

        pts = _parse_float(row.get("PTS"))
        reb = _parse_float(row.get("REB") or row.get("TRB"))
        ast = _parse_float(row.get("AST"))
        if pts is None and reb is None and ast is None:
            return None

        fgm_val, fga_val = _parse_made_att(row.get("FG") or row.get("FGM-FGA"))
        if fga_val is None:
            fga_val = _parse_float(row.get("FGA"))
        if fgm_val is None:
            fgm_val = _parse_float(row.get("FGM"))

        ftm_val, fta_val = _parse_made_att(row.get("FT") or row.get("FTM-FTA"))
        if fta_val is None:
            fta_val = _parse_float(row.get("FTA"))
        if ftm_val is None:
            ftm_val = _parse_float(row.get("FTM"))

        fg_pct = _parse_float(row.get("FG%"))
        if fg_pct is not None and fg_pct <= 1.0:
            fg_pct *= 100.0
        elif fg_pct is None and fgm_val is not None and fga_val and fga_val > 0:
            fg_pct = (fgm_val / fga_val) * 100.0

        ft_pct = _parse_float(row.get("FT%"))
        if ft_pct is not None and ft_pct <= 1.0:
            ft_pct *= 100.0
        elif ft_pct is None and ftm_val is not None and fta_val and fta_val > 0:
            ft_pct = (ftm_val / fta_val) * 100.0

        gp_val = _parse_float(row.get("GP"))

        return {
            "player_id": target_id,
            "espn_season_year": espn_year,
            "season": season,
            "source": "espn_season_avg",
            "gp": int(gp_val) if gp_val is not None else 0,
            "pts": _round_stat(pts, 1),
            "reb": _round_stat(reb, 1),
            "ast": _round_stat(ast, 1),
            "stl": _round_stat(_parse_float(row.get("STL")), 1),
            "blk": _round_stat(_parse_float(row.get("BLK")), 1),
            "fg3m": _round_stat(_parse_float(row.get("3PM") or row.get("FG3M")), 1),
            "fg_pct": _round_stat(fg_pct, 1),
            "fga": _round_stat(fga_val, 1),
            "ft_pct": _round_stat(ft_pct, 1),
            "fta": _round_stat(fta_val, 1),
            "tov": _round_stat(_parse_float(row.get("TO") or row.get("TOV")), 1),
        }

    return None


def get_season_players(season: str = CURRENT_SEASON, timeout: float = 15.0) -> list[dict[str, Any]]:
    """Fallback directory of players from ESPN byathlete statistics."""
    cache_key = (season or CURRENT_SEASON).strip()
    if cache_key in _PLAYER_CACHE and _PLAYER_CACHE[cache_key]:
        return _PLAYER_CACHE[cache_key]

    roster_by_id: dict[str, dict[str, Any]] = {}
    espn_year = season_to_espn_year(cache_key)

    for data in _get_byathlete_payloads(espn_year, timeout=timeout):
        for p in _extract_athletes_from_byathlete_payload(data):
            if p["id"] not in roster_by_id:
                roster_by_id[p["id"]] = p

    roster = list(roster_by_id.values())
    if roster:
        _PLAYER_CACHE[cache_key] = roster
    return roster


def search_player_by_name(
    query: str,
    max_results: int = 10,
    season: str = CURRENT_SEASON,
) -> list[dict[str, Any]]:
    clean_query = (query or "").strip()
    if not clean_query:
        return []

    cache_key = (clean_query.lower(), max_results)
    if cache_key in _SEARCH_CACHE:
        cached = _SEARCH_CACHE[cache_key]
        print(
            f"[SEARCH] Query='{clean_query}' (cached) -> "
            f"{[(m['full_name'], m['id']) for m in cached]}",
            flush=True,
        )
        return cached

    print(f"[SEARCH] Query='{clean_query}' | Season='{season}'", flush=True)

    results: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    # 1. Direct ESPN player search API
    try:
        resp = requests.get(
            SEARCH_URL,
            params={
                "query": clean_query,
                "limit": max_results,
                "type": "player",
                "sport": "basketball",
                "league": "nba",
            },
            headers=HEADERS,
            timeout=10.0,
        )
        resp.raise_for_status()
        payload = resp.json()

        items = list(payload.get("items") or [])
        if not items:
            for section in payload.get("results") or []:
                if isinstance(section, dict):
                    items.extend(section.get("contents") or section.get("items") or [])

        for item in items:
            ath_id = str(item.get("id") or "").strip()
            full_name = str(
                item.get("displayName") or item.get("fullName") or item.get("name") or ""
            ).strip()
            if not ath_id or not full_name or ath_id in seen_ids:
                continue

            seen_ids.add(ath_id)
            parts = full_name.split(" ", 1)
            results.append({
                "id": ath_id,
                "full_name": full_name,
                "first_name": str(item.get("firstName") or parts[0]).strip(),
                "last_name": str(
                    item.get("lastName") or (parts[1] if len(parts) > 1 else "")
                ).strip(),
                "is_active": True,
            })
    except Exception as e:
        print(f"[SEARCH] ESPN search endpoint error for '{clean_query}': {e}", flush=True)

    # 2. Fallback to paginated byathlete directory if direct search returned nothing
    if not results:
        q_lower = clean_query.lower()
        for p in get_season_players(season):
            if q_lower in p["full_name"].lower() and p["id"] not in seen_ids:
                seen_ids.add(p["id"])
                results.append(p)

    matches = results[:max_results]
    if matches:
        _SEARCH_CACHE[cache_key] = matches

    print(
        f"[SEARCH] Matches for '{clean_query}': "
        f"{[(m['full_name'], m['id']) for m in matches]}",
        flush=True,
    )
    return matches


def _collect_game_stat_rows(
    node: Any,
    labels: list[str] | None,
    out_rows: list[tuple[list[str], list[Any]]],
) -> None:
    """Recursively collects (labels, stat_values) pairs from ESPN gamelog JSON."""
    if isinstance(node, dict):
        node_labels = node.get("labels")
        current_labels = (
            [str(x).strip().upper() for x in node_labels]
            if isinstance(node_labels, list) and node_labels
            else labels
        )

        stats_list = node.get("stats")
        if isinstance(stats_list, list) and stats_list and not isinstance(stats_list[0], dict):
            if current_labels:
                out_rows.append((current_labels, stats_list))

        events_list = node.get("events")
        if isinstance(events_list, list):
            for ev in events_list:
                if isinstance(ev, dict):
                    ev_stats = ev.get("stats")
                    if isinstance(ev_stats, list) and ev_stats and current_labels:
                        out_rows.append((current_labels, ev_stats))

        for k, v in node.items():
            if k not in ("stats", "events", "labels"):
                _collect_game_stat_rows(v, current_labels, out_rows)

    elif isinstance(node, list):
        for item in node:
            _collect_game_stat_rows(item, labels, out_rows)


def _compute_stats_from_gamelog(
    ath_id: str,
    season: str,
    espn_year: int,
    timeout: float = 15.0,
) -> dict[str, Any] | None:
    """Fallback: aggregates 9-category per-game averages + FGA/FTA from ESPN gamelog."""
    url = GAMELOG_URL.format(athlete_id=ath_id)
    resp = requests.get(
        url,
        params={"season": espn_year},
        headers=HEADERS,
        timeout=timeout,
    )
    resp.raise_for_status()
    payload = resp.json()

    raw_rows: list[tuple[list[str], list[Any]]] = []
    season_types = payload.get("seasonTypes")
    if isinstance(season_types, list) and season_types:
        for st in season_types:
            st_name = str(st.get("displayName") or st.get("name") or "").lower()
            if "preseason" in st_name or "postseason" in st_name:
                continue
            _collect_game_stat_rows(st, payload.get("labels"), raw_rows)
        if not raw_rows:
            _collect_game_stat_rows(season_types, payload.get("labels"), raw_rows)
    else:
        _collect_game_stat_rows(payload, payload.get("labels"), raw_rows)

    games_counted = 0
    tot_pts = tot_reb = tot_ast = tot_stl = tot_blk = tot_3pm = tot_tov = 0.0
    tot_fgm = tot_fga = tot_ftm = tot_fta = 0.0
    fg_pct_samples: list[float] = []
    ft_pct_samples: list[float] = []

    for labels, vals in raw_rows:
        row = _row_to_stat_dict(labels, vals)

        if "MIN" in row:
            min_raw = str(row.get("MIN") or "").strip().upper()
            if min_raw in ("DNP", "N/A", "--", ""):
                continue

        pts = _parse_float(row.get("PTS"))
        reb = _parse_float(row.get("REB") or row.get("TRB"))
        ast = _parse_float(row.get("AST"))
        stl = _parse_float(row.get("STL"))
        blk = _parse_float(row.get("BLK"))
        tov = _parse_float(row.get("TO") or row.get("TOV"))

        tpm = _parse_float(row.get("3PM") or row.get("FG3M"))
        if tpm is None:
            tpm, _ = _parse_made_att(row.get("3PT") or row.get("3PM-3PA") or row.get("FG3M-FG3A"))

        fgm, fga = _parse_made_att(row.get("FG") or row.get("FGM-FGA"))
        if fgm is None:
            fgm = _parse_float(row.get("FGM"))
        if fga is None:
            fga = _parse_float(row.get("FGA"))

        ftm, fta = _parse_made_att(row.get("FT") or row.get("FTM-FTA"))
        if ftm is None:
            ftm = _parse_float(row.get("FTM"))
        if fta is None:
            fta = _parse_float(row.get("FTA"))

        if pts is None or reb is None or ast is None:
            continue

        games_counted += 1
        tot_pts += pts
        tot_reb += reb
        tot_ast += ast
        tot_stl += stl or 0.0
        tot_blk += blk or 0.0
        tot_3pm += tpm or 0.0
        tot_tov += tov or 0.0

        if fgm is not None and fga is not None:
            tot_fgm += fgm
            tot_fga += fga
        else:
            if fga is not None:
                tot_fga += fga
            fg_pct_val = _parse_float(row.get("FG%"))
            if fg_pct_val is not None:
                fg_pct_samples.append(fg_pct_val * 100.0 if fg_pct_val <= 1.0 else fg_pct_val)

        if ftm is not None and fta is not None:
            tot_ftm += ftm
            tot_fta += fta
        else:
            if fta is not None:
                tot_fta += fta
            ft_pct_val = _parse_float(row.get("FT%"))
            if ft_pct_val is not None:
                ft_pct_samples.append(ft_pct_val * 100.0 if ft_pct_val <= 1.0 else ft_pct_val)

    if games_counted <= 0:
        return None

    fg_pct = (
        (tot_fgm / tot_fga) * 100.0
        if tot_fga > 0
        else (sum(fg_pct_samples) / len(fg_pct_samples) if fg_pct_samples else 0.0)
    )
    ft_pct = (
        (tot_ftm / tot_fta) * 100.0
        if tot_fta > 0
        else (sum(ft_pct_samples) / len(ft_pct_samples) if ft_pct_samples else 0.0)
    )

    return {
        "player_id": ath_id,
        "espn_season_year": espn_year,
        "season": season,
        "source": "gamelog_fallback",
        "gp": games_counted,
        "pts": _round_stat(tot_pts / games_counted, 1),
        "reb": _round_stat(tot_reb / games_counted, 1),
        "ast": _round_stat(tot_ast / games_counted, 1),
        "stl": _round_stat(tot_stl / games_counted, 1),
        "blk": _round_stat(tot_blk / games_counted, 1),
        "fg3m": _round_stat(tot_3pm / games_counted, 1),
        "fg_pct": _round_stat(fg_pct, 1),
        "fga": _round_stat(tot_fga / games_counted, 1),
        "ft_pct": _round_stat(ft_pct, 1),
        "fta": _round_stat(tot_fta / games_counted, 1),
        "tov": _round_stat(tot_tov / games_counted, 1),
    }


def get_player_9cat_stats(
    player_id: str | int,
    season: str = CURRENT_SEASON,
    timeout: float = 15.0,
    bypass_cache: bool = False,
) -> dict[str, Any] | None:
    """Fetches ESPN's season averages directly when available, falling back to gamelog."""
    ath_id = str(player_id).strip()
    if not ath_id:
        return None

    espn_year = season_to_espn_year(season)
    cache_key = (ath_id, espn_year)
    if not bypass_cache and cache_key in _STATS_CACHE:
        return _STATS_CACHE[cache_key]

    # 1. Direct ESPN season averages via byathlete
    for payload in _get_byathlete_payloads(espn_year, timeout=timeout, bypass_cache=bypass_cache):
        direct_stats = _extract_season_avg_from_payload(payload, ath_id, season, espn_year)
        if direct_stats is not None:
            print(
                f"[STATS] Using direct ESPN season avg for player {ath_id} "
                f"(season={season} -> {espn_year}, bypass_cache={bypass_cache})",
                flush=True,
            )
            _STATS_CACHE[cache_key] = direct_stats
            return direct_stats

    # 2. Fallback to gamelog aggregation if not found in direct season summary
    try:
        fallback_stats = _compute_stats_from_gamelog(ath_id, season, espn_year, timeout=timeout)
        if fallback_stats is not None:
            print(
                f"[STATS] Direct season avg not found for {ath_id}; "
                f"used gamelog fallback (season={season} -> {espn_year})",
                flush=True,
            )
        if not bypass_cache:
            _STATS_CACHE[cache_key] = fallback_stats
        return fallback_stats
    except Exception as e:
        print(
            f"[STATS] Error fetching ESPN stats for player {ath_id} "
            f"(season={season} -> {espn_year}): {e}",
            flush=True,
        )
        return None


def _supplement_with_search_queries(
    season: str,
    by_id: dict[str, dict[str, Any]],
    timeout: float = 15.0,
) -> None:
    """Fills in any active players found by search_player_by_name that were missed by byathlete."""
    for seed in ("a", "e", "i", "o", "u"):
        try:
            matches = search_player_by_name(seed, max_results=50, season=season) or []
        except Exception:
            continue

        for m in matches:
            ath_id = str(m.get("id") or "").strip()
            if not ath_id or ath_id in by_id:
                continue
            try:
                stats = get_player_9cat_stats(ath_id, season=season, timeout=timeout)
            except Exception:
                stats = None
            if stats:
                by_id[ath_id] = {
                    "name": m.get("full_name", "Unknown"),
                    "season": season,
                    **stats,
                }


def get_all_season_players_with_stats(
    season: str = CURRENT_SEASON,
    timeout: float = 15.0,
    max_workers: int = 8,
) -> list[dict[str, Any]]:
    """Returns active players and their 9-cat + FGA/FTA stats for `season`."""
    clean_season = (season or CURRENT_SEASON).strip()
    espn_year = season_to_espn_year(clean_season)
    payloads = _get_byathlete_payloads(espn_year, timeout=timeout)

    athletes_by_id: dict[str, dict[str, Any]] = {}
    inline_stats_by_id: dict[str, dict[str, Any]] = {}

    for payload in payloads:
        for p in _extract_athletes_from_byathlete_payload(payload):
            ath_id = p["id"]
            if ath_id not in athletes_by_id:
                athletes_by_id[ath_id] = p
            if ath_id not in inline_stats_by_id:
                extracted = _extract_season_avg_from_payload(payload, ath_id, clean_season, espn_year)
                if extracted:
                    _STATS_CACHE[(ath_id, espn_year)] = extracted
                    inline_stats_by_id[ath_id] = extracted

    results_by_id: dict[str, dict[str, Any]] = {}
    missing_ids: list[str] = []

    for ath_id, info in athletes_by_id.items():
        stats = inline_stats_by_id.get(ath_id)
        if stats:
            results_by_id[ath_id] = {
                "name": info["full_name"],
                "season": clean_season,
                **stats,
            }
        else:
            missing_ids.append(ath_id)

    if missing_ids:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            future_to_id = {
                pool.submit(get_player_9cat_stats, ath_id, clean_season, timeout): ath_id
                for ath_id in missing_ids
            }
            for fut in as_completed(future_to_id):
                ath_id = future_to_id[fut]
                try:
                    stats = fut.result()
                except Exception:
                    stats = None
                if stats:
                    info = athletes_by_id[ath_id]
                    results_by_id[ath_id] = {
                        "name": info["full_name"],
                        "season": clean_season,
                        **stats,
                    }

    _supplement_with_search_queries(clean_season, results_by_id, timeout=timeout)

    return list(results_by_id.values())