"""Build the static site from an exported Markdown snapshot."""

import argparse
import re
import shutil
import subprocess
import tempfile
from datetime import date
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

import pykatex
import yaml
from alectryon.html import ASSETS
from bs4 import BeautifulSoup
from jinja2 import Environment, FileSystemLoader, StrictUndefined
from markdown_it import MarkdownIt
from mdit_py_plugins.anchors import anchors_plugin
from mdit_py_plugins.attrs import attrs_block_plugin
from mdit_py_plugins.dollarmath import dollarmath_plugin
from pygments import highlight
from pygments.formatters import HtmlFormatter
from pygments.lexers import get_lexer_by_name
from pygments.util import ClassNotFound

from proofs import annotate

ROOT = Path(__file__).resolve().parent
TEMPLATE = Environment(
    loader=FileSystemLoader(ROOT / "templates"), autoescape=True, undefined=StrictUndefined
).get_template("page.html")
CODE = HtmlFormatter(style="material", nowrap=True, nobackground=True)


def math(tex, options):
    return pykatex.renderToString(tex, displayMode=options["display_mode"], output=pykatex.OUTPUT_MATHML)


def code(source, lang, attrs):
    try:
        lexer = get_lexer_by_name(lang)
    except ClassNotFound:
        return ""  # MarkdownIt escapes plain code.
    return '<pre class="highlight"><code>' + highlight(source, lexer, CODE) + "</code></pre>"


MARKDOWN = (
    MarkdownIt("commonmark", {"html": False, "highlight": code})
    .enable("table")
    .use(attrs_block_plugin, allowed=["id"])
    .use(anchors_plugin, max_level=6, permalink=True, permalinkBefore=True, permalinkSpace=False)
    .use(dollarmath_plugin, renderer=math, allow_labels=False, allow_space=False)
)


def parse_body(body, env):
    tokens = MARKDOWN.parse(body, env)
    fences = []
    for token in tokens:
        if token.type == "fence" and token.info.strip().split()[:1] == ["rocq"]:
            fences.append(token)
        if token.type == "inline":
            for child in token.children:
                if child.type == "text" and re.search(r"\[\[|file://", child.content):
                    raise ValueError("Replace vault references with public Markdown links")
    if fences:
        snippets = annotate([f.content for f in fences])
        for fence, snippet in zip(fences, snippets, strict=True):
            fence.type = "html_block"
            fence.content = snippet
    return tokens


def note_title(tokens, env):
    """Lift the first top-level heading into the page header, keeping its anchor."""
    for i, token in enumerate(tokens):
        if token.type != "heading_open" or token.tag != "h1" or token.level != 0:
            continue
        inline = tokens[i + 1]
        title = "".join(
            child.content for child in inline.children if child.type in ("text", "code_inline", "math_inline")
        ).strip()
        if not title:
            break
        del tokens[i : i + 3]  # heading_open, inline, heading_close
        return dict(
            title=title, title_id=token.attrGet("id"), title_html=MARKDOWN.renderInline(inline.content, env)
        )
    raise ValueError("published notes need a non-empty top-level # heading")


def render_body(tokens, env, *, note):
    # A note's initial ## sections already sit directly below its title. Later
    # # sections (and their subsections) need one extra level, as do legacy pages.
    shift = not note
    for token in tokens:
        if token.type in ("heading_open", "heading_close"):
            if token.tag == "h1" and token.level == 0:
                shift = True
            if shift or token.tag == "h1":
                token.tag = f"h{min(6, int(token.tag[1]) + 1)}"
    return MARKDOWN.renderer.render(tokens, MARKDOWN.options, env)


def article(path, url):
    text = path.read_text(encoding="utf-8")
    header, sep, body = text.removeprefix("---\n").partition("\n---\n")
    if not sep or not text.startswith("---\n"):
        raise ValueError(f"{path}: missing front matter")
    metadata = yaml.safe_load(header)
    note = url.startswith("/notes/")
    expected = {"title", "date"} if note else {"title"}
    if not isinstance(metadata, dict) or metadata.keys() != expected:
        raise ValueError(f"{path}: expected only {sorted(expected)}")
    published = date.fromisoformat(metadata["date"]) if "date" in metadata else None
    try:
        env = {}
        tokens = parse_body(body, env)
        heading = note_title(tokens, env) if note else dict(title=metadata["title"])
        html = render_body(tokens, env, note=note)
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        raise ValueError(f"{path.name}: {exc}") from exc
    return dict(url=url, date=published, body=html, **heading)


def check_links(output):
    """Internal destinations must exist in this build, including heading fragments."""
    targets = {}
    links = []
    for path in output.rglob("*"):
        if not path.is_file():
            continue
        url = "/" + path.relative_to(output).as_posix().removesuffix("index.html")
        targets[url] = set()
        if path.suffix == ".html":
            soup = BeautifulSoup(path.read_text(encoding="utf-8"), "html.parser")
            targets[url] = {tag["id"] for tag in soup.select("[id]")}
            for tag in soup.select("[href], [src]"):
                links.append((url, tag.get("href") or tag.get("src", "")))
    for url, link in links:
        ref = urlsplit(urljoin(url, link))
        if ref.scheme in ("http", "https", "mailto"):
            continue
        dest = unquote(ref.path)
        if (
            ref.scheme
            or ref.netloc
            or dest not in targets
            or (ref.fragment and unquote(ref.fragment) not in targets[dest])
        ):
            raise ValueError(f"{url}: broken or private link: {link}")


def build(pages, output):
    home = article(pages / "home.md", "/")

    def write(page, entries=None):
        path = output / page["url"].lstrip("/")
        if path.suffix != ".html":
            path = path / "index.html"
        path.parent.mkdir(parents=True, exist_ok=True)
        html = TEMPLATE.render(name=home["title"], page=page, entries=entries)
        path.write_text(html, encoding="utf-8")

    write(home)
    for category in ("notes", "posts"):
        entries = []
        for path in sorted((pages / category).glob("*.md")):
            if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", path.stem):
                raise ValueError(f"Invalid slug: {path.stem}")
            item = article(path, f"/{category}/{path.stem}/")
            write(item)
            entries.append(item)
        entries.sort(key=lambda a: (a["date"] or date.min, a["title"]), reverse=True)
        write(dict(url=f"/{category}/", title=category.title(), date=None, body=""), entries)
    write(dict(url="/404.html", title="Page not found", date=None, body='<p><a href="/">Back home</a></p>'))
    for asset in ("css/site.css", "img/header_bg.png"):
        (output / asset).parent.mkdir(exist_ok=True)
        shutil.copyfile(ROOT / "assets" / asset, output / asset)
    shutil.copyfile(Path(ASSETS.PATH) / "alectryon.css", output / "css/alectryon.css")
    (output / "css/code.css").write_text(CODE.get_style_defs(".highlight"), encoding="utf-8")
    (output / ".nojekyll").touch()
    check_links(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pages", type=Path, default=ROOT / "pages")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--preview", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as directory:
        output = Path(directory)
        build(args.pages, output)
        if args.preview:
            handler = partial(SimpleHTTPRequestHandler, directory=directory)
            with ThreadingHTTPServer(("127.0.0.1", 8000), handler) as server:
                print("Preview at http://127.0.0.1:8000/  (Ctrl-C to stop)", flush=True)
                server.serve_forever()
        elif not args.check:
            public = ROOT / "public"
            if public.exists():
                shutil.rmtree(public)
            shutil.copytree(output, public)
            print(f"Built {public}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError, yaml.YAMLError) as error:
        raise SystemExit(f"Build failed: {error}") from error
