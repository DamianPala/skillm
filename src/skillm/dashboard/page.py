from functools import lru_cache
from importlib.resources import files


@lru_cache(maxsize=1)
def page_css() -> str:
    return (
        files("skillm.dashboard")
        .joinpath("assets/page.css")
        .read_text(encoding="utf-8")
    )


@lru_cache(maxsize=1)
def page_js() -> str:
    return (
        files("skillm.dashboard").joinpath("assets/page.js").read_text(encoding="utf-8")
    )


@lru_cache(maxsize=1)
def page_html() -> str:
    return (
        files("skillm.dashboard")
        .joinpath("assets/page.html")
        .read_text(encoding="utf-8")
    )


@lru_cache(maxsize=1)
def bounce_html() -> str:
    return (
        files("skillm.dashboard")
        .joinpath("assets/bounce.html")
        .read_text(encoding="utf-8")
    )


@lru_cache(maxsize=1)
def dashboard_page() -> str:
    return (
        page_html()
        .replace("__PAGE_CSS_ASSET__", page_css())
        .replace("__PAGE_JS_ASSET__", page_js())
    )
