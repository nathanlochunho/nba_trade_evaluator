import asyncio
import json
import os
import threading
import time
import traceback
import flet as ft
from nba_data import CURRENT_SEASON, get_all_season_players_with_stats
from evaluator import calculate_player_zscore, CAT_ORDER

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_TTL_SECONDS = 6 * 60 * 60  # Refresh automatically after 6 hours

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
_CACHE_LOCK = threading.Lock()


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

    raw_players = get_all_season_players_with_stats(season=season)
    scored: list[dict] = []
    for p in raw_players:
        total_z, cats = calculate_player_zscore(p)
        scored.append({**p, "total_z": total_z, "cats": cats})

    scored.sort(key=lambda x: x["total_z"], reverse=True)
    for idx, entry in enumerate(scored, start=1):
        entry["rank"] = idx

    finished_at = time.time()
    with _CACHE_LOCK:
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
    If not present and `stats` is valid, computes Z-scores, inserts into the
    server memory + disk cache, re-sorts by total_z, and reassigns ranks.
    Returns True if newly added.
    """
    clean_season = (season or CURRENT_SEASON).strip()
    if clean_season != CURRENT_SEASON or not player_name or not isinstance(stats, dict):
        return False

    norm_name = player_name.strip().lower()
    clean_id = str(player_id).strip() if player_id else ""

    with _CACHE_LOCK:
        mem_entry = _SERVER_RANKS_CACHE.get(clean_season)
        if not mem_entry:
            disk_players, disk_ts = _read_disk_cache(clean_season)
            if disk_players:
                mem_entry = {"players": disk_players, "updated_at": disk_ts}
                _SERVER_RANKS_CACHE[clean_season] = mem_entry
            else:
                return False

        players = mem_entry["players"]
        for existing in players:
            existing_id = str(existing.get("id") or existing.get("athlete_id") or "").strip()
            existing_name = str(existing.get("name") or "").strip().lower()
            if (clean_id and existing_id and clean_id == existing_id) or (existing_name == norm_name):
                return False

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

    def _format_updated_label(updated_at: float) -> str:
        if not updated_at:
            return ""
        age_min = max(0, int((time.time() - updated_at) // 60))
        if age_min == 0:
            return "Updated just now"
        if age_min < 60:
            return f"Updated {age_min}m ago"
        return f"Updated {age_min // 60}h {age_min % 60}m ago"

    def _compute_punted_rankings() -> list[dict]:
        """Re-computes total Z and rank purely in memory by excluding punted_cats."""
        active_cats = [c for c in CAT_ORDER if c not in punted_cats]
        ranked: list[dict] = []

        for item in base_players:
            cats_z = item.get("cats", {})
            adj_z = round(sum(float(cats_z.get(c, 0.0)) for c in active_cats), 2)
            ranked.append({**item, "adj_total_z": adj_z})

        ranked.sort(key=lambda x: x["adj_total_z"], reverse=True)
        for idx, entry in enumerate(ranked, start=1):
            entry["adj_rank"] = idx

        return ranked

    def render_table(filter_query: str = ""):
        if is_loading and not base_players:
            table_container.content = ft.Row([
                ft.ProgressRing(width=20, height=20, stroke_width=2.5),
                ft.Text(f"Fetching active {CURRENT_SEASON} players and computing Z-scores...", size=14),
            ], spacing=10)
            return

        ranked_list = _compute_punted_rankings()
        q = (filter_query or "").strip().lower()
        filtered = [item for item in ranked_list if not q or q in item["name"].lower()]

        if not filtered:
            table_container.content = ft.Text("No matching players found.", size=14)
            return

        total_col_label = (
            f"Punt Z ({9 - len(punted_cats)}-Cat)" if punted_cats else "Total Z"
        )

        columns = [
            ft.DataColumn(ft.Text("Rank", weight=ft.FontWeight.BOLD), numeric=True),
            ft.DataColumn(ft.Text("Player", weight=ft.FontWeight.BOLD)),
            ft.DataColumn(ft.Text(total_col_label, weight=ft.FontWeight.BOLD), numeric=True),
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

        rows: list[ft.DataRow] = []
        for item in filtered:
            z_val = item["adj_total_z"]
            z_color = (
                ft.Colors.GREEN_400
                if z_val > 0
                else (ft.Colors.RED_400 if z_val < 0 else ft.Colors.GREY_300)
            )
            rows.append(
                ft.DataRow(
                    cells=[
                        ft.DataCell(ft.Text(f"#{item['adj_rank']}", weight=ft.FontWeight.BOLD)),
                        ft.DataCell(ft.Text(item["name"], weight=ft.FontWeight.W_600)),
                        ft.DataCell(ft.Text(f"{z_val:+.2f}", weight=ft.FontWeight.BOLD, color=z_color)),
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
            )

        table = ft.DataTable(
            columns=columns,
            rows=rows,
            column_spacing=14,
            horizontal_margin=10,
            heading_row_height=38,
            data_row_min_height=34,
            data_row_max_height=38,
        )
        table_container.content = ft.Row([table], scroll=ft.ScrollMode.AUTO)

    punt_buttons: dict[str, ft.Container] = {}

    def _sync_punt_button_styles():
        for cat, btn in punt_buttons.items():
            is_punted = cat in punted_cats
            btn.bgcolor = ft.Colors.RED_600 if is_punted else ft.Colors.GREEN_600

    def handle_punt_click(e, cat: str):
        if cat in punted_cats:
            punted_cats.remove(cat)
        else:
            if len(punted_cats) >= 8:
                show_toast("Keep at least 1 category active!")
                return
            punted_cats.add(cat)

        _sync_punt_button_styles()
        render_table(filter_input.value or "")
        page.update()

    def clear_punts(e):
        punted_cats.clear()
        _sync_punt_button_styles()
        render_table(filter_input.value or "")
        page.update()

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
        nonlocal base_players, is_loading
        is_loading = True
        render_table(filter_input.value or "")
        page.update()
        try:
            scored, updated_at = await asyncio.to_thread(
                get_cached_ranked_players,
                CURRENT_SEASON,
                force_refresh,
            )
            base_players = scored
            status_text.value = (
                f"Season: {CURRENT_SEASON} | {len(base_players)} active players | "
                f"{_format_updated_label(updated_at)}"
            )
            is_loading = False
            render_table(filter_input.value or "")
            page.update()
        except Exception as err:
            is_loading = False
            print("Ranks Load Error Traceback:", flush=True)
            traceback.print_exc()
            table_container.content = ft.Text(f"Failed to load ranks: {err}", color=ft.Colors.RED_400)
            page.update()

    def load_ranks(force_refresh: bool = False):
        if is_loading:
            return
        page.run_task(_refresh_async, force_refresh)

    def handle_filter_change(e):
        render_table(e.control.value or "")
        page.update()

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

    view = ft.Container(
        content=ft.Column([
            header_row,
            status_text,
            punt_bar,
            filter_input,
            table_container,
        ], spacing=10),
        padding=12,
        border_radius=8,
        bgcolor=ft.Colors.with_opacity(0.82, ft.Colors.GREY_900),
        border=ft.Border.all(1, ft.Colors.OUTLINE),
        visible=False,
    )

    return view, load_ranks