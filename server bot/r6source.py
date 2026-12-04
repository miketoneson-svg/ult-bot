"""Rainbow Six Siege operator icons, fetched at runtime from an npm package (default: r6operators by marcopixel, MIT).

Why npm/jsDelivr instead of scraping a website: package files are stable, versioned and machine-readable, so this
doesn't break when a website redesigns. Hosts used (and nothing else): registry.npmjs.org, data.jsdelivr.com,
cdn.jsdelivr.net. Every URL is built from a validated package name and validated icon ids.

Kept free of discord/aiohttp imports on purpose: the HTTP session is passed in, so this module is easy to test.
"""
import json
import re
import unicodedata

DEFAULT_PACKAGE = "r6operators"
USER_AGENT = "server-bot R6 operator importer (discord bot)"
MAX_SVG_BYTES = 200_000
MAX_EMOJI_BYTES = 256 * 1024  # Discord's limit for emoji / role icon images

# Role names use these spellings. Only applied if the name normalises to the same thing as the icon id (see display_name).
DISPLAY_OVERRIDES = {"iq": "IQ", "jager": "Jäger", "capitao": "Capitão", "tubarao": "Tubarão"}

_PKG_RE = re.compile(r"^(@[a-z0-9][a-z0-9._~-]*/)?[a-z0-9][a-z0-9._~-]*$")
_ICON_RE = re.compile(r"^/dist/icons/([a-z0-9_]{2,32})\.svg$")  # {2,32} [a-z0-9_] is exactly Discord's emoji-name rule
_VER_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")
_HEX_RE = re.compile(r"^[0-9a-fA-F]{6}$")
_UNSAFE_SVG = re.compile(
    r"<\s*(?:script|foreignobject|image|iframe)\b|<!ENTITY|<!DOCTYPE[^>]*\[|(?:xlink:)?href\s*=\s*[\"']\s*(?:https?:|file:|data:|//)",
    re.I,
)


class SourceError(Exception):
    """Something went wrong getting operator data. The message is safe to show to users."""


def valid_package(name: str) -> bool:
    return bool(name) and len(name) <= 100 and bool(_PKG_RE.fullmatch(name))


def valid_color(text: str) -> str | None:
    text = (text or "").strip().lstrip("#")
    return text.lower() if _HEX_RE.fullmatch(text) else None


def _ascii_key(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower())


# ------------------------------------------------------------------ parsing / filtering (pure)
def _walk(nodes, prefix=""):
    for node in nodes or []:
        name = str(node.get("name", ""))
        if node.get("type") == "directory" or "files" in node:
            yield from _walk(node.get("files"), f"{prefix}/{name.strip('/')}")
        else:
            yield name if name.startswith("/") else f"{prefix}/{name}"


def parse_icon_ids(listing: dict) -> list[str]:
    """Operator ids from a jsDelivr file listing. Accepts the flat form ({'files':[{'name':'/dist/icons/ace.svg'}]})
    and the nested tree form. Anything whose id isn't a valid emoji name is dropped, so ids are always safe to use in URLs."""
    paths = _walk(listing.get("files") if isinstance(listing, dict) else None)
    return sorted({m.group(1) for p in paths if (m := _ICON_RE.match(p))})


def select_ops(ids: list[str], only: str | None = None, include_recruits: bool = False) -> tuple[list[str], list[str]]:
    """Applies the user's filters. Returns (chosen ids, names from `only` that matched nothing)."""
    pool = [i for i in ids if include_recruits or not i.startswith("recruit")]
    if not only:
        return pool, []
    wanted = [t for t in re.split(r"[,\n;]+|\s{2,}", only) if t.strip()]
    if len(wanted) <= 1:  # 'buck ash' typed with single spaces
        wanted = [t for t in re.split(r"[\s,;]+", only) if t]
    by_key = {_ascii_key(i): i for i in pool}
    chosen, unknown = [], []
    for token in wanted:
        op = by_key.get(_ascii_key(token))
        if op is None:
            unknown.append(token.strip())
        elif op not in chosen:
            chosen.append(op)
    return chosen, unknown


# Adobe Illustrator exports an empty <foreignObject .../> inside <switch> as boilerplate. It holds nothing, so drop it
# instead of rejecting the icon (any foreignObject WITH content still fails the safety check below).
_EMPTY_FOREIGN = re.compile(r"<foreignObject\b[^>]*/>", re.I)


def svg_is_safe(svg: str) -> bool:
    return svg.lstrip().startswith(("<svg", "<?xml", "<!--")) and not _UNSAFE_SVG.search(svg)


def recolor_svg(svg: str, color: str) -> str:
    """Sets the icon colour by putting fill/color on the root <svg>. Icons that use currentColor or no fill pick it up."""
    match = re.search(r"<svg\b[^>]*>", svg, re.I)
    if not match:
        raise SourceError("that file isn't an SVG")
    root = re.sub(r'\s(?:fill|color)\s*=\s*"[^"]*"', "", match.group(0))
    root = root.replace("<svg", f'<svg fill="#{color}" color="#{color}"', 1)
    return svg[:match.start()] + root + svg[match.end():]


# ------------------------------------------------------------------ SVG -> PNG (Discord doesn't accept SVG)
def _backend():
    try:
        import resvg_py
        return "resvg", resvg_py
    except ImportError:
        pass
    try:
        import cairosvg
        return "cairosvg", cairosvg
    except (ImportError, OSError):  # OSError: cairosvg installed but the system cairo library is missing
        return None, None


def have_renderer() -> bool:
    return _backend()[0] is not None


def render_png(svg: str) -> bytes:
    name, lib = _backend()
    try:
        if name == "resvg":
            out = lib.svg_to_bytes(svg_string=svg)
        elif name == "cairosvg":
            out = lib.svg2png(bytestring=svg.encode("utf-8"))
        else:
            raise SourceError("no SVG renderer is installed (add resvg-py to requirements.txt)")
    except SourceError:
        raise
    except Exception as e:  # a malformed icon shouldn't crash the whole import
        raise SourceError(f"couldn't render the icon: {e}") from e
    png = bytes(out)  # some versions return a list of ints
    if not png.startswith(b"\x89PNG"):
        raise SourceError("the renderer didn't produce a PNG")
    if len(png) > MAX_EMOJI_BYTES:
        raise SourceError("the rendered icon is over Discord's 256 KB limit")
    return png


# ------------------------------------------------------------------ network (session is passed in)
async def _get_bytes(session, url: str, limit: int) -> bytes:
    host = url.split("/")[2]
    async with session.get(url, headers={"User-Agent": USER_AGENT}) as resp:
        if resp.status != 200:
            raise SourceError(f"{host} answered {resp.status}")
        if resp.content_length and resp.content_length > limit:
            raise SourceError(f"{host} sent something too large")
        data = await resp.read()
    if len(data) > limit:
        raise SourceError(f"{host} sent something too large")
    return data


async def latest_version(session, package: str) -> str:
    """Pins the run to one exact version. If the npm registry can't be reached, falls back to jsDelivr's 'latest' tag."""
    url = "https://registry.npmjs.org/" + package.replace("/", "%2F") + "/latest"
    try:
        version = json.loads(await _get_bytes(session, url, 1_000_000)).get("version")
    except Exception:
        return "latest"
    return version if isinstance(version, str) and _VER_RE.fullmatch(version) else "latest"


async def list_operator_ids(session, package: str, version: str) -> list[str]:
    data = await _get_bytes(session, f"https://data.jsdelivr.com/v1/package/npm/{package}@{version}/flat", 5_000_000)
    try:
        ids = parse_icon_ids(json.loads(data))
    except ValueError as e:
        raise SourceError("the icon listing wasn't valid JSON") from e
    if not ids:
        raise SourceError(f"found no operator icons in {package} (check the package name)")
    return ids


async def fetch_svg(session, package: str, version: str, op_id: str) -> str:
    raw = await _get_bytes(session, f"https://cdn.jsdelivr.net/npm/{package}@{version}/dist/icons/{op_id}.svg", MAX_SVG_BYTES)
    svg = _EMPTY_FOREIGN.sub("", raw.decode("utf-8", errors="replace"))
    if not svg_is_safe(svg):
        raise SourceError("that icon file looked unsafe, so I skipped it")
    return svg
