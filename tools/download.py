"""Download a mod archive from GAMMA's download list, the way GAMMA's own launcher does.

For a ModDB entry (https://www.moddb.com/<downloads|addons>/start/<id>):
  1. read the start page and take its mirror link (/downloads/mirror/<id>/...);
  2. that link redirects to the file on a ModDB server: download it;
  3. read the mod's page (5th column of the list) for the file's MD5 hash, and check the download.
Other links (GitHub and the like) are downloaded directly.

ModDB sometimes answers scripts with a Cloudflare check (whole countries or networks get it).
This tool never tries to get around that: it raises Blocked, and the app falls back to opening
the page in the browser so you download it yourself.
"""
import hashlib
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from tools.common import Fail, lp, remove_file

UA = "GAMMA-Standalone/1.0 (+https://github.com/soleritu/gamma-standalone)"
CHUNK = 1 << 20


class Blocked(Fail):
    """ModDB wants a browser check: download by hand instead."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _open(url, redirect=True, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html,application/octet-stream,*/*"})
    opener = urllib.request.build_opener() if redirect else urllib.request.build_opener(_NoRedirect)
    return opener.open(req, timeout=timeout)


def _page(url):
    try:
        with _open(url) as r:
            return r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace") if e.fp else ""
        if e.code in (403, 429, 503) and ("cloudflare" in body.lower() or "challenge" in body.lower() or e.code == 403):
            raise Blocked("ModDB asks for a browser check from your network, so the app can't download from it. "
                          "Open the download page and download the file yourself.")
        raise Fail("ModDB answered %s for %s." % (e.code, url))
    except (urllib.error.URLError, OSError) as e:
        raise Fail("Couldn't reach ModDB (%s). Check your internet connection and try again." % getattr(e, "reason", e))


def _challenged(html):
    low = html.lower()
    return "cf-chl" in low or "just a moment" in low[:3000] or "challenge-platform/h/" in low


def moddb_file_url(start_url):
    """The direct file URL behind a ModDB start link."""
    m = re.search(r"/(\d+)/?$", start_url.split("?")[0])
    if not m:
        raise Fail("Unexpected ModDB link: %s" % start_url)
    mid = m.group(1)
    html = _page(start_url)
    link = re.search(r"/(?:downloads|addons)/mirror/%s/[^\"'<>\s]+" % mid, html)
    if not link and _challenged(html):
        raise Blocked("ModDB asks for a browser check from your network, so the app can't download from it. "
                      "Open the download page and download the file yourself.")
    if not link:
        raise Fail("ModDB's page has no download link for this mod right now (it may have been removed or changed). "
                   "Open the download page to check.")
    mirror = urllib.parse.urljoin("https://www.moddb.com", link.group(0).replace("&amp;", "&"))
    try:
        with _open(mirror, redirect=False) as r:
            loc = r.headers.get("Location")
    except urllib.error.HTTPError as e:
        loc = e.headers.get("Location") if e.code in (301, 302, 303, 307, 308) else None
        if not loc:
            raise Fail("ModDB's mirror answered %s." % e.code)
    except (urllib.error.URLError, OSError) as e:
        raise Fail("Couldn't reach ModDB's download server (%s)." % getattr(e, "reason", e))
    if not loc:
        raise Fail("ModDB's mirror didn't give a file link.")
    return urllib.parse.urljoin(mirror, loc)


def moddb_info(page_url):
    """{'filename', 'md5'} from a mod's ModDB page (empty if unavailable)."""
    if not page_url or "moddb.com" not in page_url:
        return {}
    try:
        html = _page(page_url)
    except Fail:
        return {}
    info = {}
    for label, key in (("Filename", "filename"), ("MD5 Hash", "md5")):
        m = re.search(r"<h5>\s*%s\s*</h5>\s*<span[^>]*>\s*([^<]+?)\s*</span>" % re.escape(label), html, re.I)
        if m:
            info[key] = m.group(1).strip()
    return info


def _safe_name(name):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", os.path.basename(name)).strip(" .")
    return name or "download"


def download(url, page_url, folder, progress=print, _bad=None):
    """Download one mod archive into folder; returns its path. Checks the MD5 when ModDB gives one.

    A damaged download is fetched once more through a fresh link (_bad: the MD5 the first try gave).
    """
    os.makedirs(folder, exist_ok=True)
    info = {}
    if "moddb.com" in url:
        file_url = moddb_file_url(url)
        info = moddb_info(page_url)
    else:
        file_url = url
    name = _safe_name(info.get("filename") or urllib.parse.unquote(urllib.parse.urlparse(file_url).path) or "download")
    dst = os.path.join(folder, name)
    if info.get("md5") and os.path.isfile(dst) and _md5(dst) == info["md5"].lower():
        progress("Already downloaded: %s" % name)
        return dst
    tmp = dst + ".part"
    last_err = None
    for attempt in range(3):
        try:
            with _open(file_url, timeout=60) as r, open(lp(tmp), "wb") as f:
                total = int(r.headers.get("Content-Length") or 0)
                done, shown, t0 = 0, -1, time.time()
                while True:
                    chunk = r.read(CHUNK)
                    if not chunk:
                        break
                    f.write(chunk)
                    done += len(chunk)
                    pct = int(done * 100 / total) if total else -1
                    if pct // 10 != shown // 10 or (not total and done // (50 * CHUNK) != shown):
                        shown = pct if total else done // (50 * CHUNK)
                        speed = done / max(time.time() - t0, 0.1) / 2 ** 20
                        progress("  %s: %s%.0f MB (%.1f MB/s)" % (name, "%d%%, " % pct if total else "", done / 2 ** 20, speed))
            if total and done < total:
                raise OSError("the download stopped at %d of %d bytes" % (done, total))
            last_err = None
            break
        except (urllib.error.URLError, OSError) as e:
            last_err = e
            time.sleep(3 * (attempt + 1))
    if last_err:
        try:
            remove_file(lp(tmp))
        except OSError:
            pass
        raise Fail("The download of %s failed (%s). Check your internet connection and try again." % (name, last_err))
    if info.get("md5"):
        got = _md5(tmp)
        if got != info["md5"].lower():
            remove_file(lp(tmp))
            if _bad is None:
                progress("  MD5 doesn't match (got %s, ModDB says %s): downloading once more" % (got, info["md5"]))
                return download(url, page_url, folder, progress, got)
            if got == _bad:
                raise Fail("%s doesn't match the MD5 on its ModDB page (got %s twice, the page says %s). The page is "
                           "probably being updated: try again later. Nothing was installed." % (name, got, info["md5"]))
            raise Fail("The downloaded %s is damaged (MD5 %s, ModDB says %s). Try again. Nothing was installed." %
                       (name, got, info["md5"]))
        progress("  MD5 checked: OK")
    if os.path.exists(dst):
        remove_file(lp(dst))
    os.replace(lp(tmp), lp(dst))
    return dst


def _md5(path):
    h = hashlib.md5()
    with open(lp(path), "rb") as f:
        for chunk in iter(lambda: f.read(CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()
