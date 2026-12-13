from quart import redirect, render_template, url_for

from app.services.credits import CREDIT_GROUPS, PROJECT_LINKS

from .blueprint import ui_bp

_CACHE_HEADERS = {"Cache-Control": "public, max-age=300"}


@ui_bp.get("/about")
async def about_page():
    html = await render_template("about.html", project_links=PROJECT_LINKS, credit_groups=CREDIT_GROUPS)
    return html, 200, _CACHE_HEADERS


@ui_bp.get("/credits")
async def credits_page():
    return redirect(url_for("ui.about_page") + "#credits", code=301)
