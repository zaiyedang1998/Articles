"""把《在野党》官网（https://www.zyd1998.com/）的全部文章同步到本仓库。

  python scripts/sync_articles.py            同步：新文章、修改过的文章、官网已删除的文章
  python scripts/sync_articles.py --limit 30 只处理最新的 30 篇（测试用）
  python scripts/sync_articles.py --rerender-all  全部文章重新生成（改了转换规则之后用）

做法：
- 官网的 RSS（/feed）只有最新 10 篇的摘要，所以全文从官网的 WordPress 接口读取。
- 每篇文章存成一个 Markdown 文件：articles/年/月/日期-编号-标题.md，开头记录标题、日期、分类和官网原文链接。
- 文章里的图片（以及封面图）下载到 images/ 下，按官网原地址的路径存放，文章里改用仓库里的图片。
  图片下载失败时暂时保留官网图片地址，下次运行再试。
- 官网修改过的文章会重新生成；官网删除的文章，这里也删除；不再被任何文章使用的图片一并删除。
- 文章目录（README.md 和每个月的 README.md）根据 scripts/state.json 生成，所以不需要把整个仓库拉到本地。
- 没有任何变化时，不改动任何文件。
"""
import concurrent.futures
import datetime
import hashlib
import html
import json
import os
import re
import subprocess
import sys
import urllib.parse
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_FILE = os.path.join(ROOT, "scripts", "state.json")
SITE = "https://www.zyd1998.com"
API = SITE + "/wp-json/wp/v2"
SITE_HOSTS = {"www.zyd1998.com", "zyd1998.com", "media.zyd1998.com"}
EBOOK = "https://github.com/zaiyedang1998/Ebook"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
POST_FIELDS = "id,date,modified_gmt,link,title,content,categories,tags,featured_media"


# ---------- 网络 ----------

def make_session():
    import requests
    from requests.adapters import HTTPAdapter
    from urllib3.util.retry import Retry
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"})
    retry = Retry(total=4, connect=1, read=2, backoff_factor=2,
                  status_forcelist=(429, 500, 502, 503, 504), allowed_methods=("GET", "HEAD"))
    s.mount("https://", HTTPAdapter(max_retries=retry, pool_maxsize=8))
    return s


def api_all(s, endpoint, params):
    """读取一个接口的全部分页。"""
    out, page = [], 1
    while True:
        r = s.get(f"{API}/{endpoint}", params={**params, "per_page": 100, "page": page}, timeout=120)
        if r.status_code == 400 and page > 1:
            break
        r.raise_for_status()
        out += r.json()
        if page >= int(r.headers.get("X-WP-TotalPages", "1")):
            break
        page += 1
    return out


def api_include(s, endpoint, ids, fields):
    """按编号批量读取（每批 100 个）。"""
    ids, out = list(ids), []
    for i in range(0, len(ids), 100):
        batch = ids[i:i + 100]
        r = s.get(f"{API}/{endpoint}", timeout=180, params={
            "include": ",".join(map(str, batch)), "per_page": 100, "_fields": fields})
        r.raise_for_status()
        out += r.json()
    return out


def safe_url(u):
    p = urllib.parse.urlsplit(u)
    path = urllib.parse.quote(urllib.parse.unquote(p.path))
    return urllib.parse.urlunsplit((p.scheme or "https", p.netloc, path, p.query, ""))


# ---------- 路径 ----------

def safe_name(title):
    t = re.sub(r"[^\w]+", "-", title, flags=re.UNICODE).strip("-_")
    return (t[:40].strip("-_")) or "untitled"


def article_path(post_id, date, title):
    d = date[:10]
    return f"articles/{d[:4]}/{d[5:7]}/{d}-{post_id}-{safe_name(title)}.md"


def norm_url(u):
    """跟浏览器一样，去掉地址里的换行、制表符和首尾空格。"""
    return re.sub(r"[\t\r\n]", "", u or "").strip()


def is_site_image(u):
    try:
        p = urllib.parse.urlsplit(u)
    except ValueError:
        return False
    return p.scheme in ("http", "https") and p.netloc.lower() in SITE_HOSTS and bool(p.path.strip("/"))


def image_path(u):
    p = urllib.parse.urlsplit(u)
    parts = [re.sub(r'[\\:*?"<>|]', "_", x) for x in urllib.parse.unquote(p.path).split("/") if x and x not in (".", "..")]
    return "images/" + p.netloc.lower() + "/" + "/".join(parts)


def link_to(target, from_file):
    rel = os.path.relpath(target, os.path.dirname(from_file))
    return urllib.parse.quote(rel.replace(os.sep, "/"))


# ---------- git（支持只拉取部分文件的轻量副本） ----------

def in_git():
    return os.path.isdir(os.path.join(ROOT, ".git"))


def remove_file(rel):
    if in_git():
        subprocess.run(["git", "-C", ROOT, "rm", "-q", "--sparse", "--ignore-unmatch", "--", rel],
                       capture_output=True)
    p = os.path.join(ROOT, rel)
    if os.path.exists(p):
        os.remove(p)


_INDEX = None


def index_blob(rel):
    """git 里记录的文件版本号（轻量副本里没拉到本地的文件也能查到）。"""
    global _INDEX
    if _INDEX is None:
        _INDEX = {}
        if in_git():
            out = subprocess.run(["git", "-C", ROOT, "ls-files", "-s", "-z"], capture_output=True).stdout
            for e in out.split(b"\0"):
                if e:
                    meta, path = e.split(b"\t", 1)
                    _INDEX[path.decode("utf-8")] = meta.split()[1].decode()
    return _INDEX.get(rel)


def write_file(rel, text):
    p = os.path.join(ROOT, rel)
    data = text.encode("utf-8")
    if not os.path.exists(p):
        blob = index_blob(rel)
        if blob and blob == hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest():
            return False  # 跟 git 里的版本一模一样，不用写
    os.makedirs(os.path.dirname(p), exist_ok=True)
    old = None
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            old = f.read()
    if old != text:
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)
        return True
    return False


# ---------- 转换 ----------

def _is_punct(ch):
    import unicodedata
    return unicodedata.category(ch)[0] in "PS"


def _converter():
    """加粗、斜体的内容如果以标点开头或结尾（如“作者：”），GitHub 不认 ** 和 * 写法，
    这时改用 <strong>、<em> 标签；其他情况照常用 ** 和 *。"""
    from markdownify import MarkdownConverter

    class Converter(MarkdownConverter):
        def _wrap(self, text, md, tag):
            core = text.strip()
            if not core:
                return text
            lead = text[:len(text) - len(text.lstrip())]
            trail = text[len(text.rstrip()):]
            if "\n" in core:  # 加粗跨了好几行：每一行分别加粗，否则 GitHub 认不出来
                parts = re.split(r"(\s*\n\s*)", core)
                return lead + "".join(p if not p.strip() else self._wrap(p, md, tag) for p in parts) + trail
            if _is_punct(core[0]) or _is_punct(core[-1]) or md in core:
                return f"{lead}<{tag}>{core}</{tag}>{trail}"
            return f"{lead}{md}{core}{md}{trail}"

        def convert_strong(self, el, text, *args, **kw):
            return self._wrap(text, "**", "strong")

        def convert_em(self, el, text, *args, **kw):
            return self._wrap(text, "*", "em")

        convert_b = convert_strong
        convert_i = convert_em

    return Converter(heading_style="ATX", bullets="-", strip=["span", "font"])


def post_images(content_html, featured_url):
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(content_html, "html.parser")
    urls = []
    for img in soup.find_all("img"):
        src = norm_url(img.get("src") or img.get("data-src"))
        if src:
            urls.append(src)
    for a in soup.find_all("a", href=True):  # 点开看大图的链接
        href = norm_url(a["href"])
        if re.search(r"\.(jpe?g|png|gif|webp)$", href.split("?")[0], re.I):
            urls.append(href)
    if featured_url:
        urls.append(norm_url(featured_url))
    return [u for u in dict.fromkeys(urls) if is_site_image(u)]


def render(post, cats, tags, images, featured_url):
    """images: {官网图片地址: 仓库路径}，只含已下载成功的。"""
    from bs4 import BeautifulSoup
    title = html.unescape(post["title"]["rendered"]).strip() or f"文章 {post['id']}"
    path = article_path(post["id"], post["date"], title)
    soup = BeautifulSoup(post["content"]["rendered"], "html.parser")

    for tag in soup.find_all(["iframe", "object", "embed", "video", "audio"]):
        src = tag.get("src") or tag.get("data")
        if not src and tag.find("source"):
            src = tag.find("source").get("src")
        if src:
            a = soup.new_tag("a", href=src)
            a.string = "（嵌入的视频或媒体，点此打开）"
            p = soup.new_tag("p")
            p.append(a)
            tag.replace_with(p)
        else:
            tag.decompose()
    # 紧挨着的两段加粗（或斜体）合并成一段，比如 <strong>势必会走向</strong><strong>独裁</strong>
    for group in (("strong", "b"), ("em", "i")):
        for tag in soup.find_all(list(group)):
            if getattr(tag, "decomposed", False) or tag.parent is None:
                continue
            nxt = tag.next_sibling
            while nxt is not None and getattr(nxt, "name", None) in group:
                following = nxt.next_sibling
                for child in list(nxt.contents):
                    tag.append(child)
                nxt.decompose()
                nxt = following
    for img in soup.find_all("img"):
        src = norm_url(img.get("src") or img.get("data-src"))
        alt = img.get("alt", "")
        img.attrs = {"src": link_to(images[src], path) if src in images else src, "alt": alt}
    for a in soup.find_all("a", href=True):
        href = norm_url(a["href"])
        a["href"] = link_to(images[href], path) if href in images else href
    featured_url = norm_url(featured_url) or None

    body = _converter().convert(str(soup))
    body = re.sub(r"[ \t]+\n", "\n", body)
    body = re.sub(r"\n{3,}", "\n\n", body).strip()

    cat_names = [cats.get(c, str(c)) for c in post.get("categories", [])]
    tag_names = [tags.get(t, str(t)) for t in post.get("tags", [])]
    date = post["date"][:16].replace("T", " ")
    j = lambda v: json.dumps(v, ensure_ascii=False)
    lines = ["---", f"title: {j(title)}", f"date: {j(date)}", f"categories: {j(cat_names)}",
             f"tags: {j(tag_names)}", f"source: {j(post['link'])}", f"id: {post['id']}", "---", "",
             f"# {title}", "",
             f"官网原文：{post['link']}  ", f"发布时间：{date}" + (f"　分类：{'、'.join(cat_names)}" if cat_names else ""), ""]
    in_body = featured_url and featured_url in post_images(post["content"]["rendered"], None)
    if featured_url and not in_body:  # 封面图不在正文里时才单独放在开头，避免重复
        src = link_to(images[featured_url], path) if featured_url in images else featured_url
        lines += [f"![封面图]({src})", ""]
    text = "\n".join(lines).rstrip("\n") + "\n\n" + body + "\n"  # 文章开头信息和正文之间空一行
    meta = {"title": title, "date": date, "path": path, "categories": cat_names,
            "modified_gmt": post["modified_gmt"], "images": post_images(post["content"]["rendered"], featured_url)}
    return path, text, meta


# ---------- 图片下载 ----------

def download_images(s, urls, state):
    import threading
    missing = state.setdefault("missing", {})  # 官网上本身就打不开（404）的图片，每周重试一次
    week_ago = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=7)).strftime("%Y-%m-%d")
    todo = [u for u in urls if u not in state["images"] and missing.get(u, "0000") < week_ago]
    failed = []
    conn_fail, lock = {}, threading.Lock()  # 同一个图片网址连续连不上 5 次，这一轮就跳过它

    def one(u):
        rel = image_path(u)
        host = urllib.parse.urlsplit(u).netloc.lower()
        if conn_fail.get(host, 0) >= 5:
            return u, None, "图片网址连不上，本轮跳过"
        try:
            r = s.get(safe_url(re.sub(r"^http://", "https://", u)), timeout=120)
            if r.status_code in (404, 410):
                return u, "missing", f"HTTP {r.status_code}（官网上这张图本身就打不开）"
            if r.status_code != 200 or not r.content:
                return u, None, f"HTTP {r.status_code}"
            if "text/html" in r.headers.get("Content-Type", ""):
                return u, None, "返回的是网页不是图片"
            p = os.path.join(ROOT, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as f:
                f.write(r.content)
            with lock:
                conn_fail[host] = 0
            return u, {"path": rel, "bytes": len(r.content), "sha256": hashlib.sha256(r.content).hexdigest()}, None
        except Exception as e:
            if "Connection" in type(e).__name__ or "Proxy" in type(e).__name__:
                with lock:
                    conn_fail[host] = conn_fail.get(host, 0) + 1
            return u, None, type(e).__name__

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        for i, (u, info, err) in enumerate(ex.map(one, todo), 1):
            if info == "missing":
                missing[u] = today
                print(f"官网缺图：{u}（{err}）")
            elif info:
                state["images"][u] = info
                missing.pop(u, None)
            else:
                failed.append((u, err))
            if i % 200 == 0:
                print(f"  图片 {i}/{len(todo)}", flush=True)
    return failed


# ---------- 目录 ----------

def month_label(ym):
    return f"{ym[:4]}年{int(ym[5:7])}月"


def write_indexes(state):
    posts = sorted(state["posts"].values(), key=lambda m: (m["date"], m["path"]), reverse=True)
    by_month = {}
    for m in posts:
        by_month.setdefault(m["date"][:7], []).append(m)
    changed = 0
    for ym, items in by_month.items():
        rel = f"articles/{ym[:4]}/{ym[5:7]}/README.md"
        lines = [f"# {month_label(ym)}文章（{len(items)} 篇）", "", "[返回总目录](../../../README.md)", ""]
        for m in items:
            cats = f"　{'、'.join(m['categories'])}" if m["categories"] else ""
            lines.append(f"- {m['date'][:10]}　[{m['title']}]({link_to(m['path'], rel)}){cats}")
        changed += write_file(rel, "\n".join(lines) + "\n")
    # 删掉已经没有文章的月份目录
    for ym in state.get("months", []):
        if ym not in by_month:
            remove_file(f"articles/{ym[:4]}/{ym[5:7]}/README.md")
    state["months"] = sorted(by_month)

    first, last = (posts[-1]["date"][:10], posts[0]["date"][:10]) if posts else ("", "")
    img_mb = sum(i["bytes"] for i in state["images"].values()) / 1048576
    L = ["# 《在野党》官网文章存档", "",
         f"本仓库自动同步《在野党》官网 {SITE}/ 的全部文章，每 3 小时检查一次：官网新发布、修改或删除的文章，都会自动同步到这里。"
         "文章里的图片也一并保存在本仓库，官网打不开时也能完整阅读。", "",
         f"- 文章总数：**{len(posts)} 篇**（{first} 至 {last}）",
         f"- 图片：{len(state['images'])} 张，共 {img_mb:.0f} MB",
         f"- 《在野党》杂志 PDF 电子版：{EBOOK}", "",
         "每篇文章开头都有官网原文链接。文章按发布月份存放在 `articles/年/月/` 文件夹里。", "",
         "## 按月浏览", "", "| 月份 | 篇数 |", "|---|---|"]
    for ym in sorted(by_month, reverse=True):
        L.append(f"| [{month_label(ym)}](articles/{ym[:4]}/{ym[5:7]}/README.md) | {len(by_month[ym])} |")
    L += ["", "## 最新 50 篇", ""]
    for m in posts[:50]:
        cats = f"　{'、'.join(m['categories'])}" if m["categories"] else ""
        L.append(f"- {m['date'][:10]}　[{m['title']}]({urllib.parse.quote(m['path'])}){cats}")
    changed += write_file("README.md", "\n".join(L) + "\n")
    return changed


# ---------- 主流程 ----------

def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    return {"posts": {}, "images": {}, "months": []}


def save_state(state):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    state["posts"] = dict(sorted(state["posts"].items(), key=lambda kv: int(kv[0])))
    state["images"] = dict(sorted(state["images"].items()))
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
        f.write("\n")


def main():
    limit = int(sys.argv[sys.argv.index("--limit") + 1]) if "--limit" in sys.argv else None
    s = make_session()
    state = load_state()

    cats = {c["id"]: html.unescape(c["name"]) for c in api_all(s, "categories", {"_fields": "id,name"})}
    tags = {t["id"]: html.unescape(t["name"]) for t in api_all(s, "tags", {"_fields": "id,name"})}
    index = api_all(s, "posts", {"_fields": "id,date,modified_gmt"})
    print(f"官网现有文章 {len(index)} 篇")
    if not index:
        sys.exit("官网接口没有返回任何文章，为安全起见不做任何删除")
    index.sort(key=lambda p: p["date"], reverse=True)
    if limit:
        index = index[:limit]
    remote = {str(p["id"]): p for p in index}
    local = state["posts"]

    rerender_all = "--rerender-all" in sys.argv  # 改了转换规则后，全部文章重新生成一次
    todo = [pid for pid, p in remote.items()
            if rerender_all or pid not in local or local[pid]["modified_gmt"] != p["modified_gmt"]
            or local[pid].get("pending")]
    deleted = [] if limit else [pid for pid in local if pid not in remote]
    if not limit and len(deleted) > max(20, len(local) // 10):
        sys.exit(f"官网有 {len(deleted)} 篇文章不见了，数量太多，可能是官网出了问题，这次不删除任何文章")
    print(f"需要新增或更新 {len(todo)} 篇，需要删除 {len(deleted)} 篇")

    full = api_include(s, "posts", [int(x) for x in todo], POST_FIELDS) if todo else []
    featured_ids = {p["featured_media"] for p in full if p.get("featured_media")}
    featured = {}
    if featured_ids:
        for m in api_include(s, "media", featured_ids, "id,source_url"):
            featured[m["id"]] = m.get("source_url")

    all_urls = []
    for p in full:
        all_urls += post_images(p["content"]["rendered"], featured.get(p.get("featured_media")))
    failed = download_images(s, list(dict.fromkeys(all_urls)), state) if all_urls else []
    failed_set = {u for u, _ in failed}
    images = {u: i["path"] for u, i in state["images"].items()}

    added = updated = 0
    for p in full:
        pid = str(p["id"])
        f_url = featured.get(p.get("featured_media"))
        path, text, meta = render(p, cats, tags, images, f_url)
        if failed_set & set(meta["images"]):
            meta["pending"] = True  # 有图片没下载成功，下次再试
        old = local.get(pid)
        if old and old["path"] != path:
            remove_file(old["path"])
        write_file(path, text)
        if old:
            updated += 1
        else:
            added += 1
        local[pid] = meta

    for pid in deleted:
        remove_file(local[pid]["path"])
        del local[pid]

    removed_imgs = 0
    if not limit:
        used = {u for m in local.values() for u in m["images"]}
        for u in [u for u in state["images"] if u not in used]:
            remove_file(state["images"][u]["path"])
            del state["images"][u]
            removed_imgs += 1
        for u in [u for u in state.get("missing", {}) if u not in used]:
            del state["missing"][u]

    idx_changed = write_indexes(state)
    if added or updated or deleted or removed_imgs or idx_changed or failed:
        state["last_change"] = datetime.datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M")
        save_state(state)
    summary = (f"新增 {added} 篇，更新 {updated} 篇，删除 {len(deleted)} 篇，"
               f"删除不再使用的图片 {removed_imgs} 张，图片下载失败 {len(failed)} 张")
    print(summary)
    with open("/tmp/sync_summary", "w", encoding="utf-8") as f:
        f.write(summary + "\n")
    for u, err in failed[:20]:
        print(f"图片下载失败：{u}（{err}）")


if __name__ == "__main__":
    main()
