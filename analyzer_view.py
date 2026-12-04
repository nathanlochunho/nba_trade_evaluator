import traceback
import flet as ft
from nba_data import search_player_by_name, get_player_9cat_stats, season_to_espn_year
from evaluator import evaluate_trade, CAT_ORDER
from ranks_view import ensure_player_in_ranks_cache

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


def build_zscore_diff_table(res: dict) -> ft.Container:
    team_a_cats = res.get("team_a_cats", {})
    team_b_cats = res.get("team_b_cats", {})
    cat_diffs = res.get("cat_diffs", {})

    total_a = float(res.get("team_a_score", 0.0))
    total_b = float(res.get("team_b_score", 0.0))
    total_diff = float(res.get("difference", total_b - total_a))

    columns = [
        ft.DataColumn(ft.Text("Side", weight=ft.FontWeight.BOLD)),
        *[
            ft.DataColumn(
                ft.Text(CAT_LABELS.get(cat, cat.upper()), weight=ft.FontWeight.BOLD),
                numeric=True,
            )
            for cat in CAT_ORDER
        ],
        ft.DataColumn(ft.Text("TOTAL", weight=ft.FontWeight.BOLD), numeric=True),
    ]

    team_a_cells = [
        ft.DataCell(ft.Text("Team A", weight=ft.FontWeight.BOLD)),
        *[ft.DataCell(ft.Text(f"{float(team_a_cats.get(cat, 0.0)):+.2f}")) for cat in CAT_ORDER],
        ft.DataCell(ft.Text(f"{total_a:+.2f}", weight=ft.FontWeight.BOLD)),
    ]

    team_b_cells = [
        ft.DataCell(ft.Text("Team B", weight=ft.FontWeight.BOLD)),
        *[ft.DataCell(ft.Text(f"{float(team_b_cats.get(cat, 0.0)):+.2f}")) for cat in CAT_ORDER],
        ft.DataCell(ft.Text(f"{total_b:+.2f}", weight=ft.FontWeight.BOLD)),
    ]

    diff_cells = [ft.DataCell(ft.Text("Diff (B-A)", weight=ft.FontWeight.BOLD))]
    for cat in CAT_ORDER:
        d_val = float(cat_diffs.get(cat, 0.0))
        if d_val > 0.05:
            diff_color = ft.Colors.GREEN_400
        elif d_val < -0.05:
            diff_color = ft.Colors.RED_400
        else:
            diff_color = ft.Colors.GREY_300

        diff_cells.append(
            ft.DataCell(
                ft.Text(
                    f"{d_val:+.2f}",
                    weight=ft.FontWeight.BOLD,
                    color=diff_color,
                )
            )
        )

    total_diff_color = (
        ft.Colors.GREEN_400
        if total_diff > 0
        else (ft.Colors.RED_400 if total_diff < 0 else ft.Colors.GREY_300)
    )
    diff_cells.append(
        ft.DataCell(
            ft.Text(
                f"{total_diff:+.2f}",
                weight=ft.FontWeight.BOLD,
                color=total_diff_color,
            )
        )
    )

    table = ft.DataTable(
        columns=columns,
        rows=[
            ft.DataRow(cells=team_a_cells),
            ft.DataRow(cells=team_b_cells),
            ft.DataRow(cells=diff_cells),
        ],
        column_spacing=14,
        horizontal_margin=10,
        heading_row_height=36,
        data_row_min_height=34,
        data_row_max_height=38,
    )

    return ft.Container(
        content=ft.Row([table], scroll=ft.ScrollMode.AUTO),
        padding=ft.Padding.only(top=6),
    )


def create_analyzer_view(page: ft.Page, show_toast) -> ft.Column:
    team_a_players: list[dict] = []
    team_b_players: list[dict] = []

    season_dropdown = ft.Dropdown(
        label="Select Season",
        value="2026-27",
        bgcolor=ft.Colors.with_opacity(0.85, ft.Colors.GREY_900),
        options=[
            ft.dropdown.Option("2024-25"),
            ft.dropdown.Option("2025-26"),
            ft.dropdown.Option("2026-27"),
        ],
    )

    list_a = ft.Column(spacing=10)
    list_b = ft.Column(spacing=10)

    def build_suggestions(query: str):
        matches = search_player_by_name(
            query,
            max_results=10,
            season=season_dropdown.value or "2026-27",
        )
        return [
            ft.AutoCompleteSuggestion(key=m["full_name"], value=m["full_name"])
            for m in (matches[:10] if matches else [])
        ]

    def handle_search(e, autocomplete: ft.AutoComplete):
        query = (e.data or "").strip()
        if len(query) < 2:
            autocomplete.suggestions = []
            autocomplete.update()
            return
        autocomplete.suggestions = build_suggestions(query)
        autocomplete.update()

    def on_select(e: ft.AutoCompleteSelectEvent, field: ft.TextField, autocomplete: ft.AutoComplete):
        field.value = e.selection.value
        autocomplete.update()

    input_a = ft.TextField(
        label="Give Player Name",
        hint_text="e.g. Stephen Curry",
        expand=True,
        bgcolor=ft.Colors.with_opacity(0.75, ft.Colors.GREY_900),
    )
    input_b = ft.TextField(
        label="Receive Player Name",
        hint_text="e.g. Seth Curry",
        expand=True,
        bgcolor=ft.Colors.with_opacity(0.75, ft.Colors.GREY_900),
    )

    autocomplete_a = ft.AutoComplete(suggestions=[], expand=True)
    autocomplete_a.content = input_a
    autocomplete_a.on_change = lambda e: handle_search(e, autocomplete_a)
    autocomplete_a.on_select = lambda e: on_select(e, input_a, autocomplete_a)

    autocomplete_b = ft.AutoComplete(suggestions=[], expand=True)
    autocomplete_b.content = input_b
    autocomplete_b.on_change = lambda e: handle_search(e, autocomplete_b)
    autocomplete_b.on_select = lambda e: on_select(e, input_b, autocomplete_b)

    result_column = ft.Column([
        ft.Text("Add up to 10 players on each side to evaluate.", size=16)
    ])

    result_card = ft.Container(
        content=result_column,
        padding=15,
        border_radius=8,
        bgcolor=ft.Colors.with_opacity(0.85, ft.Colors.GREY_900),
    )

    def remove_player(player_data: dict, team: str):
        target_list = team_a_players if team == "A" else team_b_players
        if player_data in target_list:
            target_list.remove(player_data)
        render_team_list(team)
        page.update()

    def clear_all(e):
        team_a_players.clear()
        team_b_players.clear()
        render_team_list("A")
        render_team_list("B")

        input_a.value = ""
        input_b.value = ""
        autocomplete_a.suggestions = []
        autocomplete_b.suggestions = []
        autocomplete_a.update()
        autocomplete_b.update()

        result_column.controls = [
            ft.Text("Add up to 10 players on each side to evaluate.", size=16)
        ]

        show_toast("Cleared all players from both teams!")
        page.update()

    def render_team_list(team: str):
        target_list = team_a_players if team == "A" else team_b_players
        target_view = list_a if team == "A" else list_b

        target_view.controls.clear()
        for p in target_list:
            card = ft.Container(
                content=ft.Row([
                    ft.Column([
                        ft.Text(
                            f"• {p['name']} ({p.get('season', season_dropdown.value)})",
                            weight=ft.FontWeight.BOLD,
                        ),
                        ft.Text(
                            f"PTS: {p.get('pts',0)} | REB: {p.get('reb',0)} | AST: {p.get('ast',0)} | "
                            f"STL: {p.get('stl',0)} | BLK: {p.get('blk',0)} | 3PM: {p.get('fg3m',0)} | "
                            f"FG%: {p.get('fg_pct',0)} (FGA: {p.get('fga',0)}) | "
                            f"FT%: {p.get('ft_pct',0)} (FTA: {p.get('fta',0)}) | TO: {p.get('tov',0)}",
                            size=12,
                        ),
                    ], expand=True),
                    ft.IconButton(
                        icon=ft.Icons.DELETE_OUTLINED,
                        icon_color=ft.Colors.RED_400,
                        tooltip="Remove Player",
                        on_click=lambda e, player=p, t=team: remove_player(player, t),
                    ),
                ], alignment=ft.MainAxisAlignment.SPACE_BETWEEN),
                padding=8,
                bgcolor=ft.Colors.with_opacity(0.75, ft.Colors.GREY_900),
                border=ft.Border.all(1, ft.Colors.OUTLINE_VARIANT),
                border_radius=5,
            )
            target_view.controls.append(card)

    def add_player(e, team: str):
        autocomplete = autocomplete_a if team == "A" else autocomplete_b
        input_field = input_a if team == "A" else input_b
        target_list = team_a_players if team == "A" else team_b_players

        if len(target_list) >= 10:
            show_toast("Maximum 10 players per side!")
            return

        player_name = (input_field.value or autocomplete.value or "").strip()
        if not player_name:
            return

        selected_season = season_dropdown.value or "2026-27"
        espn_yr = season_to_espn_year(selected_season)
        show_toast(f"Searching stats for '{player_name}' ({selected_season} / ESPN {espn_yr})...")

        matches = search_player_by_name(player_name, max_results=10, season=selected_season)
        if not matches:
            show_toast(f"Player '{player_name}' not found on ESPN roster.")
            return

        player_info = matches[0]
        stats = get_player_9cat_stats(player_info["id"], season=selected_season, bypass_cache=True)

        if not stats:
            show_toast(f"No stats found for {player_info['full_name']} in {selected_season}")
            return
        
        added_to_ranks = ensure_player_in_ranks_cache(
            player_name=player_info["full_name"],
            stats=stats,
            season=selected_season,
            player_id=player_info.get("id"),
        )
        if added_to_ranks:
            print(f"[RANKS CACHE] Supplemented '{player_info['full_name']}' from Analyzer search.", flush=True)

        target_list.append({"name": player_info["full_name"], "season": selected_season, **stats})

        autocomplete.value = ""
        autocomplete.suggestions = []
        input_field.value = ""

        render_team_list(team)
        show_toast(f"Added {player_info['full_name']} ({selected_season})!")
        page.update()

    def handle_eval(e):
        if not team_a_players or not team_b_players:
            show_toast("Please add players to BOTH sides before evaluating.")
            return

        try:
            res = evaluate_trade(team_a_players, team_b_players)

            team_a_str = ", ".join(
                [f"{p['name']} ({p['total']:+.2f})" for p in res.get("team_a_players", [])]
            )
            team_b_str = ", ".join(
                [f"{p['name']} ({p['total']:+.2f})" for p in res.get("team_b_players", [])]
            )

            result_column.controls = [
                ft.Text("📊 Trade Comparison Summary (9-Cat Z-Scores)", size=20, weight=ft.FontWeight.BOLD),
                ft.Text(
                    f"Team A Gives ({len(team_a_players)} player(s)): {team_a_str}",
                    size=14,
                    weight=ft.FontWeight.W_500,
                ),
                ft.Text(
                    f"Team B Gives ({len(team_b_players)} player(s)): {team_b_str}",
                    size=14,
                    weight=ft.FontWeight.W_500,
                ),
                ft.Divider(),
                ft.Text(
                    f"Verdict: {res.get('status', 'Evaluated')}",
                    size=18,
                    weight=ft.FontWeight.BOLD,
                    color=res.get("status_color", ft.Colors.WHITE),
                ),
                ft.Text(f"Team A Total Z-Score: {res.get('team_a_score', 0):+.2f}"),
                ft.Text(f"Team B Total Z-Score: {res.get('team_b_score', 0):+.2f}"),
                ft.Text(f"Net Z-Score Difference: {res.get('difference', 0):+.2f}"),
                ft.Divider(),
                ft.Text("Category Z-Score Breakdown (Team B − Team A)", size=15, weight=ft.FontWeight.W_600),
                build_zscore_diff_table(res),
            ]
            page.update()

        except Exception as err:
            print("Evaluation Error Traceback:", flush=True)
            traceback.print_exc()
            show_toast(f"Eval Error: {err}")

    input_a.on_submit = lambda e: add_player(e, "A")
    input_b.on_submit = lambda e: add_player(e, "B")

    return ft.Column([
        season_dropdown,
        ft.Divider(),
        ft.ResponsiveRow([
            ft.Container(
                content=ft.Column([
                    ft.Text("Players Giving (Team A)", size=16, weight=ft.FontWeight.W_600),
                    ft.Row([
                        autocomplete_a,
                        ft.IconButton(ft.Icons.ADD, on_click=lambda e: add_player(e, "A")),
                    ]),
                    list_a,
                ]),
                col={"sm": 6},
                padding=10,
                border_radius=8,
                bgcolor=ft.Colors.with_opacity(0.72, ft.Colors.GREY_900),
                border=ft.Border.all(1, ft.Colors.OUTLINE),
            ),
            ft.Container(
                content=ft.Column([
                    ft.Text("Players Receiving (Team B)", size=16, weight=ft.FontWeight.W_600),
                    ft.Row([
                        autocomplete_b,
                        ft.IconButton(ft.Icons.ADD, on_click=lambda e: add_player(e, "B")),
                    ]),
                    list_b,
                ]),
                col={"sm": 6},
                padding=10,
                border_radius=8,
                bgcolor=ft.Colors.with_opacity(0.72, ft.Colors.GREY_900),
                border=ft.Border.all(1, ft.Colors.OUTLINE),
            ),
        ]),
        ft.Container(height=10),
        ft.Row([
            ft.Button(content=ft.Text("Evaluate 9-Cat Trade"), on_click=handle_eval),
            ft.Button(
                content=ft.Text("Clear All Players"),
                icon=ft.Icons.CLEAR_ALL,
                icon_color=ft.Colors.RED_400,
                on_click=clear_all,
            ),
        ], spacing=10),
        ft.Container(height=10),
        result_card,
    ])