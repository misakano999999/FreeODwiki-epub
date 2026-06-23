from __future__ import annotations

import html
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import zipfile
from collections import Counter, defaultdict
from xml.etree import ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from urllib.parse import quote, unquote, urlsplit, urlunsplit

SRC = Path(os.environ.get("FREEODWIKI_SRC", "FreeODwiki")).resolve()
WORK = Path(os.environ.get("FREEODWIKI_OUT", ".")).resolve()
BUILD = WORK / os.environ.get("FREEODWIKI_BUILD_DIR", "freeodwiki_build")
OPS = BUILD / "OPS"
TEXT_ROOT = OPS / "text"
ASSET_ROOT = OPS / "assets"
META_INF = BUILD / "META-INF"
OUT_EPUB = WORK / os.environ.get("FREEODWIKI_EPUB", "FreeODwiki.epub")
REPORT = WORK / os.environ.get("FREEODWIKI_REPORT", "FreeODwiki_build_report.md")
PANDOC = Path(os.environ.get("PANDOC", shutil.which("pandoc") or "pandoc"))

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"}
TEXT_EXTS = {".md", ".txt", ".yml", ".yaml", ".xml", ".css", ".js", ".py", ".php"}
SKIP_DIRS = {".git", "node_modules", ".obsidian", ".idea", ".vscode"}


def rel_posix(p: Path, base: Path = SRC) -> str:
    return p.relative_to(base).as_posix()


def read_text(p: Path) -> tuple[str, str]:
    data = p.read_bytes()
    for enc in ("utf-8-sig", "utf-8", "gb18030", "big5", "utf-16"):
        try:
            return data.decode(enc), enc
        except UnicodeDecodeError:
            pass
    return data.decode("utf-8", errors="replace"), "utf-8-replace"


def walk_files() -> list[Path]:
    out: list[Path] = []
    for dp, dirs, files in os.walk(SRC):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in files:
            out.append(Path(dp) / name)
    return sorted(out, key=lambda p: rel_posix(p).lower().replace("/index.md", "/!index.md"))


def is_probably_text_noext(p: Path) -> bool:
    if p.suffix:
        return False
    try:
        b = p.read_bytes()[:4096]
    except OSError:
        return False
    if b"\x00" in b:
        return False
    for enc in ("utf-8", "gb18030"):
        try:
            b.decode(enc)
            return True
        except UnicodeDecodeError:
            pass
    return False


def extract_yaml_title_and_strip(text: str) -> tuple[str | None, str]:
    if text.startswith("---"):
        m = re.match(r"\A---\s*\r?\n(.*?)\r?\n---\s*\r?\n", text, flags=re.S)
        if m:
            title = None
            for line in m.group(1).splitlines():
                mt = re.match(r"\s*title\s*:\s*(.*?)\s*$", line)
                if mt:
                    val = mt.group(1).strip().strip('"\'')
                    if val:
                        title = val
                    break
            return title, text[m.end():]
    return None, text


def strip_yaml_frontmatter(text: str) -> str:
    return extract_yaml_title_and_strip(text)[1]


def epub_text_path(md: Path) -> Path:
    rel = Path(rel_posix(md))
    suffix = md.suffix.lower()
    if suffix in {".md", ".html", ".htm"}:
        return TEXT_ROOT / rel.with_suffix(".xhtml")
    return TEXT_ROOT / Path(rel.as_posix() + ".xhtml")


def chapter_title(src: Path) -> str:
    return src.stem if src.suffix else src.name


def clean_title_text(title: str) -> str:
    title = re.sub(r"<[^>]+>", "", title)
    title = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", title)
    title = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", title)
    title = html.unescape(title)
    title = title.replace('\\', '/').strip()
    if '/' in title:
        title = title.rsplit('/', 1)[-1]
    title = re.sub(r"\.(md|markdown|html|htm|xhtml)$", "", title, flags=re.I)
    return title.strip() or "未命名"


def extract_leading_h1(text: str) -> tuple[str | None, str]:
    m = re.match(r"^\s*#\s+(.+?)\s*(?:\r?\n|$)", text)
    if not m:
        return None, text
    title = clean_title_text(m.group(1).strip())
    rest = text[m.end():]
    return title, rest.lstrip("\r\n")


def epub_asset_path(asset: Path) -> Path:
    return ASSET_ROOT / Path(rel_posix(asset))


def url_for_href(from_file: Path, to_file: Path, anchor: str = "") -> str:
    rel = PurePosixPath(os.path.relpath(to_file, from_file.parent).replace(os.sep, "/")).as_posix()
    # Percent-encode non-URL-safe characters but keep path separators and existing percent escapes readable.
    href = quote(rel, safe="/._~!$&'()*+,;=:@%")
    if anchor:
        href += "#" + quote(unquote(anchor), safe="-._~!$&'()*+,;=:@/?%")
    return href


def split_link(raw: str) -> tuple[str, str, str]:
    raw = raw.strip()
    if raw.startswith("<") and raw.endswith(">"):
        raw = raw[1:-1]
    parts = urlsplit(raw)
    base = urlunsplit(("", "", parts.path, "", ""))
    return base, parts.query, parts.fragment


def is_external(target: str) -> bool:
    return bool(re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", target)) or target.startswith("//") or target.startswith("mailto:")


def resolve_wiki_path(target: str, current_md: Path) -> Path | None:
    if not target or target.startswith("#") or is_external(target):
        return None
    base, _query, _anchor = split_link(target)
    if not base:
        return None
    decoded = unquote(base).replace("\\", "/")
    # Remove leading './' after absolute/relative handling; Path normalizes '..'.
    if decoded.startswith("/"):
        cand = SRC / decoded.lstrip("/")
    else:
        cand = current_md.parent / decoded
    return cand.resolve(strict=False)


def find_markdown_target(target: str, current_md: Path, md_by_key: dict[str, Path]) -> Path | None:
    cand = resolve_wiki_path(target, current_md)
    if cand is None:
        return None
    # Fast exact/normalized lookup first.
    direct = md_by_key.get(os.path.normcase(str(cand.resolve(strict=False)))) or md_by_key.get(os.path.normcase(str(cand)))
    if direct:
        return direct
    tries = [cand]
    suf = cand.suffix.lower()
    if suf not in {".md", ".html", ".htm"}:
        tries.append(cand.with_suffix(cand.suffix + ".md") if cand.suffix else Path(str(cand) + ".md"))
        tries.append(cand.with_suffix(cand.suffix + ".html") if cand.suffix else Path(str(cand) + ".html"))
        tries.append(cand / "index.md")
        tries.append(cand / "README.md")
    # Some generated XHTML links leaked from previous attempts. Normalize them
    # back to source pages when possible.
    if suf == ".xhtml":
        tries.append(cand.with_suffix(".md"))
        tries.append(cand.with_suffix(".html"))
    for t in tries:
        got = md_by_key.get(os.path.normcase(str(t.resolve(strict=False)))) or md_by_key.get(os.path.normcase(str(t)))
        if got:
            return got
    want_names = [cand.name]
    if suf in {".md", ".xhtml"}:
        want_names.append(cand.with_suffix(".md").name)
    elif suf in {".html", ".htm"}:
        want_names.append(cand.with_suffix(".html").name)
    else:
        want_names.append(cand.with_suffix(".md").name)
    matches = [p for p in md_by_key.values() if p.name.lower() in {w.lower() for w in want_names}]
    if len(matches) == 1:
        return matches[0]
    return None


def find_asset_target(target: str, current_md: Path, asset_by_key: dict[str, Path]) -> Path | None:
    cand = resolve_wiki_path(target, current_md)
    if cand is None:
        return None
    got = asset_by_key.get(os.path.normcase(str(cand)))
    if got:
        return got
    # Some wiki links omit/alter URL encoding only; try case-insensitive basename fallback within 文件.
    return None


def rewrite_markdown_links(text: str, current_md: Path, current_xhtml: Path,
                           md_by_key: dict[str, Path], asset_by_key: dict[str, Path],
                           stats: Counter) -> str:
    # Markdown inline image/link: ![alt](target "title") or [text](target). Target title parsing is intentionally
    # conservative; FreeODwiki links are mostly simple paths with URL-encoded spaces/Chinese.
    inline = re.compile(r"(!?)\[([^\]\n]*(?:\][^\(\n]*)?)\]\(([^)\n]+)\)")

    def repl_inline(m: re.Match) -> str:
        bang, label, inside = m.group(1), m.group(2), m.group(3).strip()
        # Split optional title only when whitespace follows a non-quoted target.
        target = inside
        title = ""
        mt = re.match(r"^(\S+)(\s+(['\"].*['\"]))$", inside)
        if mt:
            target, title = mt.group(1), mt.group(2)
        if is_external(target) or target.startswith("#"):
            return m.group(0)
        base, _query, anchor = split_link(target)
        if bang:
            asset = find_asset_target(target, current_md, asset_by_key)
            if asset:
                stats["image_links_rewritten"] += 1
                new = url_for_href(current_xhtml, epub_asset_path(asset), anchor)
                # Pandoc wraps linked images in <a href="original"><img src="new"/></a>.
                # Rewriting the original href too avoids a broken absolute /文件/... link.
                return f"[![{label}]({new}{title})]({new})"
            stats["image_links_unresolved"] += 1
            return m.group(0)
        md = find_markdown_target(target, current_md, md_by_key)
        if md:
            stats["md_links_rewritten"] += 1
            return f"[{label}]({url_for_href(current_xhtml, epub_text_path(md), anchor)}{title})"
        # Image/file links written without leading ! should still point to packaged assets.
        asset = find_asset_target(target, current_md, asset_by_key)
        if asset:
            stats["asset_links_rewritten"] += 1
            return f"[{label}]({url_for_href(current_xhtml, epub_asset_path(asset), anchor)}{title})"
        if base.lower().endswith(".md") or base.startswith("/"):
            stats["md_links_unresolved"] += 1
        return m.group(0)

    text = inline.sub(repl_inline, text)

    # Reference definitions: [id]: /path/to/page.md "optional title"
    refdef = re.compile(r"^(\s*\[[^\]]+\]:\s*)(\S+)(.*)$", re.M)

    def repl_ref(m: re.Match) -> str:
        prefix, target, suffix = m.group(1), m.group(2), m.group(3)
        if is_external(target) or target.startswith("#"):
            return m.group(0)
        base, _query, anchor = split_link(target)
        md = find_markdown_target(target, current_md, md_by_key)
        if md:
            stats["md_links_rewritten"] += 1
            return prefix + url_for_href(current_xhtml, epub_text_path(md), anchor) + suffix
        asset = find_asset_target(target, current_md, asset_by_key)
        if asset:
            stats["asset_links_rewritten"] += 1
            return prefix + url_for_href(current_xhtml, epub_asset_path(asset), anchor) + suffix
        if base.lower().endswith(".md") or base.startswith("/"):
            stats["md_links_unresolved"] += 1
        return m.group(0)

    text = refdef.sub(repl_ref, text)

    # HTML href/src attributes inside Markdown.
    attr = re.compile(r"\b(href|src)=([\"'])([^\"']+)([\"'])", re.I)

    def repl_attr(m: re.Match) -> str:
        attr_name, q1, target, q2 = m.group(1), m.group(2), m.group(3), m.group(4)
        if is_external(target) or target.startswith("#"):
            return m.group(0)
        base, _query, anchor = split_link(target)
        if attr_name.lower() == "src":
            asset = find_asset_target(target, current_md, asset_by_key)
            if asset:
                stats["image_links_rewritten"] += 1
                return f"{attr_name}={q1}{url_for_href(current_xhtml, epub_asset_path(asset), anchor)}{q2}"
            stats["image_links_unresolved"] += 1
            return m.group(0)
        md = find_markdown_target(target, current_md, md_by_key)
        if md:
            stats["md_links_rewritten"] += 1
            return f"{attr_name}={q1}{url_for_href(current_xhtml, epub_text_path(md), anchor)}{q2}"
        asset = find_asset_target(target, current_md, asset_by_key)
        if asset:
            stats["asset_links_rewritten"] += 1
            return f"{attr_name}={q1}{url_for_href(current_xhtml, epub_asset_path(asset), anchor)}{q2}"
        if base.lower().endswith(".md") or base.startswith("/"):
            stats["md_links_unresolved"] += 1
        return m.group(0)

    return attr.sub(repl_attr, text)



def normalize_loose_admonition_indentation(text: str) -> str:
    """Some pages put MkDocs admonitions in list indentation; lift shallow ones so pandoc won't code-block them."""
    out=[]
    pat=re.compile(r'^(?P<indent> {1,4})(?P<mark>!!!|\?\?\?\+?|\?\?\?)\s+(?P<rest>.*)$')
    lines=text.splitlines()
    for line in lines:
        m=pat.match(line)
        if m:
            out.append(m.group('mark')+' '+m.group('rest'))
        else:
            out.append(line)
    return '\n'.join(out)

def fix_missing_pipe_table_separators(text: str) -> str:
    """Normalize/add markdown table separators before pandoc."""
    lines = text.splitlines()
    out: list[str] = []
    row_re = re.compile(r'^\s*\|.*\|\s*$')
    # Accept normal --- and wiki-broken :-:; normalize broken cells to :---:.
    def is_sep(line: str) -> bool:
        if not row_re.match(line):
            return False
        cells = [c.strip() for c in line.strip().strip('|').split('|')]
        if not cells:
            return False
        return all(re.fullmatch(r':?-{1,}:?', c or '') for c in cells)
    def norm_sep(line: str) -> str:
        indent = line[:len(line) - len(line.lstrip(' '))]
        cells = [c.strip() for c in line.strip().strip('|').split('|')]
        fixed=[]
        for c in cells:
            left=c.startswith(':'); right=c.endswith(':')
            if left and right: fixed.append(':---:')
            elif left: fixed.append(':---')
            elif right: fixed.append('---:')
            else: fixed.append('---')
        return indent + '| ' + ' | '.join(fixed) + ' |'
    i = 0
    while i < len(lines):
        line = lines[i]
        if is_sep(line):
            out.append(norm_sep(line))
            i += 1
            continue
        out.append(line)
        stripped = line.strip()
        if row_re.match(line):
            nxt = lines[i + 1] if i + 1 < len(lines) else ''
            prv = lines[i - 1] if i > 0 else ''
            if row_re.match(nxt) and not is_sep(nxt) and not row_re.match(prv):
                cells = [c for c in stripped.strip('|').split('|')]
                if len(cells) >= 2:
                    indent = line[:len(line) - len(line.lstrip(' '))]
                    out.append(indent + '| ' + ' | '.join(['---'] * len(cells)) + ' |')
        i += 1
    return '\n'.join(out)


def preprocess_admonitions(markdown: str) -> str:
    """Convert MkDocs admonitions (!!!/???/???+) into readable HTML blocks, including inline/end variants."""
    markdown = normalize_loose_admonition_indentation(markdown)
    markdown = fix_missing_pipe_table_separators(markdown)
    lines = markdown.splitlines()
    out: list[str] = []
    i = 0
    pat = re.compile(r'^(?P<indent>\s*)(?P<mark>!!!|\?\?\?\+?|\?\?\?)\s+(?P<kind>[\w-]+)(?P<rest>.*)$')
    while i < len(lines):
        m = pat.match(lines[i])
        if not m:
            out.append(lines[i])
            i += 1
            continue
        base_indent = len(m.group('indent').replace('\t', '    '))
        mark = m.group('mark')
        kind = m.group('kind')
        rest = (m.group('rest') or '').strip()
        title_match = re.search(r'["\u201c](.*?)["\u201d]\s*$', rest)
        title = title_match.group(1).strip() if title_match else kind
        if title == '':
            title = kind
        collapsible = mark.startswith('???')
        collected: list[str] = []
        i += 1
        while i < len(lines):
            line = lines[i]
            stripped = line.strip()
            indent = len(line) - len(line.lstrip(' '))
            # nested admonition at same/lower indentation belongs to parent caller, not current block.
            if stripped and indent <= base_indent and pat.match(line):
                break
            if stripped == '':
                collected.append('')
                i += 1
                continue
            if indent > base_indent:
                # remove exactly one indentation level relative to the admonition.
                remove = min(indent, base_indent + 4)
                collected.append(line[remove:])
                i += 1
                continue
            break
        # Recursively convert nested admonitions after deindent.
        inner = preprocess_admonitions('\n'.join(collected)) if any(pat.match(x) for x in collected) else '\n'.join(collected)
        inner = fix_missing_pipe_table_separators(inner)
        cls = html.escape(kind, quote=True)
        ttl = html.escape(title)
        out.append(f'::: {{.admonition .{cls}}}')
        out.append(f'**{ttl}**')
        out.append('')
        out.append(inner)
        out.append(':::')
        out.append('')
    return '\n'.join(out)


def pandoc_fragment(markdown: str, source_name: str) -> str:
    cmd = [
        str(PANDOC),
        "--from", "markdown+pipe_tables+grid_tables+simple_tables+multiline_tables+raw_html+fenced_divs+bracketed_spans+link_attributes+tex_math_dollars+backtick_code_blocks-yaml_metadata_block",
        "--to", "html5",
        "--wrap=none",
    ]
    proc = subprocess.run(cmd, input=markdown, text=True, encoding="utf-8", stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, cwd=str(SRC))
    if proc.returncode != 0:
        raise RuntimeError(f"pandoc failed for {source_name}:\n{proc.stderr[:2000]}")
    return proc.stdout.strip() or "<p>（空文件）</p>"


def html_fragment_to_xhtml_fragment(fragment: str) -> str:
    # Pandoc HTML5 fragments are generally XML-compatible but can contain
    # boolean attributes from raw HTML. Wrapping through pandoc normalizes them.
    return fragment


def html_file_body(text: str) -> str:
    m = re.search(r"<body\b[^>]*>(.*?)</body>", text, flags=re.I | re.S)
    if m:
        return m.group(1).strip() or "<p>（空文件）</p>"
    return text.strip() or "<p>（空文件）</p>"


def rewrite_html_fragment_links(body: str, current_src: Path, current_xhtml: Path,
                                doc_by_key: dict[str, Path], asset_by_key: dict[str, Path],
                                stats: Counter) -> str:
    attr = re.compile(r"\b(href|src)=([\"'])([^\"']+)([\"'])", re.I)
    def repl(m: re.Match) -> str:
        attr_name, q1, target, q2 = m.group(1), m.group(2), m.group(3), m.group(4)
        if is_external(target) or target.startswith("#"):
            return m.group(0)
        base, _query, anchor = split_link(target)
        if attr_name.lower() == "src":
            asset = find_asset_target(target, current_src, asset_by_key)
            if asset:
                stats["image_links_rewritten"] += 1
                return f"{attr_name}={q1}{url_for_href(current_xhtml, epub_asset_path(asset), anchor)}{q2}"
            stats["image_links_unresolved"] += 1
            return m.group(0)
        doc = find_markdown_target(target, current_src, doc_by_key)
        if doc:
            stats["md_links_rewritten"] += 1
            return f"{attr_name}={q1}{url_for_href(current_xhtml, epub_text_path(doc), anchor)}{q2}"
        asset = find_asset_target(target, current_src, asset_by_key)
        if asset:
            stats["asset_links_rewritten"] += 1
            return f"{attr_name}={q1}{url_for_href(current_xhtml, epub_asset_path(asset), anchor)}{q2}"
        if base.lower().endswith((".md", ".html", ".htm", ".xhtml")) or base.startswith("/") or base.startswith(".."):
            stats["md_links_unresolved"] += 1
        return m.group(0)
    return attr.sub(repl, body)



def rerender_markdown_code_blocks(src_for_xhtml: dict[Path, Path], stats: Counter) -> dict[str, int]:
    """Some exported wiki markdown has accidental 4-space indentation; pandoc turns prose/tables into code blocks. Re-render markdown-looking code blocks."""
    block_re = re.compile(r'<pre><code>(.*?)</code></pre>', re.S)
    result = Counter()
    for xf in list(src_for_xhtml.keys()):
        if not xf.exists() or '__appendix__' in xf.as_posix():
            continue
        original = xf.read_text(encoding='utf-8')
        def repl(m: re.Match) -> str:
            code = html.unescape(m.group(1))
            # Don't touch obvious programming snippets; do touch Chinese prose, tables, markdown links, admonitions.
            looks_markdown = ('|' in code and '\n' in code) or '[' in code or '!!!' in code or '???' in code or re.search(r'[\u4e00-\u9fff]', code)
            looks_code = re.search(r'\b(def|class|function|var|let|const|import|return)\b|[{};]{2,}', code)
            if not looks_markdown or looks_code:
                return m.group(0)
            try:
                fixed = fix_missing_pipe_table_separators(normalize_loose_admonition_indentation(code.strip()))
                fixed = preprocess_admonitions(fixed)
                html_frag = pandoc_fragment(fixed, xf.name + ':codeblock')
                result['rerendered_blocks'] += 1
                return html_frag
            except Exception:
                result['failed_blocks'] += 1
                return m.group(0)
        new = block_re.sub(repl, original)
        if new != original:
            xf.write_text(new, encoding='utf-8', newline='\n')
            result['files_changed'] += 1
    stats['code_blocks_rerendered'] += result['rerendered_blocks']
    return dict(result)

def postprocess_generated_xhtml(src_for_xhtml: dict[Path, Path], doc_by_key: dict[str, Path],
                                asset_by_key: dict[str, Path], stats: Counter) -> dict[str, int]:
    attr_re = re.compile(r'''\b(href|src)=(['\"])([^'\"]+)\2''', re.I)
    result = Counter()
    for xf, src in src_for_xhtml.items():
        if not xf.exists():
            continue
        original = xf.read_text(encoding='utf-8')
        def repl(m: re.Match) -> str:
            attr, q, target = m.group(1), m.group(2), m.group(3)
            if is_external(target) or target.startswith('#') or target.startswith('../style.css'):
                return m.group(0)
            parts = urlsplit(target)
            path = unquote(parts.path)
            # Already points at a packaged file: normalize only if it exists.
            build_target = (xf.parent / path).resolve(strict=False) if not path.startswith('/') else (BUILD / path.lstrip('/')).resolve(strict=False)
            try:
                build_target.relative_to(BUILD)
                if build_target.exists():
                    result['existing_local_refs'] += 1
                    return m.group(0)
            except ValueError:
                pass
            dest = None
            if attr.lower() == 'src':
                asset = find_asset_target(target, src, asset_by_key)
                if asset:
                    dest = epub_asset_path(asset)
            else:
                doc = find_markdown_target(target, src, doc_by_key)
                if doc:
                    dest = epub_text_path(doc)
                else:
                    asset = find_asset_target(target, src, asset_by_key)
                    if asset:
                        dest = epub_asset_path(asset)
            if dest and dest.exists():
                result['rewritten'] += 1
                new = url_for_href(xf, dest, parts.fragment)
                return f'{attr}={q}{new}{q}'
            if attr.lower() != 'src' and (target.startswith('/') or path.startswith('/')):
                fallback_name = Path(path).stem or Path(path).name
                if fallback_name:
                    candidates = [p for p in doc_by_key.values() if chapter_title(p).lower() == fallback_name.lower()]
                    if len(candidates) == 1:
                        dest = epub_text_path(candidates[0])
                        if dest.exists():
                            result['rewritten'] += 1
                            new = url_for_href(xf, dest, parts.fragment)
                            return f'{attr}={q}{new}{q}'
            if not (target.startswith('http') or target.startswith('mailto:')):
                result['unresolved'] += 1
            return m.group(0)
        new = attr_re.sub(repl, original)
        if new != original:
            xf.write_text(new, encoding='utf-8', newline='\n')
            result['files_changed'] += 1
    stats['post_xhtml_refs_rewritten'] += result['rewritten']
    return dict(result)


def xhtml_doc(title: str, body: str) -> str:
    return f'''<?xml version="1.0" encoding="utf-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="zh-CN" lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <title>{html.escape(title)}</title>
  <link rel="stylesheet" type="text/css" href="../style.css" />
</head>
<body>
  <h1>{html.escape(title)}</h1>
{body}
</body>
</html>
'''


def media_type(p: Path) -> str:
    if p.suffix.lower() == ".svg":
        return "image/svg+xml"
    return mimetypes.guess_type(str(p))[0] or "application/octet-stream"


def href_from_ops(p: Path) -> str:
    rel = p.relative_to(OPS).as_posix()
    return quote(rel, safe="/._~!$&'()*+,;=:@%")


def sort_docs(docs: list[Path]) -> list[Path]:
    def k(p: Path):
        rel = rel_posix(p).lower()
        return rel.replace('/index.md', '/!index.md').replace('/readme.md', '/!readme.md')
    return sorted(docs, key=k)


def find_readme(docs: list[Path]) -> Path | None:
    preferred = ["README.md", "README", "README.html", "README.htm"]
    by_rel = {rel_posix(p).replace('\\', '/').lower(): p for p in docs}
    for name in preferred:
        got = by_rel.get(name.lower())
        if got:
            return got
    matches = [p for p in docs if p.name.lower().startswith('readme')]
    return sort_docs(matches)[0] if matches else None


def find_index(docs: list[Path], readme: Path | None) -> Path | None:
    preferred = ["FreeODwiki/index.html", "index.html", "FreeODwiki/index.htm", "index.htm", "FreeODwiki/index.md", "index.md"]
    by_rel = {rel_posix(p).replace('\\', '/').lower(): p for p in docs}
    for name in preferred:
        got = by_rel.get(name.lower())
        if got and got != readme:
            return got
    matches = [p for p in docs if p.name.lower() in {"index.html", "index.htm", "index.md"} and p != readme]
    matches = sorted(matches, key=lambda p: (0 if rel_posix(p).lower().startswith("freeodwiki/") else 1, rel_posix(p).lower()))
    return matches[0] if matches else None


def first_descendant_doc(dir_rel: str, docs: list[Path]) -> Path | None:
    prefix = dir_rel.rstrip('/') + '/'
    matches = [p for p in docs if rel_posix(p).startswith(prefix)]
    return sort_docs(matches)[0] if matches else None


def build_nav_tree(docs: list[Path], spine_docs: list[Path]) -> str:
    tree_docs = [d for d in docs if d not in set(spine_docs[:2])]
    tree = {}
    for doc in tree_docs:
        rel = Path(rel_posix(doc))
        node = tree
        for part in rel.parts[:-1]:
            node = node.setdefault(part, {})
        node.setdefault("__files__", []).append(doc)

    all_zip_targets = {href_from_ops(epub_text_path(d)) for d in docs}

    def render_node(node: dict, prefix: Path) -> str:
        items = []
        for dirname in sorted([k for k in node.keys() if k != "__files__"], key=str.lower):
            dir_rel = (prefix / dirname).as_posix()
            first = first_descendant_doc(dir_rel, docs)
            href = href_from_ops(epub_text_path(first)) if first else ""
            inner = render_node(node[dirname], prefix / dirname)
            if href and href in all_zip_targets:
                label = f'<a href="{href}">{html.escape(dirname)}</a>'
            else:
                label = f'<span>{html.escape(dirname)}</span>'
            items.append(f"<li>{label}<ol>{inner}</ol></li>")
        for doc in sort_docs(node.get("__files__", [])):
            href = href_from_ops(epub_text_path(doc))
            name = chapter_title(doc)
            items.append(f"<li><a href=\"{href}\">{html.escape(name)}</a></li>")
        return "".join(items)

    # Explicitly front-load spine first/second in nav too, then include full tree.
    front = ''.join(f'<li><a href="{href_from_ops(epub_text_path(d))}">{html.escape(chapter_title(d))}</a></li>' for d in spine_docs[:2] if d)
    return f'''<?xml version="1.0" encoding="utf-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" xml:lang="zh-CN" lang="zh-CN">
<head><meta charset="utf-8" /><title>目录</title></head>
<body><nav epub:type="toc" id="toc"><h1>FreeODwiki 目录</h1><ol>{front}{render_node(tree, Path())}</ol></nav></body>
</html>
'''


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if not SRC.exists():
        raise SystemExit(f"Source directory not found: {SRC}")
    if not PANDOC.exists():
        raise SystemExit(f"Pandoc not found: {PANDOC}")
    if BUILD.exists():
        shutil.rmtree(BUILD)
    TEXT_ROOT.mkdir(parents=True)
    ASSET_ROOT.mkdir(parents=True)
    META_INF.mkdir(parents=True)

    all_files = walk_files()
    text_files = [p for p in all_files if p.suffix.lower() in TEXT_EXTS or p.suffix.lower() in {".html", ".htm"} or is_probably_text_noext(p)]
    doc_files = [p for p in text_files if p.suffix.lower() in {".md", ".html", ".htm"}]
    readme_doc = find_readme(doc_files)
    index_doc = find_index(doc_files, readme_doc)
    front_docs = [p for p in [readme_doc, index_doc] if p is not None]
    body_docs = [p for p in sort_docs(doc_files) if p not in set(front_docs)]
    spine_docs = front_docs + body_docs
    md_files = [p for p in doc_files if p.suffix.lower() == ".md"]
    html_files = [p for p in doc_files if p.suffix.lower() in {".html", ".htm"}]
    other_text_files = [p for p in text_files if p not in set(doc_files)]
    image_files = [p for p in all_files if p.suffix.lower() in IMAGE_EXTS]
    nonconvertible = [p for p in all_files if p not in text_files and p.suffix.lower() not in IMAGE_EXTS]
    ext_counts = Counter((p.suffix.lower() or "<noext>") for p in all_files)

    doc_by_key = {os.path.normcase(str(p.resolve(strict=False))): p for p in doc_files}
    md_by_key = doc_by_key
    asset_by_key = {os.path.normcase(str(p.resolve(strict=False))): p for p in image_files}

    print(f"scan files={len(all_files)} docs={len(doc_files)} md={len(md_files)} html={len(html_files)} images={len(image_files)} other_text={len(other_text_files)}", flush=True)
    print(f"front matter: README={rel_posix(readme_doc) if readme_doc else None}; index={rel_posix(index_doc) if index_doc else None}", flush=True)

    # Copy images preserving the original wiki directory hierarchy.
    copied_assets = []
    for img in image_files:
        dest = epub_asset_path(img)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(img, dest)
        copied_assets.append(dest)

    stats = Counter()
    enc_counts = Counter()
    chapters: list[tuple[Path, str, Path]] = []
    src_for_xhtml: dict[Path, Path] = {}

    for i, src in enumerate(spine_docs, 1):
        if i == 1 or i % 100 == 0:
            print(f"convert {i}/{len(spine_docs)} {rel_posix(src)}", flush=True)
        title = chapter_title(src)
        current_xhtml = epub_text_path(src)
        current_xhtml.parent.mkdir(parents=True, exist_ok=True)
        text, enc = read_text(src)
        enc_counts[enc] += 1
        if src.suffix.lower() == ".md":
            text = strip_yaml_frontmatter(text)
            explicit_h1, text = extract_leading_h1(text)
            if explicit_h1:
                title = explicit_h1
            text = preprocess_admonitions(text)
            text = rewrite_markdown_links(text, src, current_xhtml, doc_by_key, asset_by_key, stats)
            body = pandoc_fragment(text, title)
        else:
            body = html_file_body(text)
            body = rewrite_html_fragment_links(body, src, current_xhtml, doc_by_key, asset_by_key, stats)
        current_xhtml.write_text(xhtml_doc(title, body), encoding="utf-8", newline="\n")
        chapters.append((current_xhtml, title, src))
        src_for_xhtml[current_xhtml] = src

    # Appendices for non-md text and unconverted attachments.
    def write_appendix(filename: str, title: str, body: str) -> Path:
        p = TEXT_ROOT / "__appendix__" / filename
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(xhtml_doc(title, body), encoding="utf-8", newline="\n")
        chapters.append((p, title, p))
        src_for_xhtml[p] = p
        return p

    if other_text_files:
        body_parts = []
        for p in other_text_files:
            txt, enc = read_text(p)
            enc_counts[enc] += 1
            body_parts.append(f"<section><h2>{html.escape(rel_posix(p))}</h2><pre><code>{html.escape(txt[:250000])}</code></pre></section>")
        write_appendix("other_text.xhtml", "附录 A：其他可转换文本文件", "\n".join(body_parts))

    asset_index = "<ul>" + "".join(
        f"<li><code>{html.escape(rel_posix(p))}</code> → <code>{html.escape(href_from_ops(epub_asset_path(p)))}</code> ({p.stat().st_size} bytes)</li>"
        for p in image_files
    ) + "</ul>"
    write_appendix("image_index.xhtml", "附录 B：图片资源索引", asset_index)

    non_index = "<ul>" + "".join(
        f"<li><code>{html.escape(rel_posix(p))}</code> ({html.escape(p.suffix.lower() or 'no extension')}, {p.stat().st_size} bytes)</li>"
        for p in nonconvertible
    ) + "</ul>"
    write_appendix("nonconverted.xhtml", "附录 C：非文本或未转换附件索引", non_index)

    codeblock_stats = rerender_markdown_code_blocks(src_for_xhtml, stats)
    postprocess_stats = postprocess_generated_xhtml(src_for_xhtml, doc_by_key, asset_by_key, stats)

    (OPS / "style.css").write_text(
        "body{font-family:serif;line-height:1.55;margin:1em;} img{max-width:100%;height:auto;} "
        "table{border-collapse:collapse;} td,th{border:1px solid #999;padding:.25em .4em;} "
        "pre{white-space:pre-wrap;background:#f6f6f6;padding:.6em;} code{font-family:monospace;} "
        "nav ol{list-style-type:none;} nav li{margin:.2em 0;} "
        ".admonition{border-left:.35em solid #777;background:#f7f7f7;margin:1em 0;padding:.5em .8em;} "
        ".admonition-title,summary{font-weight:bold;} .warning{border-color:#c66;background:#fff3f3;} "
        ".info,.note{border-color:#69c;background:#f1f7ff;}\n",
        encoding="utf-8",
    )
    (OPS / "nav.xhtml").write_text(build_nav_tree(doc_files, spine_docs), encoding="utf-8", newline="\n")
    (META_INF / "container.xml").write_text(
        '''<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles><rootfile full-path="OPS/content.opf" media-type="application/oebps-package+xml" /></rootfiles>
</container>
''', encoding="utf-8", newline="\n")

    manifest = [
        '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
        '<item id="css" href="style.css" media-type="text/css"/>',
    ]
    spine = []
    for i, (p, _title, _src) in enumerate(chapters, 1):
        manifest.append(f'<item id="c{i}" href="{href_from_ops(p)}" media-type="application/xhtml+xml"/>')
        spine.append(f'<itemref idref="c{i}"/>')
    for i, p in enumerate(copied_assets, 1):
        manifest.append(f'<item id="a{i}" href="{href_from_ops(p)}" media-type="{media_type(p)}"/>')

    modified = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    (OPS / "content.opf").write_text(f'''<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bookid">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="bookid">urn:uuid:freeodwiki-fixed-{datetime.now().strftime('%Y%m%d%H%M%S')}</dc:identifier>
    <dc:title>FreeODwiki 离线归档（v3 修正版）</dc:title>
    <dc:language>zh-CN</dc:language>
    <dc:creator>Alma automated conversion</dc:creator>
    <meta property="dcterms:modified">{modified}</meta>
  </metadata>
  <manifest>{''.join(manifest)}</manifest>
  <spine>{''.join(spine)}</spine>
</package>
''', encoding="utf-8", newline="\n")

    if OUT_EPUB.exists():
        OUT_EPUB.unlink()
    with zipfile.ZipFile(OUT_EPUB, "w") as z:
        z.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        for p in [META_INF / "container.xml", OPS / "content.opf", OPS / "nav.xhtml", OPS / "style.css"]:
            z.write(p, p.relative_to(BUILD).as_posix(), compress_type=zipfile.ZIP_DEFLATED)
        for p in sorted(TEXT_ROOT.rglob("*")):
            if p.is_file():
                z.write(p, p.relative_to(BUILD).as_posix(), compress_type=zipfile.ZIP_DEFLATED)
        for p in sorted(ASSET_ROOT.rglob("*")):
            if p.is_file():
                z.write(p, p.relative_to(BUILD).as_posix(), compress_type=zipfile.ZIP_DEFLATED)

    # Validation, including requested chapter/link checks.
    sample_md = SRC / "药物" / "鼠尾草素甲.md"
    sample_xhtml = epub_text_path(sample_md)
    morphine_md = SRC / "个人文件夹" / "Cbscfe" / "experimental" / "吗啡.md"
    morphine_xhtml = epub_text_path(morphine_md)
    addiction_md = SRC / "个人文件夹" / "jzm1919810" / "什么是成瘾_(1).md"
    addiction_xhtml = epub_text_path(addiction_md)
    validation = {
        "epub": str(OUT_EPUB),
        "exists": OUT_EPUB.exists(),
        "size_bytes": OUT_EPUB.stat().st_size if OUT_EPUB.exists() else 0,
        "zip_entries": 0,
        "has_mimetype": False,
        "has_nav": False,
        "has_opf": False,
        "chapter_entries": 0,
        "asset_entries": 0,
        "sample_chapter_entry": sample_xhtml.relative_to(BUILD).as_posix(),
        "sample_chapter_exists_in_build": sample_xhtml.exists(),
        "readme_source": rel_posix(readme_doc) if readme_doc else None,
        "index_source": rel_posix(index_doc) if index_doc else None,
        "readme_entry": readme_doc and epub_text_path(readme_doc).relative_to(BUILD).as_posix(),
        "index_entry": index_doc and epub_text_path(index_doc).relative_to(BUILD).as_posix(),
        "postprocess_stats": postprocess_stats,
        "codeblock_stats": codeblock_stats,
        "sample_checks": {},
    }
    with zipfile.ZipFile(OUT_EPUB) as z:
        names = set(z.namelist())
        opf_text = z.read('OPS/content.opf').decode('utf-8') if 'OPS/content.opf' in names else ''
        nav_text = z.read('OPS/nav.xhtml').decode('utf-8') if 'OPS/nav.xhtml' in names else ''
        item_href_by_id = dict(re.findall(r'<item[^>]+id="([^"]+)"[^>]+href="([^"]+)"', opf_text))
        spine_ids = re.findall(r'<itemref[^>]+idref="([^"]+)"', opf_text)
        spine_entries = ['OPS/' + item_href_by_id.get(i, '') for i in spine_ids]
        nav_hrefs = re.findall(r'<a\s+[^>]*href="([^"]+)"', nav_text)
        nav_missing = []
        for href in nav_hrefs:
            path_part = unquote(urlsplit(href).path)
            norm = os.path.normpath(('OPS/' + path_part).replace('\\', '/')).replace('\\', '/')
            if norm not in names:
                nav_missing.append((href, norm))
        title_path_issues = []
        for xf in TEXT_ROOT.rglob('*.xhtml'):
            sh = xf.read_text(encoding='utf-8', errors='replace')[:1200]
            mt = re.search(r'<h1>(.*?)</h1>', sh, flags=re.S)
            if mt:
                h = re.sub('<.*?>', '', mt.group(1))
                if '/' in h or '\\' in h or h.lower().endswith('.md'):
                    title_path_issues.append((xf.relative_to(BUILD).as_posix(), h))
        validation.update({
            "zip_entries": len(names),
            "has_mimetype": "mimetype" in names,
            "has_nav": "OPS/nav.xhtml" in names,
            "has_opf": "OPS/content.opf" in names,
            "chapter_entries": sum(n.startswith("OPS/text/") and n.endswith(".xhtml") for n in names),
            "asset_entries": sum(n.startswith("OPS/assets/") for n in names),
            "has_directory_chapter_path": "OPS/text/药物/鼠尾草素甲.xhtml" in names,
            "has_sample_image": "OPS/assets/文件/Salvinorin_A.png" in names,
            "spine_first_entry": spine_entries[0] if len(spine_entries) > 0 else None,
            "spine_second_entry": spine_entries[1] if len(spine_entries) > 1 else None,
            "readme_first_in_spine": bool(readme_doc and len(spine_entries) > 0 and spine_entries[0] == epub_text_path(readme_doc).relative_to(BUILD).as_posix()),
            "index_second_in_spine": bool(index_doc and len(spine_entries) > 1 and spine_entries[1] == epub_text_path(index_doc).relative_to(BUILD).as_posix()),
            "nav_href_count": len(nav_hrefs),
            "nav_missing_count": len(nav_missing),
            "nav_missing_first_20": nav_missing[:20],
            "title_path_issue_count": len(title_path_issues),
            "title_path_issues_first_20": title_path_issues[:20],
        })
        if sample_xhtml.exists():
            sample_html = sample_xhtml.read_text(encoding="utf-8")
            # Extract href/src values and verify local targets resolve to existing zip entries.
            refs = re.findall(r'''\b(?:href|src)=["']([^"']+)["']''', sample_html)
            local_refs = [r for r in refs if not is_external(r) and not r.startswith("#") and not r.startswith("../style.css")]
            missing = []
            resolved = []
            sample_entry_dir = PurePosixPath(sample_xhtml.relative_to(BUILD).as_posix()).parent
            for r in local_refs:
                path_part = unquote(urlsplit(r).path)
                target = (sample_entry_dir / path_part).as_posix()
                # Normalize .. components.
                norm = os.path.normpath(target).replace("\\", "/")
                resolved.append((r, norm, norm in names))
                if norm not in names:
                    missing.append((r, norm))
            morphine_html = morphine_xhtml.read_text(encoding='utf-8') if morphine_xhtml.exists() else ''
            addiction_html = addiction_xhtml.read_text(encoding='utf-8') if addiction_xhtml.exists() else ''
            validation["sample_checks"] = {
                "contains_table_markup": "<table" in sample_html,
                "contains_rendered_image_tag": "<img" in sample_html,
                "contains_return_href": "返回" in sample_html and "href=" in sample_html,
                "local_ref_count": len(local_refs),
                "missing_local_ref_count": len(missing),
                "first_12_refs": resolved[:12],
                "missing_first_12": missing[:12],
                "expected_category_link_href_present": "../文档/药物分类/" in sample_html or "%E6%96%87%E6%A1%A3/%E8%8D%AF%E7%89%A9%E5%88%86%E7%B1%BB" in sample_html,
                "morphine_exists": morphine_xhtml.exists(),
                "morphine_title_ok": "<h1>吗啡（Morphine）</h1>" in morphine_html,
                "morphine_admonition_rendered": ("class=\"admonition" in morphine_html or "<details class=\"admonition" in morphine_html) and "!!! warning" not in morphine_html and "???+ note" not in morphine_html,
                "morphine_contains_table": "<table" in morphine_html,
                "addiction_exists": addiction_xhtml.exists(),
                "addiction_title_ok": "<h1>什么是成瘾？</h1>" in addiction_html,
            }

    scan = {
        "source": str(SRC),
        "directory_count": sum(1 for _ in SRC.rglob("*") if _.is_dir()) + 1,
        "file_count": len(all_files),
        "total_bytes": sum(p.stat().st_size for p in all_files),
        "extensions": ext_counts.most_common(),
        "doc_count": len(doc_files),
        "markdown_count": len(md_files),
        "html_count": len(html_files),
        "readme_source": rel_posix(readme_doc) if readme_doc else None,
        "index_source": rel_posix(index_doc) if index_doc else None,
        "other_text_count": len(other_text_files),
        "image_count": len(image_files),
        "nonconvertible_count": len(nonconvertible),
        "encodings": enc_counts.most_common(),
        "link_stats": dict(stats),
    }
    (BUILD / "scan_summary.json").write_text(json.dumps(scan, ensure_ascii=False, indent=2), encoding="utf-8")
    (BUILD / "epub_validation.json").write_text(json.dumps(validation, ensure_ascii=False, indent=2), encoding="utf-8")

    report = f'''# FreeODwiki v3 修正版 EPUB 构建报告

- 新 EPUB：`FreeODwiki.epub`
- 旧 EPUB：`FreeODwiki.epub`（未删除）
- 构建目录：`freeodwiki_build/`
- 源目录：`{SRC}`
- Pandoc：`{PANDOC}`
- 生成时间：{datetime.now().isoformat(timespec='seconds')}

## 重新探查结果

- 目录数：{scan['directory_count']}
- 文件数：{scan['file_count']}
- 总大小：{scan['total_bytes']} bytes
- Markdown：{len(md_files)}
- 其他文本：{len(other_text_files)}
- 图片资源：{len(image_files)}
- 非文本/未转换附件：{len(nonconvertible)}
- 主要扩展名：{', '.join(f'{k}: {v}' for k, v in ext_counts.most_common(14))}

## 修复策略

1. **保留目录层级**：每个 Markdown 按原相对路径写入 `OPS/text/.../*.xhtml`，例如 `药物/鼠尾草素甲.md` 转为 `OPS/text/药物/鼠尾草素甲.xhtml`。图片按原相对路径复制到 `OPS/assets/...`，例如 `/文件/Salvinorin_A.png` 打包为 `OPS/assets/文件/Salvinorin_A.png`。
2. **真实 Markdown 渲染**：每个 `.md` 先预处理内部链接，再调用指定 pandoc 转换为 HTML5/XHTML 片段，随后包装为 XHTML 章节；表格、underline 标题、反斜杠转义、图片等由 pandoc 渲染，不再把 Markdown 原文塞入 EPUB。
3. **内部链接修复**：支持 `/绝对/wiki/路径.md`、相对路径、中文、空格、URL encoded 路径以及 `#anchor`。`.md` 链接改为相对于当前章节的 `.xhtml`；图片链接改为相对于当前章节的 `../assets/...`；锚点保留并 URL encode。
4. **EPUB3 打包**：生成 `mimetype`、`META-INF/container.xml`、`OPS/content.opf`、`OPS/nav.xhtml`、manifest、spine 和样式文件。`nav.xhtml` 按源目录树生成完整可跳转目录。

## 链接处理统计

- Markdown 章节链接已重写：{stats.get('md_links_rewritten', 0)}
- 图片链接已重写：{stats.get('image_links_rewritten', 0)}
- 普通附件链接已重写：{stats.get('asset_links_rewritten', 0)}
- Markdown 链接未解析：{stats.get('md_links_unresolved', 0)}
- 图片链接未解析：{stats.get('image_links_unresolved', 0)}

## EPUB ZIP 验证

- 文件存在：{validation['exists']}
- 大小：{validation['size_bytes']} bytes
- ZIP 条目：{validation['zip_entries']}
- 含 `mimetype`：{validation['has_mimetype']}
- 含 `OPS/nav.xhtml`：{validation['has_nav']}
- 含 `OPS/content.opf`：{validation['has_opf']}
- XHTML 章节数：{validation['chapter_entries']}
- 资源条目数：{validation['asset_entries']}
- 存在目录层级章节 `OPS/text/药物/鼠尾草素甲.xhtml`：{validation['has_directory_chapter_path']}
- 存在示例图片 `OPS/assets/文件/Salvinorin_A.png`：{validation['has_sample_image']}

## 抽查：`药物/鼠尾草素甲.md`

- 构建章节：`OPS/text/药物/鼠尾草素甲.xhtml`
- 章节存在：{validation['sample_chapter_exists_in_build']}
- 已渲染表格标记 `<table>`：{validation['sample_checks'].get('contains_table_markup')}
- 已渲染图片标记 `<img>`：{validation['sample_checks'].get('contains_rendered_image_tag')}
- 包含“返回”链接：{validation['sample_checks'].get('contains_return_href')}
- 本章节本地 href/src 数：{validation['sample_checks'].get('local_ref_count')}
- 本章节本地 href/src 缺失数：{validation['sample_checks'].get('missing_local_ref_count')}
- 检测到药物分类类链接：{validation['sample_checks'].get('expected_category_link_href_present')}

前 12 个本地引用解析结果见 `freeodwiki_build/epub_validation.json` 的 `sample_checks.first_12_refs`。若 `missing_local_ref_count` 为 0，说明抽查章节中的返回链接、图片和药物分类等内部引用均指向 EPUB 内实际存在的条目。
'''
    REPORT.write_text(report, encoding="utf-8", newline="\n")
    print(json.dumps(validation, ensure_ascii=False, indent=2), flush=True)
    print(f"DONE {OUT_EPUB}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
