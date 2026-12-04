import asyncio
import json
import os
import threading
import time
import traceback
import flet as ft
from nba_data import CURRENT_SEASON, get_all_season_players_with_stats, get_player_9cat_stats
from evaluator import calculate_player_zscore, CAT_ORDER

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_TTL_SECONDS = 12 * 60 * 60  # Refresh automatically after 6 hours

CAT_LABELS = {
    "pts": "PTS",
    "reb": "REB",
    "ast": "AST",
    "stl": "STL",
    "blk": "BLK",
    "fg3m": "3PM",
    "fg_pct": "FG%",
    "ft_pct": "FT%",
    "tov": "TO",
}

# Shared across all Flet browser sessions in the server process
_SERVER_RANKS_CACHE: dict[str, dict] = {}
# Players added via Analyzer search that were missed by bulk byathlete fetches, per season
_SUPPLEMENTED_PLAYERS_BY_SEASON: dict[str, dict[str, dict]] = {}
_CACHE_LOCK = threading.Lock()


def _player_key(entry: dict) -> str:
    ath_id = str(entry.get("id") or entry.get("athlete_id") or "").strip()
    if ath_id:
        return f"id:{ath_id}"
    name = str(entry.get("name") or "").strip().lower()
    return f"name:{name}"


def _cache_file_path(season: str) -> str:
    safe_season = season.replace("/", "_")
    return os.path.join(BASE_DIR, f".ranks_cache_{safe_season}.json")


def _ensure_player_z_fields(players: list[dict]) -> list[dict]:
    """Ensures every cached player entry includes per-category Z-scores ('cats') and 'total_z'."""
    enriched: list[dict] = []
    for p in players:
        if "cats" in p and isinstance(p["cats"], dict) and "total_z" in p:
            enriched.append(p)
        else:
            total_z, cats = calculate_player_zscore(p)
            enriched.append({**p, "total_z": total_z, "cats": cats})
    return enriched


def _read_disk_cache(season: str) -> tuple[list[dict] | None, float]:
    path = _cache_file_path(season)
    if not os.path.exists(path):
        return None, 0.0
    try:
        with open(path, "r", encoding="utf-8") as f:
            payload = json.load(f)
        players = payload.get("players")
        updated_at = float(payload.get("updated_at") or 0.0)
        if isinstance(players, list) and players:
            return _ensure_player_z_fields(players), updated_at
    except Exception:
        pass
    return None, 0.0


def _write_disk_cache(season: str, players: list[dict], updated_at: float) -> None:
    path = _cache_file_path(season)
    tmp_path = f"{path}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump({"updated_at": updated_at, "players": players}, f)
        os.replace(tmp_path, path)
    except Exception:
        pass


def _refresh_supplemented_entries(season: str) -> dict[str, dict]:
    """Re-fetches latest 9-cat stats and recalculates Z-scores for supplemented players."""
    with _CACHE_LOCK:
        supplemented_map = dict(_SUPPLEMENTED_PLAYERS_BY_SEASON.get(season) or {})

    if not supplemented_map:
        return {}

    refreshed_map: dict[str, dict] = {}
    for key, supp in supplemented_map.items():
        ath_id = str(supp.get("id") or supp.get("athlete_id") or "").strip()
        updated = dict(supp)
        if ath_id:
            try:
                latest_stats = get_player_9cat_stats(ath_id, season=season)
                if isinstance(latest_stats, dict) and latest_stats:
                    updated.update(latest_stats)
            except Exception:
                pass
        total_z, cats = calculate_player_zscore(updated)
        updated["total_z"] = total_z
        updated["cats"] = cats
        refreshed_map[key] = updated

    with _CACHE_LOCK:
        _SUPPLEMENTED_PLAYERS_BY_SEASON[season] = refreshed_map

    return refreshed_map


def _merge_supplemented_players(
    season: str,
    scored: list[dict],
    refreshed_map: dict[str, dict] | None = None,
) -> list[dict]:
    """Re-applies any Analyzer-supplemented players missing from a fresh ranking build."""
    supplemented_map = (
        refreshed_map
        if refreshed_map is not None
        else (_SUPPLEMENTED_PLAYERS_BY_SEASON.get(season) or {})
    )
    if not supplemented_map:
        return scored

    existing_ids: set[str] = set()
    existing_names: set[str] = set()
    for p in scored:
        pid = str(p.get("id") or p.get("athlete_id") or "").strip()
        pname = str(p.get("name") or "").strip().lower()
        if pid:
            existing_ids.add(pid)
        if pname:
            existing_names.add(pname)

    merged = list(scored)
    for supp in supplemented_map.values():
        spid = str(supp.get("id") or supp.get("athlete_id") or "").strip()
        spname = str(supp.get("name") or "").strip().lower()
        if (spid and spid in existing_ids) or (spname and spname in existing_names):
            continue
        total_z, cats = calculate_player_zscore(supp)
        merged.append({**supp, "total_z": total_z, "cats": cats})

    return merged


def get_cached_ranked_players(
    season: str = CURRENT_SEASON,
    force_refresh: bool = False,
) -> tuple[list[dict], float]:
    """
    Returns (base_players_with_zscores, updated_timestamp).
    Serves from server memory first, then disk cache, and only hits ESPN when expired or forced.
    """
    now = time.time()

    with _CACHE_LOCK:
        mem_entry = _SERVER_RANKS_CACHE.get(season)
        if not force_refresh and mem_entry:
            if (now - mem_entry["updated_at"]) < CACHE_TTL_SECONDS:
                return mem_entry["players"], mem_entry["updated_at"]

        if not force_refresh:
            disk_players, disk_ts = _read_disk_cache(season)
            if disk_players and (now - disk_ts) < CACHE_TTL_SECONDS:
                _SERVER_RANKS_CACHE[season] = {"players": disk_players, "updated_at": disk_ts}
                return disk_players, disk_ts

    refreshed_supp = _refresh_supplemented_entries(season) if force_refresh else None
    raw_players = get_all_season_players_with_stats(season=season)
    scored: list[dict] = []
    for p in raw_players:
        total_z, cats = calculate_player_zscore(p)
        scored.append({**p, "total_z": total_z, "cats": cats})

    with _CACHE_LOCK:
        scored = _merge_supplemented_players(season, scored, refreshed_map=refreshed_supp)
        scored.sort(key=lambda x: float(x.get("total_z", 0.0)), reverse=True)
        for idx, entry in enumerate(scored, start=1):
            entry["rank"] = idx

        finished_at = time.time()
        _SERVER_RANKS_CACHE[season] = {"players": scored, "updated_at": finished_at}
    _write_disk_cache(season, scored, finished_at)

    return scored, finished_at


def ensure_player_in_ranks_cache(
    player_name: str,
    stats: dict,
    season: str = CURRENT_SEASON,
    player_id: str | None = None,
) -> bool:
    """
    Checks if a player is already in the cached ranks for `season`.
    If not present and `stats` is valid, computes Z-scores, records them in
    `_SUPPLEMENTED_PLAYERS_BY_SEASON` so future refreshes keep and refresh them,
    inserts into the server memory + disk cache, re-sorts by total_z, and
    reassigns ranks. Returns True if newly added.
    """
    clean_season = (season or CURRENT_SEASON).strip()
    if clean_season != CURRENT_SEASON or not player_name or not isinstance(stats, dict):
        return False

    norm_name = player_name.strip().lower()
    clean_id = str(player_id).strip() if player_id else ""

    entry_data = {
        "name": player_name.strip(),
        "season": clean_season,
        **stats,
    }
    if clean_id:
        entry_data["id"] = clean_id

    total_z, cats = calculate_player_zscore(entry_data)
    entry_data["total_z"] = total_z
    entry_data["cats"] = cats

    with _CACHE_LOCK:
        supp_bucket = _SUPPLEMENTED_PLAYERS_BY_SEASON.setdefault(clean_season, {})
        supp_bucket[_player_key(entry_data)] = entry_data

        mem_entry = _SERVER_RANKS_CACHE.get(clean_season)
        if not mem_entry:
            disk_players, disk_ts = _read_disk_cache(clean_season)
            if disk_players:
                mem_entry = {"players": disk_players, "updated_at": disk_ts}
                _SERVER_RANKS_CACHE[clean_season] = mem_entry
            else:
                return True

        players = mem_entry["players"]
        for existing in players:
            existing_id = str(existing.get("id") or existing.get("athlete_id") or "").strip()
            existing_name = str(existing.get("name") or "").strip().lower()
            if (clean_id and existing_id and clean_id == existing_id) or (existing_name == norm_name):
                return False

        updated_players = [*players, entry_data]
        updated_players.sort(key=lambda x: float(x.get("total_z", 0.0)), reverse=True)
        for idx, item in enumerate(updated_players, start=1):
            item["rank"] = idx

        updated_at = mem_entry.get("updated_at") or time.time()
        _SERVER_RANKS_CACHE[clean_season] = {
            "players": updated_players,
            "updated_at": updated_at,
        }
        _write_disk_cache(clean_season, updated_players, updated_at)
        return True


def warm_ranks_cache_in_background(season: str = CURRENT_SEASON) -> None:
    """Startup helper: populates memory/disk cache before the first user clicks Ranks."""
    def _worker():
        try:
            get_cached_ranked_players(season=season, force_refresh=False)
        except Exception:
            traceback.print_exc()

    threading.Thread(target=_worker, daemon=True).start()


def create_ranks_view(page: ft.Page, show_toast):
    base_players: list[dict] = []
    punted_cats: set[str] = set()
    is_loading = False

    status_text = ft.Text(
        f"Season: {CURRENT_SEASON} | Sorted by Total Z-Score (Delta)",
        size=13,
        color=ft.Colors.GREY_300,
    )
    table_container = ft.Container(
        content=ft.Text(f"Loading {CURRENT_SEASON} player rankings...", size=15),
        padding=ft.Padding.only(top=6),
    )

    total_z_header_text = ft.Text("Total Z", weight=ft.FontWeight.BOLD)
    row_entries: list[dict] = []
    table_ref: ft.DataTable | None = None

    def _format_updated_label(updated_at: float) -> str:
        if not updated_at:
            return ""
        age_min = max(0, int((time.time() - updated_at) // 60))
        if age_min == 0:
            return "Updated just now"
        if age_min < 60:
            return f"Updated {age_min}m ago"
        return f"Updated {age_min // 60}h {age_min % 60}m ago"

    def _build_table_once():
        nonlocal table_ref, row_entries
        columns = [
            ft.DataColumn(ft.Text("Rank", weight=ft.FontWeight.BOLD), numeric=True),
            ft.DataColumn(ft.Text("Player", weight=ft.FontWeight.BOLD)),
            ft.DataColumn(total_z_header_text, numeric=True),
            ft.DataColumn(ft.Text("GP", weight=ft.FontWeight.BOLD), numeric=True),
            ft.DataColumn(ft.Text("PTS", weight=ft.FontWeight.BOLD), numeric=True),
            ft.DataColumn(ft.Text("REB", weight=ft.FontWeight.BOLD), numeric=True),
            ft.DataColumn(ft.Text("AST", weight=ft.FontWeight.BOLD), numeric=True),
            ft.DataColumn(ft.Text("STL", weight=ft.FontWeight.BOLD), numeric=True),
            ft.DataColumn(ft.Text("BLK", weight=ft.FontWeight.BOLD), numeric=True),
            ft.DataColumn(ft.Text("3PM", weight=ft.FontWeight.BOLD), numeric=True),
            ft.DataColumn(ft.Text("FG%", weight=ft.FontWeight.BOLD), numeric=True),
            ft.DataColumn(ft.Text("FGA", weight=ft.FontWeight.BOLD), numeric=True),
            ft.DataColumn(ft.Text("FT%", weight=ft.FontWeight.BOLD), numeric=True),
            ft.DataColumn(ft.Text("FTA", weight=ft.FontWeight.BOLD), numeric=True),
            ft.DataColumn(ft.Text("TO", weight=ft.FontWeight.BOLD), numeric=True),
        ]

        entries: list[dict] = []
        rows: list[ft.DataRow] = []

        for item in base_players:
            rank_txt = ft.Text("#1", weight=ft.FontWeight.BOLD)
            z_txt = ft.Text("+0.00", weight=ft.FontWeight.BOLD)
            gp_val = int(item.get("gp") or 0)
            data_row = ft.DataRow(
                cells=[
                    ft.DataCell(rank_txt),
                    ft.DataCell(ft.Text(item["name"], weight=ft.FontWeight.W_600)),
                    ft.DataCell(z_txt),
                    ft.DataCell(ft.Text(f"{gp_val}")),
                    ft.DataCell(ft.Text(f"{item['pts']:.1f}")),
                    ft.DataCell(ft.Text(f"{item['reb']:.1f}")),
                    ft.DataCell(ft.Text(f"{item['ast']:.1f}")),
                    ft.DataCell(ft.Text(f"{item['stl']:.1f}")),
                    ft.DataCell(ft.Text(f"{item['blk']:.1f}")),
                    ft.DataCell(ft.Text(f"{item['fg3m']:.1f}")),
                    ft.DataCell(ft.Text(f"{item['fg_pct']:.1f}")),
                    ft.DataCell(ft.Text(f"{item['fga']:.1f}")),
                    ft.DataCell(ft.Text(f"{item['ft_pct']:.1f}")),
                    ft.DataCell(ft.Text(f"{item['fta']:.1f}")),
                    ft.DataCell(ft.Text(f"{item['tov']:.1f}")),
                ]
            )
            entries.append({
                "player": item,
                "name_lower": str(item.get("name", "")).lower(),
                "rank_txt": rank_txt,
                "z_txt": z_txt,
                "row": data_row,
            })
            rows.append(data_row)

        row_entries = entries
        table_ref = ft.DataTable(
            columns=columns,
            rows=rows,
            column_spacing=14,
            horizontal_margin=10,
            heading_row_height=38,
            data_row_min_height=34,
            data_row_max_height=38,
        )
        table_container.content = ft.Row([table_ref], scroll=ft.ScrollMode.AUTO)

    def update_table_in_place(filter_query: str = ""):
        nonlocal table_ref, row_entries
        if is_loading and not base_players:
            table_ref = None
            row_entries = []
            table_container.content = ft.Row([
                ft.ProgressRing(width=20, height=20, stroke_width=2.5),
                ft.Text(f"Fetching active {CURRENT_SEASON} players and computing Z-scores...", size=14),
            ], spacing=10)
            table_container.update()
            return

        if not base_players:
            table_ref = None
            row_entries = []
            table_container.content = ft.Text("No matching players found.", size=14)
            table_container.update()
            return

        rebuilt_container = False
        if table_ref is None or len(row_entries) != len(base_players):
            _build_table_once()
            rebuilt_container = True

        active_cats = [c for c in CAT_ORDER if c not in punted_cats]
        total_z_header_text.value = (
            f"Punt Z ({9 - len(punted_cats)}-Cat)" if punted_cats else "Total Z"
        )

        scored_entries: list[tuple[float, dict]] = []
        for entry in row_entries:
            cats_z = entry["player"].get("cats", {})
            adj_z = round(sum(float(cats_z.get(c, 0.0)) for c in active_cats), 2)
            scored_entries.append((adj_z, entry))

        scored_entries.sort(key=lambda pair: pair[0], reverse=True)

        q = (filter_query or "").strip().lower()
        ordered_rows: list[ft.DataRow] = []

        for idx, (z_val, entry) in enumerate(scored_entries, start=1):
            matches = (not q) or (q in entry["name_lower"])
            entry["row"].visible = matches
            entry["rank_txt"].value = f"#{idx}"
            entry["z_txt"].value = f"{z_val:+.2f}"
            entry["z_txt"].color = (
                ft.Colors.GREEN_400
                if z_val > 0
                else (ft.Colors.RED_400 if z_val < 0 else ft.Colors.GREY_300)
            )
            ordered_rows.append(entry["row"])

        table_ref.rows = ordered_rows
        if rebuilt_container:
            table_container.update()
        else:
            total_z_header_text.update()
            table_ref.update()

    punt_buttons: dict[str, ft.Container] = {}

    def _sync_punt_button_styles(only_cat: str | None = None):
        if only_cat and only_cat in punt_buttons:
            btn = punt_buttons[only_cat]
            btn.bgcolor = ft.Colors.RED_600 if only_cat in punted_cats else ft.Colors.GREEN_600
            btn.update()
            return

        for cat, btn in punt_buttons.items():
            is_punted = cat in punted_cats
            btn.bgcolor = ft.Colors.RED_600 if is_punted else ft.Colors.GREEN_600
            btn.update()

    def handle_punt_click(e, cat: str):
        if cat in punted_cats:
            punted_cats.remove(cat)
        else:
            if len(punted_cats) >= 8:
                show_toast("Keep at least 1 category active!")
                return
            punted_cats.add(cat)

        _sync_punt_button_styles(only_cat=cat)
        update_table_in_place(filter_input.value or "")

    def clear_punts(e):
        punted_cats.clear()
        _sync_punt_button_styles()
        update_table_in_place(filter_input.value or "")

    joined_cat_buttons: list[ft.Control] = []
    total_cats = len(CAT_ORDER)
    for idx, cat in enumerate(CAT_ORDER):
        is_first = idx == 0
        is_last = idx == total_cats - 1
        btn = ft.Container(
            content=ft.Text(
                CAT_LABELS[cat],
                size=12,
                weight=ft.FontWeight.BOLD,
                color=ft.Colors.WHITE,
            ),
            bgcolor=ft.Colors.GREEN_600,
            padding=ft.Padding.symmetric(horizontal=12, vertical=8),
            border=ft.Border.only(
                top=ft.BorderSide(1, ft.Colors.WHITE_24),
                bottom=ft.BorderSide(1, ft.Colors.WHITE_24),
                left=ft.BorderSide(1, ft.Colors.WHITE_24),
                right=ft.BorderSide(1, ft.Colors.WHITE_24) if is_last else ft.BorderSide(0, ft.Colors.TRANSPARENT),
            ),
            border_radius=ft.BorderRadius.only(
                top_left=6 if is_first else 0,
                bottom_left=6 if is_first else 0,
                top_right=6 if is_last else 0,
                bottom_right=6 if is_last else 0,
            ),
            ink=True,
            on_click=lambda e, c=cat: handle_punt_click(e, c),
        )
        punt_buttons[cat] = btn
        joined_cat_buttons.append(btn)

    punt_bar = ft.Row(
        [
            ft.Text("Categories (Green = Active, Red = Punt):", size=13, weight=ft.FontWeight.W_600),
            ft.Row(
                [
                    ft.Row(joined_cat_buttons, spacing=0),
                    ft.TextButton(
                        content=ft.Text("Reset"),
                        on_click=clear_punts,
                    ),
                ],
                scroll=ft.ScrollMode.AUTO,
                spacing=8,
            ),
        ],
        wrap=True,
        vertical_alignment=ft.CrossAxisAlignment.CENTER,
        spacing=10,
    )

    async def _refresh_async(force_refresh: bool):
        nonlocal base_players, is_loading, row_entries, table_ref
        is_loading = True
        status_text.value = f"Season: {CURRENT_SEASON} | Refreshing rankings..."
        status_text.update()
        if not base_players:
            update_table_in_place(filter_input.value or "")
        try:
            scored, updated_at = await asyncio.to_thread(
                get_cached_ranked_players,
                CURRENT_SEASON,
                force_refresh,
            )
            base_players = scored
            row_entries = []
            table_ref = None
            is_loading = False
            status_text.value = (
                f"Season: {CURRENT_SEASON} | {len(base_players)} active players | "
                f"{_format_updated_label(updated_at)}"
            )
            status_text.update()
            update_table_in_place(filter_input.value or "")
        except Exception as err:
            is_loading = False
            print("Ranks Load Error Traceback:", flush=True)
            traceback.print_exc()
            table_ref = None
            row_entries = []
            table_container.content = ft.Text(f"Failed to load ranks: {err}", color=ft.Colors.RED_400)
            table_container.update()

    def load_ranks(force_refresh: bool = False):
        if is_loading:
            return
        page.run_task(_refresh_async, force_refresh)

    def handle_filter_change(e):
        update_table_in_place(e.control.value or "")

    filter_input = ft.TextField(
        label="Filter player by name",
        hint_text="e.g. Giannis",
        expand=True,
        on_change=handle_filter_change,
        bgcolor=ft.Colors.with_opacity(0.75, ft.Colors.GREY_900),
    )

    header_row = ft.Row(
        [
            ft.Text(
                f"🏆 {CURRENT_SEASON} Player Rankings (by Total Z-Score)",
                size=18,
                weight=ft.FontWeight.BOLD,
            ),
            ft.Button(
                content=ft.Text("Refresh"),
                icon=ft.Icons.REFRESH,
                on_click=lambda e: load_ranks(force_refresh=True),
            ),
        ],
        alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
        vertical_alignment=ft.CrossAxisAlignment.CENTER,
    )

    top_controls = ft.Column(
        [
            header_row,
            status_text,
            punt_bar,
            filter_input,
        ],
        spacing=10,
    )

    scrollable_table_area = ft.Column(
        [table_container],
        scroll=ft.ScrollMode.AUTO,
        expand=True,
    )

    view = ft.Container(
        content=ft.Column(
            [
                top_controls,
                scrollable_table_area,
            ],
            spacing=10,
            expand=True,
        ),
        expand=True,
        padding=12,
        border_radius=8,
        bgcolor=ft.Colors.with_opacity(0.82, ft.Colors.GREY_900),
        border=ft.Border.all(1, ft.Colors.OUTLINE),
        visible=False,
    )

    return view, load_ranks