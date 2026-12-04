"""Plugin: fetch latest headlines from sanook.com (Thai news portal).

Sanook.com has no public RSS feed, so we scrape https://www.sanook.com/news/.
Headlines live inside <a> tags linking to article pages whose URLs contain a
numeric id, e.g. https://www.sanook.com/news/9912706/slug. The human title is
usually the anchor's title="..." attribute (the inner content is just an
image), so we prefer that and fall back to inner text. If direct scraping
yields nothing we retry through the r.jina.ai text proxy.
"""

import html
import re

import aiohttp

from bot.plugin_api import Plugin as BasePlugin, PluginTool

NEWS_URL = "https://www.sanook.com/news/"
PROXY_URL = "https://r.jina.ai/" + NEWS_URL
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

# <a ... href="article url" ...>inner</a>
LINK_RE = re.compile(
    r'<a\b([^>]*href="(https?://(?:www\.)?sanook\.com/[a-z0-9-]+/\d{4,}[^"]*)"[^>]*)>'
    r"(.*?)</a>",
    re.DOTALL,
)
TITLE_ATTR_RE = re.compile(r'title="([^"]+)"')
# Markdown mode (r.jina.ai): [title](url)
MD_LINK_RE = re.compile(
    r"\[([^\[\]]+)\]\((https?://(?:www\.)?sanook\.com/[a-z0-9-]+/\d{4,}[^)]*)\)"
)
TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")


def _clean(text: str) -> str:
    return WS_RE.sub(" ", html.unescape(TAG_RE.sub("", text))).strip()


class Plugin(BasePlugin):
    def setup(self) -> None:
        self.ctx.log.info("sanook_news plugin ready")

    def tools(self) -> list[PluginTool]:
        return [
            PluginTool(
                name="sanook_latest_news",
                description=(
                    "Fetch the latest headlines from sanook.com (Thai news portal). "
                    "Returns a numbered list of recent article titles with URLs."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "limit": {
                            "type": "integer",
                            "description": "How many headlines to return (1-10, default 5)",
                        },
                    },
                    "additionalProperties": False,
                },
                handler=self._latest_news,
            )
        ]

    async def _get_text(self, url: str) -> str:
        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(
            timeout=timeout, headers={"User-Agent": USER_AGENT}
        ) as http:
            async with http.get(url) as resp:
                resp.raise_for_status()
                return await resp.text(errors="ignore")

    def _extract(self, raw: str, markdown_mode: bool) -> list[tuple[str, str]]:
        pairs: list[tuple[str, str]] = []
        seen: set[str] = set()
        if markdown_mode:
            for m in MD_LINK_RE.finditer(raw):
                title, url = _clean(m.group(1)), m.group(2).split("?")[0].rstrip("/")
                if len(title) >= 10 and url not in seen:
                    seen.add(url)
                    pairs.append((title, url))
            return pairs

        for m in LINK_RE.finditer(raw):
            attrs, url, inner = m.group(1), m.group(2).split("?")[0].rstrip("/"), m.group(3)
            tm = TITLE_ATTR_RE.search(attrs)
            title = _clean(tm.group(1)) if tm else _clean(inner)
            if len(title) >= 10 and url not in seen:
                seen.add(url)
                pairs.append((title, url))
        return pairs

    async def _latest_news(self, args: dict, session) -> str:
        try:
            limit = int(args.get("limit") or 5)
        except (TypeError, ValueError):
            limit = 5
        limit = max(1, min(limit, 10))

        pairs: list[tuple[str, str]] = []
        errors: list[str] = []
        # 1) direct scrape of the raw HTML page
        try:
            pairs = self._extract(await self._get_text(NEWS_URL), markdown_mode=False)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"direct: {exc.__class__.__name__}")
        # 2) fallback: text-rendering proxy
        if not pairs:
            try:
                pairs = self._extract(await self._get_text(PROXY_URL), markdown_mode=True)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"proxy: {exc.__class__.__name__}")

        if not pairs:
            self.ctx.log.warning("sanook scrape failed: %s", "; ".join(errors))
            return (
                "ERROR: could not extract sanook.com headlines ("
                + "; ".join(errors or ["no matches"])
                + ")"
            )

        lines = [f"{i + 1}. {t}\n   {u}" for i, (t, u) in enumerate(pairs[:limit])]
        return "Latest news from sanook.com:\n" + "\n".join(lines)
