"""bili article: write a 专栏 (column article) — draft, upload images, publish, edit, delete, read.

The creative-center article API is not wrapped by `bilibili-api`, so these are the same requests the
web editor makes. Notes that cost us a few rounds of debugging:

* The category field is **`category`**, not `category_id` — the latter is silently stored as
  `template_id`, and the article then shows up with no category.
* `submit` validates field by field and rejects a bare `aid`: `title`, `content`, `category`,
  `reprint` must all be present, or you get 20022 / 20023 / 20027 / 20028 in that order. With no
  category it always fails with 20022, so `publish` refuses early instead of letting B站 report it.
* Uploading an image wants a **`data:` URI**, not raw base64 (`-400` 请求错误 otherwise).
* Editing a published article goes through `article/update`; `submit` would create a new one.
  `update` re-enters review, so the article is briefly `in_audit`: the **public** `x/article/view`
  answers 404 while that lasts, but the **author-side** `x/article/creative/article/view` keeps
  working — which is why every read here goes through the author-side endpoints.
* `x/article/creative/draft/view` only serves drafts; on a published article it answers
  `47030 该草稿已失效`, so the two reads are not interchangeable.
* `<pre>` / `<code>` are not in the editor's tag whitelist and get demoted to plain text, which
  destroys a code block's line breaks *and* its alignment (runs of spaces collapse). Render code as
  an image instead — see `ALLOWED_TAGS`.
"""

from __future__ import annotations

import asyncio
import base64
import mimetypes
import re
import sys
import time
from pathlib import Path
from typing import Any, Optional

import typer
from bilibili_api.utils.network import Api

from .. import config, guard, output
from ..errors import BiliError
from ..runtime import iso_time, run

app = typer.Typer(help="专栏：建草稿、传图、发布、编辑、删除、读取正文。", no_args_is_help=True)

BASE = "https://api.bilibili.com/x/article/creative"
CATEGORIES = "https://api.bilibili.com/x/article/categories"
# Preview links come in two shapes: `/read/preview/53767611` (no `c` after `preview`) and
# `/read/cv53767611`. Both branches are captured and whichever is set wins — reading only
# group(1) produced int(None) for the preview shape, and submit had already gone through by
# then, so the command reported an error for an article that was already published.
ARTICLE_ID_RE = re.compile(r"/read/(?:preview/)?cv?(\d+)|/(\d{6,})$")

# Content states. The public endpoint answers -404 while an article is in review; the
# author-side one keeps working.
STATES = {-2: "审核中", 0: "已发布", 1: "待审核", 2: "未通过"}

# Polling faster than this only hammers the endpoint; the audit state does not move that fast.
MIN_WATCH_INTERVAL = 10

# Tags the editor keeps as-is. Anything else is demoted to plain text, which also destroys a
# code block's line breaks and alignment — render code as an image instead.
#
# `strong` / `blockquote` / the list tags were verified on 2026-11-08: all of them survive a
# publish round-trip through `show --raw` unchanged. `hr` did **not** — a published `<hr>` is
# gone from the stored body, so it is deliberately not whitelisted and gets reported as dropped.
ALLOWED_TAGS = (
    "p", "span", "br", "h1", "figure", "img", "figcaption", "a",
    "strong", "blockquote", "ul", "ol", "li",
)

# The article editor has no AI-declaration field (video uploads do). This is a body-level
# stopgap: `--ai` appends one paragraph of notice, and re-running replaces or removes it
# rather than stacking copies. When the editor grows a real field, swap this for that field
# and callers do not need to change.
#
# A notice has to support attribution and reproduction, so it says something concrete: the
# runtime, the model and the agent each get a line. Those three can only come from the
# caller — the tool does not assume which runtime it runs in, and cannot know which model is
# behind it. A field with no value is omitted, never invented.
AI_NOTICE_STEM = "本内容由 AI 参与创作。"
# The notice separates its lines with <br>, so `[^<]*` cannot be used: it stops at the first
# <br> and never matches. <br> may appear anywhere; nothing else inside the paragraph is a tag.
AI_NOTICE_RE = re.compile(r"\s*<p>\s*本内容由 AI 参与创作(?:[^<]|<br\s*/?>)*</p>\s*$")



def _ai_notice_text(client: str = "", model: str = "", agent: str = "") -> str:
    """Join the notice items one per line. Empty items are skipped, never filled in.

    `feat.` follows the generator's name, so the model reads as a co-contributor rather
    than a tool the agent merely drove.
    """
    a = agent.strip().rstrip("。")
    m = model.strip().rstrip("。")
    c = client.strip().rstrip("。")

    lines = [AI_NOTICE_STEM]
    if a and m:
        lines.append(f"智能体：{a} feat. {m}")   # `feat.` needs a name in front of it
    elif a:
        lines.append(f"智能体：{a}")
    elif m:
        lines.append(f"模型：{m}")               # no name, no `feat.`
    if c:
        lines.append(f"运行时：{c}")
    return "<br>".join(lines)


TAG_RE = re.compile(r"<\s*([a-z0-9]+)", re.I)
BR_RE = re.compile(r"<br\s*/?>", re.I)
P_RE = re.compile(r"</p>", re.I)
ANY_TAG_RE = re.compile(r"<[^>]+>")


# ── HTTP ─────────────────────────────────────────────────────────────────────


def _api(path: str, method: str, cred) -> Api:
    """One creative-center call.

    `verify=True` requires the credential, and the library appends `csrf` to `data` by itself for
    non-GET calls (unless `no_csrf` is set). POST bodies therefore go through `update_data`, never
    `update_params` — the latter replaces the whole params dict and would drop csrf.
    """
    return Api(url=f"{BASE}/{path}", method=method, verify=True, credential=cred)


async def _get(path: str, cred, **params: Any) -> Any:
    return await _api(path, "GET", cred).update_params(**params).result


async def _post(path: str, cred, **data: Any) -> Any:
    return await _api(path, "POST", cred).update_data(**data).result


async def _post_article(path: str, cred, **data: Any) -> Any:
    """Save-style calls: translate Bilibili's rate-limit codes into actionable errors."""
    try:
        return await _post(path, cred, **data)
    except Exception as exc:
        code = getattr(exc, "code", None)
        if code == 20019:
            raise BiliError(
                "api_error",
                "刚发布 / 刚改过的文章有冷却，短时间不能再提交。",
                hint="等几分钟再试。这是 B 站侧的冷却，不是本地限流——等它自然过期。",
                detail={"bili_code": 20019},
            ) from exc
        if code == 37109:
            # The per-day cap comes from Bilibili and depends on the account level; the local
            # guard cannot predict it, so it is reported as-is instead of being modelled.
            raise BiliError(
                "rate_limited",
                "今天的专栏发布额度用完了（B 站按账号等级限制每天能发几篇，低等级额度更少）。",
                hint="明天再发。这个额度是 B 站侧的，和本地 guard 的每小时 10 次是两回事。",
                detail={"bili_code": 37109},
            ) from exc
        if code == 37409:
            raise BiliError(
                "api_error",
                "这篇专栏正在审核，暂时不能编辑。",
                hint="等审核结束（`bili article show <cvid>` 能读到最新状态）后再试。",
                detail={"bili_code": 37409},
            ) from exc
        raise


async def _get_raw(path: str, cred, **params: Any) -> dict[str, Any]:
    """A GET that keeps the whole response envelope.

    `draft/list` and `article/list` put their payload at the top level (`artlist`) instead of
    under `data`, so the ordinary `_get` — which unwraps `data` — returns None for them.
    """
    raw = await _api(path, "GET", cred).update_params(**params).request(raw=True)
    return raw if isinstance(raw, dict) else {}


async def _read_article(cred, cvid: int) -> dict[str, Any]:
    """Author-side read; works during review, when the public x/article/view is a 404."""
    try:
        return await _get("article/view", cred, aid=cvid) or {}
    except Exception as exc:
        code = getattr(exc, "code", None)
        if code in (37104, -404, 404):
            # 37104 is "no permission over someone else's column", but the usual cause is that
            # the number is a draft id. A draft id can also come back as a bare -404. Either
            # way the answer is "this is not a published article", not "check your BV number".
            raise BiliError(
                "not_found",
                f"{cvid} 不是一篇已发布的文章。",
                hint="草稿请用 `bili article drafts` 找 id——`show` 只读已发布的文章，"
                     "草稿正文在本地文件里，或看 `draft --cvid <id> --dry-run` 的 chars。",
                detail={"bili_code": code},
            ) from exc
        raise


async def _read_draft(cred, cvid: int) -> dict[str, Any]:
    """Author-side draft read. Only `47030 该草稿已失效` means "there is no live draft".

    Everything else — not logged in, network error, rate limited — must surface as itself:
    folding those into not_found tells the caller to stop looking when the truth is "retry".
    """
    try:
        return await _get("draft/view", cred, aid=cvid) or {}
    except Exception as exc:
        if getattr(exc, "code", None) == 47030:
            raise BiliError(
                "not_found",
                f"读不到草稿 {cvid}。",
                hint="只对未发布的草稿有效；已发布的请用 `bili article show`。",
                detail={"bili_code": 47030},
            ) from exc
        raise


# ── helpers ──────────────────────────────────────────────────────────────────


def _plain(html: str) -> str:
    """Rough text length; the website counts differently, this is only a size hint."""
    return re.sub(r"\s+", "", ANY_TAG_RE.sub("", html))


def _plain_keep_lines(html: str) -> str:
    s = BR_RE.sub("\n", html)
    s = P_RE.sub("\n", s)
    s = ANY_TAG_RE.sub("", s)
    return re.sub(r"\n{3,}", "\n\n", s).strip()


def _apply_ai_notice(html: str, enabled: bool, client: str = "", model: str = "",
                     agent: str = "", reuse: str = "") -> str:
    """Idempotent: strip any existing notice first, then add one only when asked.

    `reuse` is the "keep what was there" channel: when the caller does not re-supply the
    three fields, the old notice goes back in verbatim — keeping only the fact that *some*
    notice existed would downgrade an attributable one into an empty sentence.
    """
    html = AI_NOTICE_RE.sub("", html).rstrip()
    if not enabled:
        return html
    if reuse:
        return html + "\n<p>" + reuse + "</p>"
    return html + f"\n<p>{_ai_notice_text(client, model, agent)}</p>"


def _resolve_ai_notice(old_html: str, ai: bool, no_ai: bool,
                       client: str = "", model: str = "", agent: str = "") -> tuple[bool, str]:
    """Decide notice handling when the caller gave no explicit `--ai` / `--no-ai`.

    Returns `(enabled, reuse)`. Shared by `draft` and `update` so both answer the same
    question the same way: replacing the body must not silently drop the old notice.
    """
    if ai and no_ai:
        raise BiliError("invalid_argument", "`--ai` 和 `--no-ai` 只能给一个。")
    if no_ai:
        return False, ""
    if ai:
        return True, ""
    # Without `--ai` the three fields must change nothing — not even when the body already
    # carries a notice. Letting that case "rewrite with what was given" is how a caller who
    # passed only `--ai-model` silently lost the client and agent lines.
    if client or model or agent:
        raise BiliError(
            "invalid_argument",
            "只给 --ai-client / --ai-model / --ai-agent 而不加 `--ai`，这三项不会生效。",
            hint="要改 AI 声明请一起给 `--ai`；不给 `--ai` 时声明整段保持原样。",
        )
    found = AI_NOTICE_RE.search(old_html or "")
    if not found:
        return False, ""
    return True, found.group(0).strip()[len("<p>"):-len("</p>")].strip()


def _check_tags(html: str) -> list[str]:
    """Tags the editor will not keep as-is."""
    return sorted({m.group(1).lower() for m in TAG_RE.finditer(html)} - set(ALLOWED_TAGS))


def _read_body(file: Optional[Path], text: Optional[str]) -> str:
    """Read the body from exactly one source.

    The check is `is None`, not truthiness: `--content ""` is a *given* (and empty) body, not
    an absent one. Testing truthiness made it look like "no source", so the error said
    "give only one" for a body the caller had just supplied.
    """
    if file is not None and text is not None:
        raise BiliError("invalid_argument", "正文只能给一个：`--file` 或 `--content`。")
    if file is None and text is None:
        raise BiliError("invalid_argument", "正文要写一点内容：用 `--file` 或 `--content`。")
    if file is not None:
        if str(file) == "-":
            return sys.stdin.read()
        if not file.is_file():
            raise BiliError("invalid_argument", f"正文文件不存在：{file}")
        return file.read_text(encoding="utf-8")
    return text or ""


def _data_uri(path: Path) -> str:
    mime = mimetypes.guess_type(path.name)[0] or "image/png"
    if not mime.startswith("image/"):
        raise BiliError("invalid_argument", f"不是图片：{path}")
    return f"data:{mime};base64,{base64.b64encode(path.read_bytes()).decode()}"


async def _upload_image(cred, path: Path) -> str:
    """Upload one article image and return its https URL.

    Shared by `image` and `embed` so both use the same rate-limit bucket and the same
    response-key fallback (`url` vs `image_url`).
    """
    guard.check("article_image")   # one article needs many images, so its own bucket
    data = await _post("article/upcover", cred, cover=_data_uri(path))
    url = str((data or {}).get("url") or (data or {}).get("image_url") or "")
    if not url:
        raise BiliError("api_error", "上传成功但没有拿到图片地址。", detail=data)
    return url.replace("http://", "https://")


# ── categories ───────────────────────────────────────────────────────────────


@app.command()
def categories(
    parent: Optional[int] = typer.Option(None, "--parent", help="只看某个一级分类的子分类。"),
) -> None:
    """列出专栏分类 ID（发布时必须给一个，否则 20022）。"""

    async def body():
        data = await Api(url=CATEGORIES, method="GET").result
        rows = []
        for top in data or []:
            if parent is not None and top.get("id") != parent:
                continue
            rows.append({
                "id": top.get("id"),
                "name": top.get("name"),
                "children": [{"id": c.get("id"), "name": c.get("name")} for c in (top.get("children") or [])],
            })
        return {
            "count": len(rows),
            "categories": rows,
            "hint": "发草稿时用二级分类：`bili article draft --category 34`",
        }

    run(body)


# ── image ────────────────────────────────────────────────────────────────────


def _figure(url: str, caption: str) -> str:
    """The figure markup the editor actually saves. A bare <img> renders, but without the
    figcaption styling and spacing."""
    cap = caption.replace("<", "&lt;").replace(">", "&gt;")
    return (
        f'<figure class="img-box" contenteditable="false">'
        f'<img src="{url}">'
        f'<figcaption class="caption" contenteditable="">{cap}</figcaption>'
        f"</figure>"
    )




# ── draft ────────────────────────────────────────────────────────────────────




# ── publish ──────────────────────────────────────────────────────────────────




# ── update ───────────────────────────────────────────────────────────────────




# ── delete ───────────────────────────────────────────────────────────────────




# ── show ─────────────────────────────────────────────────────────────────────


@app.command()
def show(
    cvid: int = typer.Argument(..., help="已发布文章的 cvid（草稿会返回 not_found）。"),
    text: bool = typer.Option(False, "--text", help="输出纯文本正文，而不是摘要。"),
) -> None:
    """读一篇专栏：标题、字数、图片数、封面；`--text` 给出正文。

    只读已发布的文章；草稿会返回 not_found，草稿正文请在本地文件里看。
    """

    async def body():
        cred = config.require_credential()
        d = await _read_article(cred, cvid)
        # The global `--raw` promises the unsummarised payload; without this branch the flag
        # was silently ignored here, which also made `reprint` / 原创 impossible to observe.
        if output.settings.raw:
            return d
        html = d.get("content") or ""
        if text:
            return {"cvid": cvid, "title": d.get("title"), "text": _plain_keep_lines(html)}
        return {
            "cvid": cvid,
            "title": d.get("title"),
            "category": (d.get("category") or {}).get("id") or None,
            "cover": d.get("banner_url") or None,
            "chars": len(_plain(html)),
            "images": html.count("<img"),
            "dropped_tags": _check_tags(html),
            "published": iso_time(d.get("publish_time")),
            "url": f"https://www.bilibili.com/read/cv{cvid}",
        }

    run(body)


# ── lists ────────────────────────────────────────────────────────────────────


@app.command()
def drafts(
    page: int = typer.Option(1, "--page", help="页码，从 1 开始。"),
    limit: int = typer.Option(20, "--limit", help="每页条数。"),
) -> None:
    """列出草稿箱里的草稿。

    草稿 id 不是文章 id：发布之后它会变成另一个数字，这个 id 就作废了。
    建了草稿又忘了 cvid 时，先用这里把它找回来。
    """

    async def body():
        cred = config.require_credential()
        raw = await _get_raw("draft/list", cred, pn=page, ps=limit)
        art = raw.get("artlist") or {}
        rows = art.get("drafts") or []
        items = [{
            "cvid": d.get("id"),
            "title": d.get("title"),
            # The draft box answers with the **top-level** category (17 科技), not the
            # second-level id that `draft --category` expects — feeding this back would
            # silently pick a different section.
            "top_category": (d.get("category") or {}).get("id"),
            "modified": iso_time(d.get("mtime")),
            "edit_url": d.get("edit_url") or None,
        } for d in rows]
        return {
            "count": len(items),
            "total": (art.get("page") or {}).get("total") or 0,
            "page": page,
            "drafts": items,
            "next": "草稿 id 只在发布前有效；发布后请用 publish 返回的 cvid。",
            "note": "top_category 是 B 站回的一级分类；新建草稿请用 `bili article categories` 查二级 ID。",
        }

    run(body)


@app.command()
def articles(
    page: int = typer.Option(1, "--page", help="页码，从 1 开始。"),
    limit: int = typer.Option(20, "--limit", help="每页条数。"),
) -> None:
    """列出已发布的专栏（按创作中心返回的顺序）。"""

    async def body():
        cred = config.require_credential()
        raw = await _get_raw("article/list", cred, pn=page, ps=limit)
        art = raw.get("artlist") or {}
        rows = art.get("articles") or []
        items = []
        # `article/list` ignores `ps` (verified 2026-11-08: --limit 1/2/3/20 all came back with
        # every row), so `--limit` has to be honoured here. Silently returning more than asked
        # would be exactly the kind of failure that looks like success.
        for a in rows[:limit]:
            code = a.get("state")
            items.append({
                "cvid": a.get("id"),
                "title": a.get("title"),
                # `STATES.get(code, code)` leaked the raw int for unmapped states, so one row
                # carried "已发布" and the next `7` — same key, two types, string filters broke.
                "state": STATES.get(code, f"未知({code})"),
                "state_code": code,
                "published": iso_time(a.get("publish_time")),
                "url": f"https://www.bilibili.com/read/cv{a.get('id')}",
            })
        return {
            "count": len(items),
            "total": (art.get("page") or {}).get("total") or 0,
            "page": page,
            "articles": items,
            "note": "`--limit` 是客户端截断：article/list 不认 ps，翻页请用 --page。",
        }

    run(body)


# ── watch ────────────────────────────────────────────────────────────────────



# ── embed ────────────────────────────────────────────────────────────────────

BLOCK_END_RE = re.compile(r"</(?:p|h1|figure)>", re.I)


def _find_block_end(html: str, anchor: str) -> int:
    """Return the offset just past the block that contains `anchor`.

    Raises when the anchor is missing or appears more than once — guessing a position is
    worse than failing, because the wrong position still looks like success.
    """
    hits = [m.start() for m in re.finditer(re.escape(anchor), html)]
    if not hits:
        raise BiliError(
            "invalid_argument",
            f"正文里找不到锚点：{anchor}",
            hint="锚点要能和正文原样对上（区分全半角）。锚点是从你手上的正文 HTML 里找的，"
                 "直接对照那个文件即可——不用先 show（草稿阶段 show 读不到）。",
        )
    if len(hits) > 1:
        raise BiliError(
            "invalid_argument",
            f"锚点不唯一（出现 {len(hits)} 次）：{anchor}",
            hint="换一段更长、只出现一次的片段。",
        )
    after = hits[0] + len(anchor)
    m = BLOCK_END_RE.search(html, after)
    if not m:
        raise BiliError("invalid_argument", f"锚点 {anchor} 之后找不到块的结束标签（</p> / </h1> / </figure>）。")
    return m.end()


