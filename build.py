"""Build from fresh GitHub snapshots with Python 3.9+ and pinned pgit."""
import functools
import html
import http.server
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parent
REPOS = json.loads((ROOT / "repos.json").read_text())
SITE = "https://ivaniscoding.pages.dev"
LIMIT = 25 * 1024**2
# Ignore local URL rewrites, Git templates, credential helpers and background GC.
GIT_ENV = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="https:http",
               GIT_CONFIG_COUNT="4",
               GIT_CONFIG_KEY_0="http.followRedirects", GIT_CONFIG_VALUE_0="false",
               GIT_CONFIG_KEY_1="fetch.recurseSubmodules", GIT_CONFIG_VALUE_1="false",
               GIT_CONFIG_KEY_2="gc.auto", GIT_CONFIG_VALUE_2="0",
               GIT_CONFIG_KEY_3="maintenance.auto", GIT_CONFIG_VALUE_3="false")


def git(*args):
    return subprocess.check_output(["git", *args], env=GIT_ENV, text=True).strip()


def snapshot(repo, url, exclude):
    lines = git("ls-remote", "--symref", url, "HEAD").splitlines()
    match = re.fullmatch(r"ref: (refs/heads/.+)\tHEAD", lines[0]) if lines else None
    if not match:
        raise ValueError(f"{url}: could not determine default branch from HEAD")
    branch = match[1]
    git("init", "--bare", "--template=", repo)
    git("-C", repo, "remote", "add", "origin", url)
    specs = ["+refs/heads/*:refs/heads/*", "+refs/tags/*:refs/tags/*"]
    if exclude:
        if branch == "refs/heads/gh-pages":
            raise ValueError("rustworkx default branch is excluded")
        specs.append("^refs/heads/gh-pages")
    git("-C", repo, "config", "--unset-all", "remote.origin.fetch")
    for spec in specs:
        git("-C", repo, "config", "--add", "remote.origin.fetch", spec)
    git("-C", repo, "fetch", "--prune", "--no-tags", "origin")
    git("-C", repo, "show-ref", "--verify", branch)
    git("-C", repo, "symbolic-ref", "HEAD", branch)
    actual = git("-C", repo, "for-each-ref", "--format=%(objectname)%09%(refname)").splitlines()
    wanted = git("ls-remote", "--refs", url, "refs/heads/*", "refs/tags/*").splitlines()
    if exclude:
        wanted = [line for line in wanted if not line.endswith("\trefs/heads/gh-pages")]
    if sorted(actual) != sorted(wanted):
        raise ValueError(f"{url}: fetched refs differ from source")


def export(repo, dest):
    git("-C", repo, "repack", "-ad", "--max-pack-size=24m")
    git("-C", repo, "update-server-info")
    git("-C", repo, "fsck", "--full")
    packs = (repo / "objects/info/packs").read_text().splitlines()
    paths = ["HEAD", "info/refs", "objects/info/packs"]
    for entry in filter(None, packs):
        match = re.fullmatch(r"P (pack-[0-9a-f]{40})\.pack", entry)
        if not match:
            raise ValueError(f"{repo}: unexpected pack entry {entry!r}")
        name = match[1]
        paths.extend(f"objects/pack/{name}.{ext}" for ext in ("pack", "idx"))
    if (repo / "objects/info/alternates").exists():
        raise ValueError(f"{repo}: unexpected alternates")
    for rel in paths:
        src = repo / rel
        if src.resolve() != src or src.stat().st_size > LIMIT:
            raise ValueError(f"Invalid transport asset {dest / rel}: {src.stat().st_size} bytes")
        (dest / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest / rel)


def smoke(site, base, attempts=1):
    # Compare response bodies and reject all redirects, including discovery redirects.
    def check(path, file, status="200"):
        for attempt in range(1, attempts + 1):
            try:
                with tempfile.NamedTemporaryFile() as body:
                    meta = subprocess.check_output(["curl", "-sS", "--max-time", "120", "-o", body.name,
                        "-w", "%{response_code} %{content_type}", base + path], text=True)
                    if meta.split(" ")[0] != status or (file and Path(body.name).read_bytes() != file.read_bytes()):
                        raise ValueError(f"{path}: unexpected response ({meta})")
                    print(path, meta, flush=True)
                    return
            except (subprocess.CalledProcessError, ValueError):
                if attempt == attempts:
                    raise
                time.sleep(2 * attempt)

    check("/", site / "index.html")
    for item in REPOS:
        slug = item["source"].split("/")[1].lower()
        check(f"/{slug}/", site / slug / "index.html")
        if not item["transport"]:
            continue
        path = f"/git/{slug}.git"
        dest = site / path[1:]
        check(path + "/info/refs?service=git-upload-pack", dest / "info/refs")
        check(path + "/HEAD", dest / "HEAD")
        check(path + "/objects/ff/" + "0"*38, None, "404")
        for pack in (dest / "objects/pack").glob("*.pack"):
            check(path + "/objects/pack/" + pack.name, pack)
        refs = git("ls-remote", "--symref", base + path).splitlines()
        expected = (dest / "info/refs").read_text().splitlines()
        head = (dest / "HEAD").read_text().strip()
        tip = dict(line.split("\t")[::-1] for line in expected)[head[5:]]
        if sorted(refs) != sorted([*expected, head + "\tHEAD", tip + "\tHEAD"]):
            raise ValueError(f"{slug}: advertised refs differ")
        with tempfile.TemporaryDirectory() as clone:
            git("clone", "--no-checkout", base + path, clone)
            git("-C", clone, "fsck", "--full")
            git("-C", clone, "fetch", "origin")
            git("-C", clone, "pull", "--ff-only")


def build():
    with tempfile.TemporaryDirectory(prefix=".build-", dir=ROOT) as tmp:
        work = Path(tmp)
        site = work / "site"
        site.mkdir()
        cards = []
        seen_slugs = set()
        for item in REPOS:
            label = item["source"].split("/")[1]
            slug = label.lower()
            if slug in seen_slugs:
                raise ValueError(f"Duplicate repository slug: {slug}")
            seen_slugs.add(slug)
            url = "https://github.com/" + item["source"]
            repo = work / (slug + ".git")
            snapshot(repo, url + ".git", slug == "rustworkx")
            clone_url = url + ".git"
            command = ""
            if item["transport"]:
                path = f"git/{slug}.git"
                export(repo, site / path)
                clone_url = f"{SITE}/{path}"
                command = f"<p><code>git clone {html.escape(clone_url)}</code></p>"
            out = site / slug
            subprocess.run(["pgit", "--repo", repo, "--out", out, "--label", label,
                "--revs", "HEAD", "--root-relative", f"/{slug}/", "--max-commits", "200",
                "--theme", "github", "--clone-url", clone_url, "--contrib-url", url,
                "--issues-url", url + "/issues"], env=GIT_ENV, check=True)
            for file in out.rglob("*"):
                if not file.is_symlink() and file.is_file() and file.stat().st_size > LIMIT:
                    print("Replacing", file.relative_to(site))
                    if file.suffix == ".html":
                        file.write_text("<title>File too large</title><h1>File was over limit, sorry.</h1>\n")
                    else:
                        file.write_text("File was over limit, sorry.\n")
            desc = f'<p>{html.escape(item["description"])}</p>' if item["description"] else ""
            cards.append(f'<div class="repo"><h3><a href="/{html.escape(slug, quote=True)}/">{html.escape(label)}</a></h3>'
                         f'{desc}<a href="{html.escape(url, quote=True)}">GitHub source</a>{command}</div>')
        page = (ROOT / "index.html").read_text().replace("<!-- repositories -->", "\n".join(cards))
        (site / "index.html").write_text(page)
        (site / "404.html").write_text("<title>Not found</title><h1>Not found</h1>\n")
        sizes = []
        for file in site.rglob("*"):
            if file.is_symlink():
                raise ValueError(f"Unexpected symlink {file}")
            if file.is_file():
                sizes.append((file.stat().st_size, str(file.relative_to(site))))
        print(f"{len(sizes)} files. Largest assets:", sorted(sizes, reverse=True)[:5], flush=True)
        if len(sizes) > 20000 or max(sizes)[0] > LIMIT:
            raise ValueError("Site exceeds Pages limits")
        handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=site)
        with http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                smoke(site, f"http://127.0.0.1:{server.server_port}")
            finally:
                server.shutdown()
        public = ROOT / "public"
        previous = work / "previous"
        if public.exists():
            public.rename(previous)
        try:
            site.rename(public)
        except OSError:
            if previous.exists():
                previous.rename(public)
            raise


if __name__ == "__main__":
    import sys
    if sys.argv[1:] == ["--live-smoke"]:
        smoke(ROOT / "public", SITE, attempts=6)
    else:
        build()
