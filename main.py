import os
import flet as ft
from analyzer_view import create_analyzer_view
from ranks_view import create_ranks_view, warm_ranks_cache_in_background

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ASSETS_DIR = os.path.join(BASE_DIR, "assets")

# Put your image at <project>/assets/bg.jpg (or set a direct https:// URL).
# Set to "" (empty string) to disable the background image anytime.
BACKGROUND_IMAGE_SRC = "bg.jpg"


def main(page: ft.Page):
    page.title = "NBA 9-Cat Trade Evaluator"
    page.theme_mode = ft.ThemeMode.DARK
    page.padding = 0

    def show_toast(msg: str):
        print(f"[UI TOAST] {msg}", flush=True)
        page.snack_bar = ft.SnackBar(ft.Text(str(msg)))
        page.snack_bar.open = True
        page.update()

    analyzer_view = create_analyzer_view(page, show_toast)
    ranks_view, load_ranks = create_ranks_view(page, show_toast)

    analyzer_scroll_area = ft.Column(
        [analyzer_view],
        scroll=ft.ScrollMode.AUTO,
        expand=True,
    )

    def handle_page_change(e):
        selected_vals = list(e.control.selected or ["analyzer"])
        active = selected_vals[0] if selected_vals else "analyzer"
        is_ranks = active == "ranks"
        analyzer_scroll_area.visible = not is_ranks
        ranks_view.visible = is_ranks
        if is_ranks:
            load_ranks(force_refresh=False)
        else:
            page.update()

    switcher = ft.SegmentedButton(
        selected=["analyzer"],
        allow_multiple_selection=False,
        on_change=handle_page_change,
        segments=[
            ft.Segment(value="analyzer", label=ft.Text("Analyzer"), icon=ft.Icon(ft.Icons.SWAP_HORIZ)),
            ft.Segment(value="ranks", label=ft.Text("Ranks"), icon=ft.Icon(ft.Icons.LEADERBOARD)),
        ],
    )

    bg_src = (BACKGROUND_IMAGE_SRC or "").strip()
    is_url = bg_src.startswith(("http://", "https://"))
    has_local_asset = bool(bg_src) and not is_url and os.path.exists(os.path.join(ASSETS_DIR, bg_src))
    use_bg_image = is_url or has_local_asset
    bg_image = ft.DecorationImage(src=bg_src, fit=ft.BoxFit.COVER) if use_bg_image else None

    page.add(
        ft.Container(
            expand=True,
            bgcolor=ft.Colors.with_opacity(0.65, ft.Colors.BLACK) if use_bg_image else "#121212",
            image=bg_image,
            content=ft.SafeArea(
                expand=True,
                content=ft.Container(
                    expand=True,
                    padding=ft.Padding.only(left=15, right=15, top=20, bottom=20),
                    content=ft.Column(
                        [
                            ft.Text("🏀 NBA 9-Cats Trade Evaluator", size=24, weight=ft.FontWeight.BOLD),
                            switcher,
                            analyzer_scroll_area,
                            ranks_view,
                        ],
                        spacing=10,
                        expand=True,
                    ),
                ),
            ),
        )
    )


if __name__ == "__main__":
    warm_ranks_cache_in_background()
    is_mobile_packaging = os.environ.get("SERIOUS_PYTHON_SITE_PACKAGES") is not None
    if is_mobile_packaging:
        ft.app(main, assets_dir=ASSETS_DIR if os.path.isdir(ASSETS_DIR) else None)
    else:
        port = int(os.environ.get("PORT", 10000))
        os.environ["FLET_SERVER_PORT"] = str(port)
        os.environ["FLET_SERVER_IP"] = "0.0.0.0"
        os.environ["FLET_FORCE_WEB_SERVER"] = "true"
        assets_arg = ASSETS_DIR if os.path.isdir(ASSETS_DIR) else None
        if os.name == "nt":
            ft.run(main, port=port, host="0.0.0.0", view=ft.AppView.WEB_BROWSER, assets_dir=assets_arg)
        else:
            ft.run(main, port=port, host="0.0.0.0", assets_dir=assets_arg)