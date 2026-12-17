"""Crawl nguồn streaming m3u8 của AnimeVietsub qua nodriver (CDP async).

Từng dùng undetected-chromedriver (uc) để vượt CF, nhưng uc cần chromedriver
binaries khớp từng version Chrome (hay vỡ) và đã bị bỏ khỏi env. nodriver
(cùng tác giả, điều khiển Chrome qua CDP, không cần chromedriver) vượt CF
googleapiscdn ổn — avs_capture.py đã chạy pattern này.

Flow: sheet -> trang xem AVS -> danh sách tập (li.episode) -> trang TẬP
/tap-XX-<epId>.html -> iframe player googleapiscdn mà trang tập tự nhúng
(trang player KHÔNG chịu load top-level: request ngoài iframe trả "Video chỉ
có thể phát trong iframe.", kể cả khi Referer là trang AVS) -> inject
SHIELD_HOOK vào chính session của iframe rồi reload frame -> jwplayer()
.getPlaylist() -> url m3u8 (path tương đối, resolve theo origin TRANG player)
-> lưu text m3u8 vào Firebase cho artplayer/.

Shield v3 (từ ~2026-08): manifest thật bị mã hoá 2 lớp, player tự giải mã
trong page rồi mới phát được — script bắt kết quả trung gian qua hook rồi
giải nốt bằng Python (xem SHIELD_HOOK + build_shield_m3u8):
  1. playlist.m3u8 (text) chứa segment /chunks/...&_t=<b64> — nối các _t,
     unscramble (LCG seed X-Cache-Node) -> AES-GCM decrypt (key từ header
     X-Edge-Tag) -> transform _0x27da8e (xorshift32 seed FNV-1a
     permKey|permSalt) -> m3u8 thật: /hls/<24hex>.ts?e=<b64url>&i=<idx>.
  2. Mỗi URL: e = AES-CTR của URL lh3.googleusercontent, key =
     HMAC-SHA256(ascii(sessionKey), "url-cipher|<24hex>"), counter = i,
     sessionKey = jti của JWT (ký tự index lẻ). lh3 CORS mở, fetch trực
     tiếp được (đầu file có 127 byte PNG prefix, hls.js tự scan sync).
Hook bắt: markKey (permKey/permSalt) + plaintext AES-GCM (trước transform).
Với stream KHÔNG mã hoá, resolve segment về lh3 như cũ (build_m3u8).

Chạy TRONG thư mục scripts/ (cần r3fire.json). Phụ thuộc: nodriver, certifi.

Attach browser ngoài (Browser Sword, Chrome debug ...): set
AVS_M3U8_DEBUG_PORT (hoặc AVS_DEBUG_PORT) = port CDP (vd 9222) — nodriver
nối vào browser đó thay vì tự mở Chrome, cookie cf_clearance nằm sẵn trong
profile của browser ngoài, crawl dùng tab mới riêng để không đụng tab đang
mở và KHÔNG đóng browser ngoài khi kết thúc.

CLI:
  uv run python avs_m3u8.py probe <animeId>          # dump m3u8 1 tập (không ghi DB)
  uv run python avs_m3u8.py crawl <animeId> [numEps]  # crawl -> Firebase
  uv run python avs_m3u8.py file <animeId> [numEps] [outDir] [--upload] [--force]
  # --probe-keys: ghi lại mọi request /seg-key/ của player (17 byte) và thử giải
  #   mã segment đầu bằng AES-CTR; chỉ để điều tra, không đổi gì khi tắt cờ.
      # tải mp4 (bắt fMP4 player giải mã sẵn) vào outDir (mặc định downloads/).
      # --upload: đẩy luôn lên Firebase Storage (bucket r3fire.appspot.com) và in
      # URL phát được; cần scripts/r3fire.json (service-account key) trong thư mục
      # chạy, thiếu thì báo lỗi rõ chứ không chết giữa JWT.
      # Tập đã có node anime/<id>/<ep> trong Firebase thì BỎ QUA (im lặng) trừ khi
      # --force — để chạy hằng ngày không tải lại tập cũ.
"""

import os
import sys
import json
import base64
import hashlib
import hmac
import math
import re

sys.path.insert(0, ".")

try:
    import certifi
    os.environ.setdefault("SSL_CERT_FILE", certifi.where())
    os.environ.setdefault("REQUESTS_CA_BUNDLE", certifi.where())
except ImportError:
    pass

import nodriver as uc
from nodriver import cdp

from avs_extract import (
    read_sheet_row, norm_ep, fb_key, ep_sort_key, ep_title, DEFAULT_NUM_EPS,
    update_sheet_url, norm_host,
)

# Profile Chrome cho nodriver. Chạy song song nhiều tiến trình: set
# AVS_M3U8_PROFILE khác nhau mỗi tiến trình (cùng profile thì kẹt lock).
PROFILE = os.environ.get("AVS_M3U8_PROFILE", "/tmp/nd-avs-m3u8")

# Attach browser ngoài (Browser Sword, Chrome debug ...): port CDP của browser
# đó. Có giá trị thì nodriver nối vào browser có sẵn thay vì tự mở Chrome.
DEBUG_PORT = os.environ.get("AVS_M3U8_DEBUG_PORT") or os.environ.get("AVS_DEBUG_PORT")


async def start_browser(debug_port=None):
    """nodriver Chrome: không cần chromedriver nên không lệch version Chrome.
    Profile riêng giữ cookie cf_clearance giữa các lần chạy (CF chỉ challenge
    lần đầu); headless=False vì CF hay chặn headless.
    debug_port (mặc định DEBUG_PORT env): nối vào browser ngoài qua CDP
    (cookie cf_clearance nằm sẵn trong profile browser ngoài) — bỏ qua
    profile/args của mình. None/0 = tự mở Chrome riêng.
    Thử lại vài lần: chạy batch nhiều Chrome tuần tự cùng profile, lần sau
    hay start khi Chrome lần trước chưa thoát hẳn (còn giữ profile lock)."""
    if debug_port is None:
        debug_port = DEBUG_PORT
    if debug_port:
        return await uc.start(host="127.0.0.1", port=int(debug_port))
    import asyncio
    last = None
    for i in range(5):
        try:
            return await uc.start(
                user_data_dir=PROFILE, headless=False,
                browser_args=[
                    "--no-sandbox",
                    "--disable-gpu",
                    "--disable-dev-shm-usage",  # runner CI / docker: /dev/shm nhỏ
                    "--window-size=1280,900",
                    "--autoplay-policy=no-user-gesture-required",
                    "--mute-audio",
                ],
            )
        except Exception as e:
            last = e
            if i < 4:
                print(f"    ...Chrome chưa start ({e.__class__.__name__}), "
                      f"thử lại sau 5s...", flush=True)
                await asyncio.sleep(5)
    raise last


def stop_browser(browser, debug_port=None):
    if debug_port is None:
        debug_port = DEBUG_PORT
    if debug_port:
        return  # browser ngoài (Sword/Chrome debug) — không đóng, chỉ rã kết nối khi thoát tiến trình
    try:
        browser.stop()  # sync trong nodriver 0.50
    except Exception:
        pass


async def crawl_tab(browser, debug_port=None):
    """Tab dùng cho trang xem: khi attach browser ngoài thì mở tab mới để
    không điều khiển tab người dùng đang mở."""
    if debug_port is None:
        debug_port = DEBUG_PORT
    if debug_port:
        return await browser.get("about:blank", new_tab=True)
    return browser.main_tab


async def ev(tab, js, await_promise=False):
    """Chạy JS trong tab, trả giá trị JSON (return_by_value) hoặc None khi lỗi.

    Không dùng Tab.evaluate(): nó ép serialization 'deep' nên trả RemoteObject
    dạng cặp [key, {type,value}] khó dùng; gọi thẳng cdp.runtime.evaluate với
    return_by_value=True thì CDP trả JSON Python sẵn.
    """
    try:
        obj, err = await tab.send(cdp.runtime.evaluate(
            expression=js, await_promise=await_promise, return_by_value=True,
            user_gesture=True, allow_unsafe_eval_blocked_by_csp=True))
    except Exception:
        return None
    if err is not None or obj is None:
        return None
    return obj.value


async def wait_cf(tab, timeout=45):
    """Chờ Cloudflare challenge hết (title trang hết 'moment/verif/attention')."""
    for i in range(timeout):
        title = await ev(tab, "document.title") or ""
        t = title.lower()
        if t and "moment" not in t and "attention" not in t and "verif" not in t:
            return True
        if i % 8 == 0:
            print(f"    ...chờ CF t+{i}s title={title!r}", flush=True)
        await tab.sleep(1)
    return False


async def ensure_episode_list(tab, anime_id=None):
    """Trang GIỚI THIỆU (/phim/) không có li.episode — chuyển sang trang xem
    (/tap-) cùng bộ; sidebar trang giới thiệu có link bộ khác, đừng lấy nhầm.

    Url Sheet cũ sai slug (trang có slug khác link tập): match link /tap-
    theo ID anime (-aNNNN trong path) thay vì theo slug; vẫn không có thì
    nhấn nút "Xem..." của bộ này. Vào được trang xem thì ghi url đó vào
    Sheet (update_sheet_url) để những lần sau mở thẳng đúng trang."""
    for _ in range(10):  # chờ DOM sẵn rồi mới kết luận trang thiếu episode
        if await ev(tab, "!!document.querySelector('li.episode')"):
            return True
        await tab.sleep(1)
    link = await ev(tab, r"""(function(){
        var p = location.pathname.replace(/\/+$/, '');
        var cut = p.indexOf('/tap-');
        var base = cut > -1 ? p.slice(0, cut) : p;
        var as = document.querySelectorAll('a[href*="/tap-"]');
        for (var i = 0; i < as.length; i++) {
            if (as[i].hostname !== location.hostname) continue;
            if (as[i].pathname.indexOf(base + '/tap-') === 0) return as[i].href;
        }
        return null;
    })()""")
    how = "cùng slug"
    if not link:
        # slug Sheet != slug trang xem: match theo ID anime (-aNNNN/ trong path)
        link = await ev(tab, r"""(function(){
            var m = location.pathname.match(/-a(\d+)(?:\/|$)/);
            if (!m) return null;
            var as = document.querySelectorAll('a[href*="/tap-"]');
            for (var i = 0; i < as.length; i++) {
                if (as[i].hostname !== location.hostname) continue;
                if (as[i].pathname.indexOf('-a' + m[1] + '/') === -1) continue;
                return as[i].href;
            }
            return null;
        })()""")
        how = "theo ID anime"
    if not link:
        # phim lẻ / không có link tap- trên trang: nhấn nút "Xem..." của bộ này.
        # Ưu tiên <a> (điều hướng được: .../xem-phim.html có danh sách tập) trước
        # <button> (hay mở modal player — không có danh sách tập). <a> phải chứa
        # ID anime trong href (-aNNNN/) — kẻo bắt nhầm link site-wide kiểu
        # "Xem ngẫu nhiên" (/random-anime/); loại "Xem thêm" — link sang trang khác.
        link = await ev(tab, r"""(function(){
            var m = location.pathname.match(/-a(\d+)(?:\/|$)/);
            var xem = document.querySelectorAll('a[href*="xem-phim"]');
            for (var i = 0; i < xem.length; i++) {
                if (xem[i].hostname !== location.hostname) continue;
                if (m && xem[i].pathname.indexOf('-a' + m[1] + '/') === -1) continue;
                return xem[i].href;
            }
            var els = document.querySelectorAll('a, button');
            for (var j = 0; j < els.length; j++) {
                var a = els[j];
                if (a.tagName !== 'A' || !a.href) continue;
                if (a.hostname !== location.hostname) continue;
                if (m && a.pathname.indexOf('-a' + m[1] + '/') === -1) continue;
                var t = (a.textContent || '').trim();
                if (/^xem/i.test(t) && !/th[eê]m/i.test(t)) return a.href;
            }
            for (var k = 0; k < els.length; k++) {
                var b = els[k];
                if (b.tagName !== 'BUTTON') continue;
                var t2 = (b.textContent || '').trim();
                if (/^xem/i.test(t2) && !/th[eê]m/i.test(t2)) {
                    b.click(); return 'CLICKED';
                }
            }
            return null;
        })()""")
        how = "nút Xem"
    if not link:
        # Debug: trang load xong (title sạch) mà không có link tập — dump xem
        # server trả gì (CF block page, redirect domain khác, 404, ...).
        dbg = await ev(tab, r"""(function(){
            var b = (document.body && (document.body.innerText || '')) || '';
            return location.href + ' | title=' + document.title +
                   ' | body=' + b.replace(/\s+/g, ' ').slice(0, 200);
        })()""")
        print("  (không thấy link tập nào của bộ này trên trang giới thiệu)",
              flush=True)
        print(f"  [debug] {dbg}", flush=True)
        return False
    print(f"  (trang giới thiệu -> trang xem [{how}]: {link})", flush=True)
    if link != "CLICKED":
        # Link tập có host khác host đang mở (site xoay domain giữa chừng,
        # 2026-11-29: trang .zone nhãn link sang www.animevietsub.bid chưa
        # sống DNS) -> rewrite về domain hiện hành trước khi điều hướng.
        await tab.get(norm_host(link))
    await wait_cf(tab)
    have = False
    for _ in range(10):  # chờ trang xem render danh sách tập
        have = await ev(tab, "!!document.querySelector('li.episode')")
        if have:
            break
        await tab.sleep(1)
    if have and anime_id and how != "cùng slug":
        # url Sheet cũ không vào thẳng trang xem — ghi lại url đúng vào Sheet
        new_url = await ev(tab, "location.href")
        try:
            if update_sheet_url(anime_id, new_url):
                print(f"  (đã update url Sheet -> {new_url})", flush=True)
        except Exception as e:
            print(f"  (update url Sheet lỗi: {e})", flush=True)
    return bool(have)


async def list_episodes(tab):
    """Trên trang xem: trả list {ep, hash, id} cho từng tập (ep lấy từ text nút)."""
    raw = None
    for _ in range(20):
        raw = await ev(tab, r"""(function(){
            var as = document.querySelectorAll('li.episode a[data-hash]');
            var out = [];
            for (var i = 0; i < as.length; i++) {
                out.push({hash: as[i].dataset.hash, id: as[i].dataset.id,
                          href: as[i].href,
                          text: (as[i].textContent || '').trim()});
            }
            return {n: out.length, eps: out};
        })()""")
        if raw and raw.get("n"):
            break
        await tab.sleep(1)
    eps, seen = [], set()
    for x in (raw or {}).get("eps", []):
        if not x.get("hash"):
            continue
        ep = norm_ep(x.get("text"))
        if ep is None or ep in seen:
            continue
        seen.add(ep)
        eps.append({"ep": ep, "hash": x["hash"], "id": x["id"],
                    "href": x.get("href")})
    return eps


async def ajax_player(tab, ep, play):
    """POST /ajax/player từ context trang xem (đem theo cookie CF của trang)."""
    form = json.dumps({"link": ep["hash"], "id": str(ep["id"]),
                       "play": play, "backuplinks": "1"})
    raw = await ev(tab, """(async function(){
        try {
            const r = await fetch('/ajax/player?v=2019a', {
                method: 'POST',
                headers: {'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8',
                          'X-Requested-With': 'XMLHttpRequest'},
                body: new URLSearchParams(%s).toString(),
                credentials: 'include'});
            return {r: await r.text()};
        } catch (e) { return {r: null, e: '' + e}; }
    })()""" % form, await_promise=True)
    text = (raw or {}).get("r")
    try:
        return json.loads(text)
    except Exception:
        return {"_raw": text}


async def wait_jwplayer(tab, timeout=90):
    """Chờ jwplayer + playlist sẵn trên trang player googleapiscdn (sau CF clear).
    Lần đầu profile chưa có cf_clearance, CF challenge có thể mất 10-40s."""
    for i in range(timeout):
        ok = await ev(tab, """(function(){
            try {
                return typeof jwplayer === 'function' &&
                       typeof jwplayer().getPlaylist === 'function' &&
                       (jwplayer().getPlaylist() || []).length > 0;
            } catch (e) { return false; }
        })()""")
        if ok:
            return True
        if i % 8 == 0:
            title = await ev(tab, "document.title") or ""
            print(f"    ...chờ CF/jwplayer t+{i}s title={title!r}", flush=True)
        await tab.sleep(1)
    return False


async def open_player_frame(tab, timeout=45):
    """iframe player (googleapiscdn) mà trang tập của AVS tự nhúng — dùng như tab.

    Trang player CHỈ chịu load trong iframe: mở top-level (tab riêng, kể cả khi
    gửi Referer là trang AVS) server trả "Video chỉ có thể phát trong iframe.",
    jwplayer không bao giờ init. Vì vậy phải dùng đúng iframe của site thay vì
    mở tab riêng như trước.

    SHIELD_HOOK phải có TRƯỚC khi avs-loader chạy, mà addScriptToEvaluate...
    đăng ký trên tab cha KHÔNG áp vào iframe cross-origin (OOPIF là target
    riêng): đăng ký hook trên chính session của frame rồi reload frame 1 lần.
    """
    for _ in range(timeout):
        for fr in await tab.get_frames():
            url = getattr(fr.target, "url", "") or ""
            if "googleapiscdn" not in url or "/player/" not in url:
                continue
            try:
                await fr.send(cdp.page.enable())
                await fr.send(
                    cdp.page.add_script_to_evaluate_on_new_document(source=SHIELD_HOOK))
                # reload trong chính context của frame (page.reload bị từ chối
                # trên OOPIF: "Command can only be executed on top-level targets")
                await ev(fr, "location.reload(); 1")
            except Exception as e:
                print(f"    ...hook iframe player lỗi ({e.__class__.__name__}), "
                      f"thử frame khác", flush=True)
                continue
            for _ in range(15):
                await tab.sleep(1)
                for f2 in await tab.get_frames():
                    u2 = getattr(f2.target, "url", "") or ""
                    if "googleapiscdn" in u2 and "/player/" in u2:
                        return f2
            return fr
        await tab.sleep(1)
    return None


async def get_m3u8_url(tab):
    """Trích url m3u8 từ jwplayer playlist. Path thường TƯƠNG ĐỐI (/playlist/...)
    và phải resolve theo origin TRANG PLAYER (host xoay: stream.googleapiscdn.com),
    KHÔNG phải theo host cứng — url kèm param fc=<base64 host player>, server
    check request đến đúng host đó (sai host -> 403 Invalid session)."""
    m = await ev(tab, """(function(){
        try {
            var p = jwplayer().getPlaylist()[0];
            var s = (p.allSources && p.allSources.length) ? p.allSources
                  : (p.sources || []);
            var u = null;
            for (var i = 0; i < s.length; i++) {
                if (s[i] && s[i].file) { u = s[i].file; break; }
            }
            if (!u && p.file) u = p.file;
            if (!u) return {u: null};
            return {u: new URL(u, location.href).href};
        } catch (e) { return {u: null, e: '' + e}; }
    })()""")
    return (m or {}).get("u")


async def fetch_text(tab, url):
    """fetch text trong page context player (same-origin googleapiscdn, qua CF)."""
    r = await ev(tab, """(async function(){
        try {
            const r = await fetch(%s, {credentials: 'include'});
            return {t: await r.text()};
        } catch (e) { return {t: null, e: '' + e}; }
    })()""" % json.dumps(url), await_promise=True)
    return (r or {}).get("t")


_SEG_KEY_RE = re.compile(r'URI="(https://[^"]*?/seg-key/[^"]*)"')


async def fetch_key_b64(tab, url):
    """Lấy 16 byte content key AES-128 (seg-key) trả base64, fetch trong page
    context player — host googleapiscdn chặn CORS nên chỉ lấy được same-origin
    trong trang player AVS; từ artplayer (rin2401.github.io) là Failed to fetch.
    URI token chỉ sống ~2h nên phải lấy lúc crawl, lưu node cho artplayer."""
    r = await ev(tab, """(async function(){
        try {
            const r = await fetch(%s, {credentials: 'include'});
            if (!r.ok) return {e: 'HTTP ' + r.status};
            const buf = new Uint8Array(await r.arrayBuffer());
            let s = '';
            for (const b of buf) s += String.fromCharCode(b);
            return {b64: btoa(s)};
        } catch (e) { return {e: '' + e}; }
    })()""" % json.dumps(url), await_promise=True)
    r = r or {}
    if r.get("e"):
        print(f"  [!]    fetch seg-key lỗi: {r['e']}", flush=True)
        return None
    return r.get("b64")


def _abs(url, base_url):
    """Rebase dòng url m3u8 về absolute theo base (origin của url m3u8)."""
    if url.startswith("http"):
        return url
    if url.startswith("/"):
        return "/".join(base_url.split("/")[:3]) + url  # scheme://host + path
    return base_url.rsplit("/", 1)[0] + "/" + url


async def resolve_segments(tab, lines, base_url):
    """Trả mảng URL cuối cùng cho từng dòng segment: rebase tương đối -> absolute,
    rồi GET theo redirect (in-browser, huỷ body) để biến googleapiscdn ->
    lh3.googleusercontent (CORS mở, không CF). Dùng GET vì HEAD bị 403; song song
    trong 1 lượt evaluate. Lỗi/403 thì giữ nguyên URL gốc."""
    abs_lines = [_abs(l, base_url) for l in lines]
    r = await ev(tab, """(async function(){
        const ls = %s;
        try {
            const out = await Promise.all(ls.map(u =>
                u.indexOf('googleapiscdn') >= 0
                  ? fetch(u, {credentials: 'include', redirect: 'follow'})
                      .then(r => {
                        try { if (r.body) r.body.cancel(); } catch (e) {}
                        return r.url || u;
                      }).catch(_ => u)
                  : u));
            return {a: out};
        } catch (e) { return {a: null}; }
    })()""" % json.dumps(abs_lines), await_promise=True)
    a = (r or {}).get("a")
    return a if isinstance(a, list) else abs_lines


async def build_m3u8(tab, m3u8_url):
    """Tải m3u8 (gỡ 1 lớp master nếu có), resolve segment -> lh3, trả text m3u8
    hoàn chỉnh. Với manifest có #EXT-X-KEY (Shield v3): segment cần header
    token do player tự tính, resolve không được -> giữ nguyên URL gốc."""
    text = await fetch_text(tab, m3u8_url)
    if not isinstance(text, str) or "#EXTM3U" not in text:
        raise RuntimeError(f"Không tải được m3u8: {str(text)[:120]}")

    # master playlist? -> lấy variant đầu, fetch media playlist
    if "#EXT-X-STREAM-INF" in text:
        variant = next((l.strip() for l in text.splitlines()
                        if l.strip() and not l.startswith("#")), None)
        if variant:
            m3u8_url = _abs(variant, m3u8_url)
            text = await fetch_text(tab, m3u8_url)

    out_lines = text.splitlines()
    seg_idx = [i for i, l in enumerate(out_lines)
               if l.strip() and not l.strip().startswith("#")]
    segs = [out_lines[i].strip() for i in seg_idx]
    if segs and "#EXT-X-KEY" not in text:
        resolved = await resolve_segments(tab, segs, m3u8_url)
        for i, r2 in zip(seg_idx, resolved):
            out_lines[i] = r2
    return "\n".join(out_lines)


def _shield_warn(text):
    """Trả dòng cảnh báo nếu manifest mã hoá Shield v3, ngược lại None."""
    keys = [l for l in text.splitlines() if l.startswith("#EXT-X-KEY")]
    if not keys:
        return None
    return ("manifest MÃ HOÁ Shield v3 (%s...) — sẽ giải mã qua caps hook "
            "(build_shield_m3u8)" % keys[0].split(",")[0].split(":", 1)[1].strip())


def _seg_hosts(text):
    hosts = set()
    for l in (text or "").splitlines():
        l = l.strip()
        if l and not l.startswith("#"):
            hosts.add(l.split("/")[2] if l.startswith("http") else "(relative)")
    return hosts


# ───────────────────────── Shield v3: giải mã playlist ─────────────────────────
# Reverse-engineered từ avs-loader.min.js (webcrack): _0x27da8e/_0xc8ecf2
# (transform), _0x54ee15 (sessionKey từ JWT jti), url-cipher (HMAC + AES-CTR).

_M32 = 0xFFFFFFFF


def _fnv1a(s):
    """FNV-1a 32-bit của chuỗi (seed cho PRNG transform)."""
    h = 2166136261
    for ch in s:
        h = (h ^ (ord(ch) & 255)) & _M32
        h = (h * 16777619) & _M32
    return h


def _shield_rng(seed):
    """xorshift32 (13,17,5) seed bằng FNV-1a — PRNG của _0x27da8e."""
    state = _fnv1a(seed) or 1

    def rng():
        nonlocal state
        state = (state ^ ((state << 13) & _M32)) & _M32
        state = (state ^ (state >> 17)) & _M32
        state = (state ^ ((state << 5) & _M32)) & _M32
        return state

    return rng


def _shield_transform(data, perm_key, perm_salt):
    """_0x27da8e: Fisher-Yates (rng) + XOR mỗi 4 byte lấy 4 byte của rng.

    avs-loader áp cho plaintext AES-GCM của playlist (dùng cả 2 chiều —
    server bọc lại phía client giải). out[perm[i]] = src[i] ^ rng_byte(i).
    """
    n = len(data)
    out = bytearray(n)
    if n == 0:
        return bytes(out)
    rng = _shield_rng(f"{perm_key}|{perm_salt}")
    p = list(range(n))
    for j in range(n - 1, 0, -1):
        k = rng() % (j + 1)
        p[j], p[k] = p[k], p[j]
    r = 0
    for i in range(n):
        if (i & 3) == 0:  # !(3 & i) — precedence: & yếu hơn ==
            r = rng()
        out[p[i]] = data[i] ^ ((r >> (8 * (i & 3))) & 255)
    return bytes(out)


def _session_key_from_token(token):
    """sessionKey url-cipher = jti của JWT, lấy ký tự index lẻ (jti[1::2])."""
    payload = token.split(".")[1]
    payload += "=" * (-len(payload) % 4)
    jti = json.loads(base64.urlsafe_b64decode(payload))["jti"]
    return jti[1::2]


def _url_cipher_decrypt(e_b64, session_key, file_id, idx):
    """Giải e-param của URL /hls/<file_id>.ts -> URL lh3.googleusercontent.

    key = HMAC-SHA256(ascii(sessionKey), "url-cipher|<file_id>"); AES-CTR
    counter = 16-byte BE của idx (param i), length 64 như WebCrypto.
    """
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    key = hmac.new(session_key.encode(), f"url-cipher|{file_id}".encode(),
                   hashlib.sha256).digest()
    ct = base64.urlsafe_b64decode(e_b64 + "=" * (-len(e_b64) % 4))
    dec = Cipher(algorithms.AES(key), modes.CTR(idx.to_bytes(16, "big"))).decryptor()
    return (dec.update(ct) + dec.finalize()).decode("utf-8", "replace")


# Inject TRƯỚC khi trang player load (add_script_to_evaluate_on_new_document):
# - trap _avsMarkKey (avs-loader gán hàm thật vào setter, payload gọi qua getter)
#   -> bắt permKey/permSalt của transform;
# - bọc crypto.subtle.decrypt (chạy TRƯỚC avs-loader nên avs-loader bọc tiếp
#   lên trên) -> bắt plaintext AES-GCM của playlist (TRƯỚC transform).
SHIELD_HOOK = r"""(function(){
  if (window.__avsHook) return; window.__avsHook = 1;
  window.__caps = [];
  var realMarkKey = null;
  function markWrapper(key, meta) {
    try { window.__caps.push({t: 'markKey',
        permKey: meta && meta.permKey, permSalt: meta && meta.permSalt}); } catch (e) {}
    try { return realMarkKey && realMarkKey(key, meta); } catch (e) {}
  }
  Object.defineProperty(window, '_avsMarkKey', {
    configurable: true,
    get: function () { return markWrapper; },
    set: function (fn) { realMarkKey = fn; }
  });
  if (window.crypto && crypto.subtle) {
    var od = crypto.subtle.decrypt.bind(crypto.subtle);
    crypto.subtle.decrypt = function (alg, key, data) {
      var name = alg && alg.name;
      var p = od(alg, key, data);
      p.then(function (out) {
        try {
          if (name === 'AES-GCM' && out) {
            var u8 = new Uint8Array(out);
            if (u8.length > 10000) {
              var s = '';
              for (var i = 0; i < u8.length; i++) s += String.fromCharCode(u8[i]);
              for (var j = 0; j < s.length; j += 100000)
                window.__caps.push({t: 'gcmOut', i: j, src: s.slice(j, j + 100000)});
            }
          }
        } catch (e) {}
        return out;
      }, function () {});
      return p;
    };
  }
})()"""


async def wait_shield_caps(tab, timeout=30):
    """Bật play (mute) cho player tải manifest, poll caps tới khi có đủ
    markKey (permKey/permSalt) + gcmOut (plaintext GCM playlist)."""
    await ev(tab, """(function(){
        try { jwplayer().play(true); } catch (e) {}
        var v = document.querySelector('video');
        if (v) { v.muted = true; v.play(); }
        return 1;
    })()""")
    for i in range(timeout):
        caps = await ev(tab, "window.__caps || []") or []
        has_mark = any(c.get("t") == "markKey" and c.get("permKey") for c in caps)
        has_gcm = any(c.get("t") == "gcmOut" for c in caps)
        if has_mark and has_gcm:
            return caps
        if i % 5 == 0:
            print(f"    ...chờ shield caps t+{i}s ({len(caps)})", flush=True)
        await tab.sleep(1)
    return None


_SEG_URL_RE = re.compile(r"https://\S+/hls/([0-9a-f]{24})\.ts\?e=([^&\s]+)&i=(\d+)")


def build_shield_m3u8(caps):
    """Caps (markKey + gcmOut) -> text m3u8 với URL segment lh3 (CORS mở).

    Chain: gcmOut (plaintext AES-GCM, trước transform) -> _shield_transform
    (permKey|permSalt) -> m3u8 /hls/<24hex>.ts?e=...&i=...&token=<JWT> ->
    sessionKey từ JWT jti -> giải từng e (AES-CTR) -> URL lh3.
    """
    mark = next((c for c in caps if c.get("t") == "markKey"), None)
    gcm = "".join(c["src"] for c in caps if c.get("t") == "gcmOut")
    if not mark or not mark.get("permKey") or not mark.get("permSalt") or not gcm:
        raise RuntimeError("caps thiếu markKey/gcmOut")

    text = _shield_transform(gcm.encode("latin-1"),
                             mark["permKey"], mark["permSalt"]).decode("utf-8", "replace")

    # sessionKey từ token của URL segment đầu tiên
    m0 = _SEG_URL_RE.search(text)
    if not m0:
        raise RuntimeError("m3u8 giải mã không có URL /hls/ (Shield đổi?)")
    token = re.search(r"[?&]token=([^\s&]+)", text[m0.start():]).group(1)
    session_key = _session_key_from_token(token)

    out_lines, durs = [], []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("#EXTINF:"):
            out_lines.append(s)
            try:
                durs.append(float(s.split(":", 1)[1].split(",")[0]))
            except ValueError:
                pass
        elif s.startswith("#"):
            out_lines.append(s)  # ENDLIST / DISCONTINUITY... giữ nguyên
        else:
            m = _SEG_URL_RE.search(s)
            if not m:
                raise RuntimeError(f"segment lạ: {s[:80]}")
            url = _url_cipher_decrypt(m.group(2), session_key, m.group(1), int(m.group(3)))
            if not url.startswith("http"):
                raise RuntimeError(f"giải e thất bại (i={m.group(3)}): {url[:60]}")
            out_lines.append(url)

    if not durs:
        raise RuntimeError("m3u8 giải mã không có EXTINF")
    header = ["#EXTM3U", "#EXT-X-VERSION:3",
              f"#EXT-X-TARGETDURATION:{max(1, math.ceil(max(durs)))}"]
    return "\n".join(header + out_lines) + "\n"


# ───────────────────────────────── probe ─────────────────────────────────────
async def probe(anime_id):
    row = read_sheet_row(anime_id)
    print("SHEET:", row and row.get("name"), "|", row and row.get("url"), flush=True)
    if not row:
        return
    base = "/".join(row["url"].split("/")[:3]) + "/"

    browser = await start_browser(DEBUG_PORT)
    try:
        tab = await crawl_tab(browser, DEBUG_PORT)
        await tab.get(row["url"])
        if not await wait_cf(tab):
            print("=> KHÔNG qua được CF trang xem", flush=True)
            return
        await ensure_episode_list(tab, anime_id)
        eps = await list_episodes(tab)
        print("eps:", len(eps), flush=True)
        if not eps:
            print("=> không liệt kê được tập", flush=True)
            return
        eps.sort(key=ep_sort_key, reverse=True)
        ep = eps[0]
        print("tập:", ep["ep"], flush=True)

        ep_url = ep.get("href")
        print("ep_url:", (ep_url or "")[:100], flush=True)
        if not ep_url:
            print("=> không có href trang tập", flush=True)
            return
        await tab.get(ep_url)
        if not await wait_cf(tab):
            print("=> KHÔNG qua được CF trang tập", flush=True)
            return
        tab_play = await open_player_frame(tab)
        if tab_play is None:
            print("=> KHÔNG thấy iframe player googleapiscdn", flush=True)
            return
        if not await wait_cf(tab_play) or not await wait_jwplayer(tab_play):
            print("=> KHÔNG qua được CF/jwplayer trang player", flush=True)
            return
        m3u8_url = await get_m3u8_url(tab_play)
        print("m3u8_url:", (m3u8_url or "")[:90], "...", flush=True)
        if not m3u8_url:
            print("=> KHÔNG lấy được m3u8 từ jwplayer.", flush=True)
            return

        raw = await fetch_text(tab_play, m3u8_url)
        print("\n--- RAW m3u8 (first 1000) ---", flush=True)
        print((raw or "")[:1000], flush=True)
        print("RAW segment hosts:", _seg_hosts(raw),
              "| master:", "#EXT-X-STREAM-INF" in (raw or ""), flush=True)
        warn = _shield_warn(raw or "")
        if warn:
            print("[!]", warn, flush=True)

        # Shield v3: để player tự giải mã, bắt caps rồi giải nốt bằng Python
        final = None
        caps = await wait_shield_caps(tab_play)
        if caps:
            try:
                final = build_shield_m3u8(caps)
                print("[SHIELD v3] giải mã OK:", flush=True)
            except Exception as e:
                print(f"[!] giải mã Shield thất bại ({e}) — fallback cũ", flush=True)
        else:
            print("[!] không bắt được caps Shield — fallback cũ", flush=True)
        if final is None:
            final = await build_m3u8(tab_play, m3u8_url)

        nseg = sum(1 for l in final.splitlines()
                   if l.strip() and not l.startswith("#"))
        print("\n--- FINAL m3u8 (first 800) ---", flush=True)
        print(final[:800], flush=True)
        print(f"\nFINAL: {nseg} segment | hosts: {_seg_hosts(final)}", flush=True)
        probs = _manifest_problems(final)
        print("MANIFEST:", ("OK" if not probs else "KHÔNG DÙNG ĐƯỢC — " + "; ".join(probs)),
              flush=True)
        print("DONE", flush=True)
    finally:
        stop_browser(browser, DEBUG_PORT)


# ───────────────────────────────── crawl ─────────────────────────────────────
def _manifest_problems(text):
    """Lỗi khiến manifest không phát được ở frontend (artplayer).

    Segment phải là URL tuyệt đối đã resolve (lh3.googleusercontent...). Nếu
    còn trỏ về host player hoặc /chunks/ thì manifest là bản Shield CHƯA giải —
    ghi vào Firebase chỉ tạo tập không phát được, nên coi như miss."""
    bad, n = [], 0
    for line in (text or "").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        n += 1
        if not s.startswith("http"):
            bad.append(f"segment không phải URL tuyệt đối ({s[:50]})")
            continue
        host = s.split("/")[2] if "//" in s else ""
        if "googleapiscdn" in host or "/chunks/" in s:
            bad.append(f"segment chưa resolve về lh3 ({host})")
    if not n:
        bad.append("manifest không có segment nào")
    return bad[:3]


RECORDER_JS = r"""(function(){
  if (window.__segRec) return 'already';
  window.__segRec = {urls: [], on: true};
  var rec = window.__segRec;
  function push(u){
    try {
      if (!rec.on) return;
      u = String(u);
      if (u.indexOf('lh3.googleusercontent') < 0) return;
      if (rec.urls.indexOf(u) < 0) rec.urls.push(u);
    } catch (e) {}
  }
  var oo = XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open = function(m, u){
    try { this.__avsU = String(u); } catch (e) {}
    return oo.apply(this, arguments);
  };
  var os = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.send = function(){
    try { if (this.__avsU) push(this.__avsU); } catch (e) {}
    return os.apply(this, arguments);
  };
  var of = window.fetch;
  window.fetch = function(a, b){
    try { push((typeof a === 'string') ? a : (a && a.url)); } catch (e) {}
    return of.apply(this, arguments);
  };
  return 'ok';
})()"""


def _frag_starts(text):
    """Thời điểm bắt đầu từng fragment theo #EXTINF của manifest."""
    starts, t = [], 0.0
    for line in (text or "").splitlines():
        s = line.strip()
        if not s.startswith("#EXTINF:"):
            continue
        try:
            d = float(s.split(":", 1)[1].split(",")[0])
        except ValueError:
            d = 0.0
        starts.append(t)
        t += d
    return starts


async def capture_segment_urls(tab, manifest_text, max_sec=600):
    """Lấy URL segment cuối (lh3) bằng cách để CHÍNH PLAYER tải từng fragment.

    Từ ~2026-12 manifest trả về chỉ có URL /chunks/...&_t=<token>; loader của
    site (avs-loader, AvsPlaylistLoader/AvsEncryptedLoader) tự đổi từng segment
    sang lh3.googleusercontent rồi mới request — fetch thẳng URL /chunks/ trả
    403 'Missing segment token', nên không tự resolve được nữa. Cách bền nhất:
    gắn recorder vào XHR/fetch của trang player rồi seek lần lượt qua từng
    fragment (theo #EXTINF); hls.js request fragment ở đúng vị trí seek, recorder
    ghi lại URL theo thứ tự. Trả list URL — bên gọi so số lượng với số segment.
    """
    starts = _frag_starts(manifest_text)
    if not starts:
        return []
    await ev(tab, RECORDER_JS)
    urls = await ev(tab, """(async function(){
        var starts = %s;
        var rec = window.__segRec;
        var v = document.querySelector('video');
        if (!v) return rec ? rec.urls : [];
        try { jwplayer().play(true); } catch (e) {}
        v.muted = true;
        var sleep = function(ms){ return new Promise(function(r){ setTimeout(r, ms); }); };
        for (var i = 0; i < starts.length; i++) {
            var before = rec.urls.length;
            try { v.currentTime = starts[i] + 0.2; } catch (e) {}
            var waited = 0;
            while (rec.urls.length === before && waited < 1500) {
                await sleep(100);
                waited += 100;
            }
            if (i %% 25 === 0) {
                console.log('seg ' + i + '/' + starts.length + ' -> ' + rec.urls.length);
            }
        }
        return rec.urls;
    })()""" % json.dumps(starts), await_promise=True) or []
    print(f"    ...player tải {len(urls)}/{len(starts)} segment", flush=True)
    return urls


def check_payload(url, timeout=20):
    """Segment sau khi tải có thật sự phát được không.

    Từ ~2026-12 site mã hoá luôn PAYLOAD của từng segment (khoá suy ra trong
    player qua _avsDeriveSegKey/_avsDeriveSegIv). Tải URL lh3 về chỉ được byte
    ngẫu nhiên, không phải TS/NAL — manifest khi đó vẫn "sạch" (toàn URL lh3)
    nhưng artplayer không phát được, nên phải kiểm tra byte đầu trước khi ghi.
    lh3.googleusercontent.com tải trực tiếp được từ ngoài (CORS mở), 128 byte
    đầu là PNG prefix nên bỏ qua."""
    import requests

    try:
        r = requests.get(url, headers={"Range": "bytes=128-1087"}, timeout=timeout)
        if r.status_code not in (200, 206):
            return {"ok": False, "why": f"HTTP {r.status_code}"}
        b = r.content
        if not b:
            return {"ok": False, "why": "segment rỗng"}
        ts = sum(1 for i in range(0, max(0, len(b) - 188), 188) if b[i] == 0x47)
        nal_type = (b[0] >> 1) & 0x3F
        nal = nal_type in (32, 33, 34, 19, 20, 1, 5, 6)
        if ts > 2 or nal:
            return {"ok": True, "ts": ts, "nal": nal}
        return {"ok": False, "why": "payload không phải TS/NAL (segment bị mã hoá?)",
                "head": list(b[:8])}
    except Exception as e:
        return {"ok": False, "why": f"tải lỗi: {e.__class__.__name__}"}


def rebuild_manifest(text, urls):
    """Ghép manifest gốc với URL segment lấy từ player: giữ #EXTINF, thay
    từng dòng segment theo đúng thứ tự."""
    out, i = [], 0
    for line in (text or "").splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("#"):
            out.append(s)
            continue
        if i >= len(urls):
            raise RuntimeError("thiếu URL segment từ player (%d/%d)" % (i, len(urls)))
        out.append(urls[i])
        i += 1
    if i != len(urls):
        raise RuntimeError("thừa URL segment từ player (%d/%d)" % (i, len(urls)))
    return "\n".join(out) + "\n"


FILE_RECORDER_JS = r"""(function(){
  if (window.__avsFile) return 'already';
  window.__avsFile = {seq: 0, groups: {}, last: Date.now(), result: null};
  var proto = window.SourceBuffer && window.SourceBuffer.prototype;
  if (!proto || !proto.appendBuffer) return 'no SourceBuffer';
  var orig = proto.appendBuffer;
  proto.appendBuffer = function(buf){
    try {
      if (!this.__capId) this.__capId = 'sb' + (++window.__avsFile.seq);
      var g = window.__avsFile.groups[this.__capId]
           || (window.__avsFile.groups[this.__capId] = []);
      g.push(new Blob([buf]));
      window.__avsFile.last = Date.now();
    } catch (e) {}
    return orig.apply(this, arguments);
  };
  return 'ok';
})()"""


FILE_STATE_JS = """(function(){
  var st = window.__avsFile, v = document.querySelector('video');
  if (!st) return {err: 'no recorder'};
  var bytes = 0, parts = 0;
  Object.keys(st.groups).forEach(function(k){
    st.groups[k].forEach(function(b){ bytes += b.size; parts++; });
  });
  return {cur: v ? v.currentTime : 0, dur: v ? (v.duration || 0) : 0,
          bytes: bytes, parts: parts, groups: Object.keys(st.groups).length};
})()"""


FILE_BUILD_JS = r"""(async function(){
  var st = window.__avsFile;
  var name = %s;
  var bestKey = null, bestBytes = 0;
  Object.keys(st.groups).forEach(function(k){
    var b = st.groups[k].reduce(function(a,x){ return a + x.size; }, 0);
    if (b > bestBytes) { bestBytes = b; bestKey = k; }
  });
  if (!bestKey) return {err: 'không có fragment nào'};
  var g = st.groups[bestKey];
  async function isFtyp(b){ var h = new Uint8Array(await b.slice(0, 8).arrayBuffer());
    return h[4] === 0x66 && h[5] === 0x74 && h[6] === 0x79 && h[7] === 0x70; }
  var init = null, media = [];
  for (var i = 0; i < g.length; i++) {
    if (await isFtyp(g[i])) { if (!init) init = g[i]; continue; }
    media.push(g[i]);
  }
  var list = init ? [init].concat(media) : media;
  var blob = new Blob(list, {type: 'video/mp4'});
  var url = URL.createObjectURL(blob);
  var nv = document.createElement('video');
  nv.muted = true; nv.src = url;
  await new Promise(function(r){ nv.onloadedmetadata = r; nv.onerror = r; setTimeout(r, 6000); });
  var meta = {duration: nv.duration, w: nv.videoWidth, h: nv.videoHeight,
              err: nv.error ? nv.error.code : null};
  if (!meta.w || !meta.h || !(meta.duration > 0) || meta.err)
    return {err: 'file dựng ra không phát được', meta: meta, bytes: bestBytes};
  var a = document.createElement('a');
  a.href = url; a.download = name; a.style.display = 'none';
  document.body.appendChild(a); a.click();
  return {ok: true, name: name, bytes: blob.size, meta: meta, parts: media.length,
          init: init ? init.size : 0};
})()"""


# ── --probe-keys: thử xem key từng segment có lấy và dùng lại được không ──────
# CHỈ chạy khi bật cờ. Không đụng crypto.subtle (site dò wrapper ở đó); chỉ bọc
# XMLHttpRequest giống RECORDER_JS để đọc body của /seg-key/.
PROBE_KEYS_JS = r"""(function(){
  if (window.__skProbe) return 'already';
  var P = {keys: [], segs: []};
  window.__skProbe = P;
  var oo = XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open = function(m, u){
    try { this.__skU = String(u); } catch (e) {}
    return oo.apply(this, arguments);
  };
  var os = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.send = function(){
    var self = this, u = self.__skU || '';
    try {
      if (u.indexOf('/seg-key/') >= 0) {
        self.addEventListener('loadend', function(){
          try {
            var b = self.response;
            var rec = {ok: self.status === 200};
            if (b && b.byteLength !== undefined) {
              rec.len = b.byteLength;
              rec.bytes = Array.prototype.slice.call(new Uint8Array(b));
            } else {
              rec.len = b ? String(b).length : -1;
            }
            P.keys.push(rec);
          } catch (e) { P.keys.push({err: String(e)}); }
        });
      } else if (u.indexOf('googleusercontent') >= 0) {
        self.addEventListener('loadend', function(){ P.segs.push(String(u)); });
      }
    } catch (e) {}
    return os.apply(this, arguments);
  };
  return 'ok';
})()"""

PROBE_READ_JS = r"""(function(){
  var P = window.__skProbe || {keys: [], segs: []};
  return {keys: P.keys, segs: P.segs};
})()"""

PROBE_FETCH_JS = r"""(async function(u){
  var r = await fetch(u);
  var b = new Uint8Array(await r.arrayBuffer());
  var n = Math.min(b.length, 65536), s = '';
  for (var i = 0; i < n; i++) s += String.fromCharCode(b[i]);
  return {status: r.status, len: b.length, head: btoa(s)};
})"""


async def _probe_keys_report(tab):
    """In báo cáo key + thử giải mã 1 segment. Không in token/JWT."""
    import base64
    import hashlib

    data = await ev(tab, PROBE_READ_JS) or {}
    keys = data.get("keys") or []
    segs = data.get("segs") or []
    print(f"\n[probe-keys] {len(segs)} segment, {len(keys)} request /seg-key/", flush=True)

    bodies, seen = [], {}
    for k in keys:
        b = k.get("bytes")
        if not b:
            print(f"  key #{len(bodies)}: không đọc được body ({k.get('err') or k.get('len')})",
                  flush=True)
            continue
        h = hashlib.sha256(bytes(b)).hexdigest()[:12]
        bodies.append(bytes(b))
        seen.setdefault(h, 0)
        seen[h] += 1
    print(f"  {len(bodies)} body đọc được, {len(seen)} body khác nhau "
          f"({'dùng lại' if len(seen) < len(bodies) else 'mỗi lần một key'})", flush=True)
    for h, n in seen.items():
        i = next(j for j, b in enumerate(bodies) if hashlib.sha256(b).hexdigest()[:12] == h)
        print(f"  key {h}: {len(bodies[i])} byte, {n} lần, 8 byte đầu "
              f"{bodies[i][:8].hex()}", flush=True)

    if not bodies or not segs:
        print("  [!] không đủ dữ liệu để thử giải mã", flush=True)
        return

    raw = await ev(tab, "(async function(u){ var r = await fetch(u); var b = new Uint8Array(await r.arrayBuffer()); var n = Math.min(b.length, 65536), s = ''; for (var i = 0; i < n; i++) s += String.fromCharCode(b[i]); return {status: r.status, len: b.length, head: btoa(s)}; })(%s)" % json.dumps(segs[0]), await_promise=True) or {}
    if not raw.get("head"):
        print(f"  [!] không tải được segment đầu ({raw.get('status')})", flush=True)
        return
    seg = base64.b64decode(raw["head"])
    print(f"  segment đầu: {raw.get('len')} byte, {len(seg)} byte đã lấy", flush=True)
    print(f"  segment 16 byte đầu (nguyên bản): {seg[:16].hex()}", flush=True)

    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    # Payload là ảnh PNG giả rồi mới tới dữ liệu; thử cả từ đầu và từ sau IEND.
    starts = [0]
    i = seg.find(b"IEND")
    if i >= 0:
        starts.append(i + 8)
    ok = False
    for kb in bodies[:1]:
        cands = []
        if len(kb) >= 17:
            cands.append(("16 byte sau flag", kb[1:17]))
        if len(kb) >= 16:
            cands.append(("16 byte đầu", kb[:16]))
        for name, key in cands:
            for off in starts:
                for ctr in (0, 1):
                    try:
                        dec = Cipher(algorithms.AES(key), modes.CTR(
                            ctr.to_bytes(16, "big"))).decryptor()
                        pt = dec.update(seg[off:off + 65536])
                    except Exception as e:
                        print(f"  [!] {name} offset {off}: {e}", flush=True)
                        continue
                    ts = len(pt) > 188 and pt[0] == 0x47 and pt[188] == 0x47
                    box = pt[:8].find(b"ftyp") >= 0 or pt[4:12].find(b"ftyp") >= 0
                    if ts or box:
                        ok = True
                        print(f"  [OK] key {name}, offset {off}, counter {ctr}: "
                              f"{'TS' if ts else 'fMP4'}, 16 byte đầu {pt[:16].hex()}",
                              flush=True)
    if not ok:
        print("  [MISS] không cách nào ra TS/fMP4 — key không dùng được trực tiếp "
              "với AES-CTR (có thể phải unmask bằng session material)", flush=True)


async def download_episode_file(tab, out_dir, name, timeout_min=25, speed=16,
                                probe_keys=False):
    """Tải 1 tập thành file mp4 bằng cách bắt dữ liệu ĐÃ GIẢI MÃ của player.

    Từ ~2026-12 payload segment bị mã hoá, link lh3 đứng một mình không phát
    được ở đâu ngoài player của site. Nhưng player giải mã rồi transmux sang
    fMP4 và đẩy vào SourceBuffer — bắt đúng chỗ đó là có dữ liệu sạch:
      - gắn recorder vào SourceBuffer.prototype.appendBuffer (Blob, Chrome giữ
        trên đĩa) — TUYỆT ĐỐI không đụng crypto.subtle: site dò wrapper ở đó và
        thay player bằng màn hình "Developer Tools đang mở".
      - cho video chạy nhanh (playbackRate) tới gần hết tập.
      - gom theo từng SourceBuffer (mỗi lần load nguồn tạo 1 cái; trộn init
        của cái này với fragment của cái kia là ra file không phát được), lấy
        init 'ftyp' + toàn bộ fragment của nhóm nhiều dữ liệu nhất.
      - kiểm tra file dựng ra có duration/kích thước thật rồi mới bấm download.
    Trả (path, info) hoặc raise nếu thiếu dữ liệu / player đứng."""
    import time as _time

    os.makedirs(out_dir, exist_ok=True)
    target = os.path.join(out_dir, name)
    if os.path.exists(target):
        os.remove(target)
    try:
        await tab.set_download_path(out_dir)
    except Exception as e:
        print(f"    ...set_download_path lỗi ({e.__class__.__name__})", flush=True)

    await ev(tab, FILE_RECORDER_JS)
    if probe_keys:
        await ev(tab, PROBE_KEYS_JS)
    await ev(tab, """(function(){
        try { jwplayer().play(true); } catch (e) {}
        var v = document.querySelector('video');
        if (v) { v.muted = true; v.playbackRate = %s; v.play(); }
        return 1;
    })()""" % speed)

    dur, last_cur, stall, t0 = 0.0, -1.0, 0, _time.time()
    while _time.time() - t0 < timeout_min * 60:
        await tab.sleep(5)
        st = await ev(tab, FILE_STATE_JS) or {}
        if st.get("err"):
            raise RuntimeError(st["err"])
        dur = st.get("dur") or dur
        cur = st.get("cur") or 0.0
        if cur > last_cur + 0.5:
            last_cur, stall = cur, 0
        else:
            stall += 5
        if dur and cur >= dur - 15:
            break
        if stall >= 60:
            raise RuntimeError(f"player đứng ở {cur:.0f}s/{dur:.0f}s")
    else:
        raise RuntimeError(f"quá thời gian ({timeout_min} phút) ở {last_cur:.0f}s/{dur:.0f}s")

    info = await ev(tab, FILE_BUILD_JS % json.dumps(name), await_promise=True) or {}
    if info.get("err"):
        raise RuntimeError(info["err"])
    # Chờ Chrome ghi ĐỦ đúng số byte của blob (info["bytes"]) rồi mới trả về:
    # file 400MB ghi xong rất lâu, đọc sớm là upload nhầm file cụt.
    want = int(info.get("bytes") or 0)
    if want <= 0:
        raise RuntimeError("blob rỗng, không có gì để lưu")
    deadline = _time.time() + 600
    got = 0
    while _time.time() < deadline:
        got = os.path.getsize(target) if os.path.exists(target) else 0
        if got == want:
            break
        await tab.sleep(1)
    else:
        raise RuntimeError(
            f"file tải về không đủ byte ({got}/{want}) — Chrome chưa ghi xong "
            f"hoặc download bị chặn")
    if probe_keys:
        await _probe_keys_report(tab)
    return target, info


async def crawl_hls(anime_id, num_eps=DEFAULT_NUM_EPS, attach=True):
    """Crawl m3u8 -> Firebase. Theo schema artplayer:
    animevietsub/{epId} = {title, m3u8}; anime/{anime_id}/{ep} = {id,title,file,type:hls}
    (merge từng field — giữ drive_id crawler Drive đã đẩy, tập có cả 2 nguồn).
    Bỏ qua tập đã có m3u8 (field 'file'); crawl tập mới nhất trước.

    attach=True (mặc định): nối browser ngoài qua DEBUG_PORT env nếu có.
    attach=False: LUÔN mở Chrome riêng — dùng khi chạy kèm crawl Drive attach
    browser ngoài (Sword/Electron chặn Target.createTarget nên nodriver
    không mở được tab mới khi attach)."""
    from fire import db, update_ep

    anime_id = str(anime_id)
    num_eps = int(num_eps) if num_eps else 0
    # attach=False phải truyền 0 (falsy), KHÔNG phải None — helper coi None
    # là "dùng DEBUG_PORT env" nên truyền None sẽ vẫn attach (Sword chặn
    # Target.createTarget -> ProtocolException "Not supported").
    debug_port = DEBUG_PORT if attach else 0

    row = read_sheet_row(anime_id)
    if not row or "animevietsub" not in (row.get("url") or ""):
        print("Không có URL animevietsub cho id", anime_id)
        return
    name = row.get("name")
    base = "/".join(row["url"].split("/")[:3]) + "/"

    existing = db.reference(f"anime/{anime_id}").get() or {}
    if isinstance(existing, list):
        existing = {i: v for i, v in enumerate(existing)}
    done = {str(k) for k, v in existing.items()
            if isinstance(v, dict) and v.get("file")}
    print(f"Anime {anime_id} | {name} | đã có file: {len(done)}", flush=True)

    browser = await start_browser(debug_port)
    try:
        tab = await crawl_tab(browser, debug_port)
        await tab.get(row["url"])
        if not await wait_cf(tab):
            raise RuntimeError("Không qua CF animevietsub")
        await ensure_episode_list(tab, anime_id)
        eps = await list_episodes(tab)
        eps.sort(key=ep_sort_key, reverse=True)
        if num_eps:
            eps = eps[:num_eps]
        # AVS_M3U8_ONLY_EXISTING=1: chỉ xét tập đã có node trong Firebase (vd
        # tập có drive_id) — bỏ qua tập AVS liệt kê mà Firebase chưa có
        # (One Piece AVS liệt kê 1100+ tập, Firebase chỉ giữ 125).
        if os.environ.get("AVS_M3U8_ONLY_EXISTING"):
            eps = [x for x in eps if str(fb_key(x["ep"])) in existing]
        todo = [x for x in eps if fb_key(x["ep"]) not in done]
        # AVS_M3U8_STRIDE="n:k": chia todo cho n tiến trình song song (kèm
        # AVS_M3U8_PROFILE khác nhau mỗi tiến trình) — tiến trình k crawl
        # tập vị trí i % n == k, không trùng nhau.
        stride = os.environ.get("AVS_M3U8_STRIDE")
        if stride:
            n, k = stride.split(":")
            todo = [x for i, x in enumerate(todo) if i % int(n) == int(k)]
        print(f"{len(eps)} tập xét | crawl {len(todo)} tập (mới nhất trước)\n", flush=True)

        tab_play = None
        ok = fail = 0
        for x in todo:
            ep = x["ep"]
            m3u8_text = None
            last_err = None
            for attempt in range(1, 4):
                try:
                    # Trang player không load top-level được -> mở trang TẬP của
                    # AVS rồi lấy iframe player nó tự nhúng (xem open_player_frame).
                    ep_url = x.get("href")
                    if not ep_url:
                        raise RuntimeError("thiếu href trang tập")
                    await tab.get(ep_url)
                    if not await wait_cf(tab):
                        raise RuntimeError("không qua CF trang tập")
                    tab_play = await open_player_frame(tab)
                    if tab_play is None:
                        raise RuntimeError("không thấy iframe player googleapiscdn")
                    if not await wait_cf(tab_play) or not await wait_jwplayer(tab_play):
                        raise RuntimeError("không qua CF/jwplayer trang player")
                    m3u8_url = await get_m3u8_url(tab_play)
                    if not m3u8_url:
                        raise RuntimeError("no m3u8 trong jwplayer playlist")
                    # Shield -> cần hook caps để giải. Nhận diện manifest còn mã
                    # hoá: raw có segment /chunks/...&_t= (mọi biến thể Shield);
                    # Shield mới 2026-12 KHÔNG có #EXT-X-KEY nên đừng chỉ check
                    # dòng đó (bỏ qua caps -> fallback capture thiếu segment).
                    m3u8_text = None
                    decoded = False
                    raw0 = await fetch_text(tab_play, m3u8_url)
                    caps = None
                    if isinstance(raw0, str) and (
                            "/chunks/" in raw0 or "_t=" in raw0
                            or "#EXT-X-KEY" in raw0):
                        caps = await wait_shield_caps(tab_play)
                    if caps:
                        try:
                            m3u8_text = build_shield_m3u8(caps)
                            decoded = True
                        except Exception as e:
                            print(f"  [!]    giải Shield thất bại ({e})", flush=True)
                    if m3u8_text is None:
                        m3u8_text = await build_m3u8(tab_play, m3u8_url)
                        # Manifest còn URL /chunks/ (Shield mới): nhờ chính
                        # player đổi sang lh3 rồi ghép lại.
                        if _manifest_problems(m3u8_text):
                            urls = await capture_segment_urls(tab_play, m3u8_text)
                            n_seg = len(_frag_starts(m3u8_text))
                            if len(urls) == n_seg:
                                rebuilt = rebuild_manifest(m3u8_text, urls)
                                first = next((l.strip() for l in rebuilt.splitlines()
                                              if l.strip() and not l.startswith("#")), None)
                                chk = check_payload(first) if first else {}
                                if chk.get("ok"):
                                    m3u8_text = rebuilt
                                else:
                                    print(f"  [!]    segment tải về không phát được "
                                          f"({chk.get('why')})", flush=True)
                                    m3u8_text = None
                            else:
                                print(f"  [!]    player chỉ tải {len(urls)}/{n_seg} "
                                      f"segment", flush=True)
                    if not decoded and _shield_warn(m3u8_text):
                        # caps rỗng -> avs-loader chưa chạy trên lần load này,
                        # manifest vẫn mã hoá là dữ liệu hỏng — load lại thử lại.
                        # CHỈ fallback (chưa qua caps) mới được warn: manifest ĐÃ
                        # giải vẫn giữ #EXT-X-KEY thật của content AES-128, warn
                        # chạm vào nó là false positive -> vứt kết quả OK (2026-11-08).
                        last_err = "manifest vẫn mã hoá Shield (caps rỗng)"
                        m3u8_text = None
                        continue
                    break
                except Exception as e:
                    last_err = str(e)
                    continue
            if m3u8_text is None:
                fail += 1
                print(f"  [MISS] tập {ep}: {last_err} (thử {attempt} lần)", flush=True)
                continue

            probs = _manifest_problems(m3u8_text)
            if probs:
                fail += 1
                print(f"  [MISS] tập {ep}: manifest không dùng được — "
                      + "; ".join(probs), flush=True)
                continue

            ep_id = x["id"]
            fire_path = f"animevietsub/{ep_id}"
            title = ep_title(name, ep)
            # Manifest seg-key (AES-128): key chỉ fetch được same-origin trong
            # trang player (googleapiscdn chặn CORS từ trang khác) — lấy ngay
            # lúc crawl rồi lưu base64 vào node; token trong URI chỉ sống ~2h.
            key_b64 = None
            km = _SEG_KEY_RE.search(m3u8_text)
            if km and tab_play is not None:
                key_b64 = await fetch_key_b64(tab_play, km.group(1))
            file_url = update_ep(title, m3u8_text, fire_path, key_b64=key_b64)

            key = fb_key(ep)
            # update trên node con (merge từng field) chứ KHÔNG update cha với
            # dict cả node — thế đó sẽ ghi đè xóa drive_id mà crawler Drive đã đẩy.
            db.reference(f"anime/{anime_id}/{key}").update({
                "id": ep, "title": title, "file": file_url, "type": "hls",
            })
            ok += 1
            nseg = sum(1 for l in m3u8_text.splitlines()
                       if l.strip() and not l.startswith("#"))
            print(f"  [OK]   tập {ep}: {nseg} segment -> {fire_path}"
                  + (" (+key)" if key_b64 else ""), flush=True)

        print(f"\nTổng: crawl {len(todo)} | OK {ok} | miss {fail}", flush=True)
    finally:
        stop_browser(browser, debug_port)


def _sa_access_token(keyfile="r3fire.json"):
    """Access token Google từ service account (JWT RS256 -> oauth2), không cần
    google-auth: chỉ cryptography + requests (đã có trong deps)."""
    import time as _t
    import requests
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    if not os.path.exists(keyfile):
        raise RuntimeError(
            f"thiếu {keyfile} trong {os.getcwd()} — cần service-account key của "
            f"Firebase để upload (tải từ Firebase console > Project settings > "
            f"Service accounts, lưu thành scripts/{keyfile})")
    sa = json.load(open(keyfile))
    now = int(_t.time())
    header = {"alg": "RS256", "typ": "JWT"}
    claims = {
        "iss": sa["client_email"],
        "scope": "https://www.googleapis.com/auth/devstorage.read_write",
        "aud": "https://oauth2.googleapis.com/token",
        "iat": now, "exp": now + 3600,
    }

    def _b64(d):
        raw = json.dumps(d, separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    signing_input = f"{_b64(header)}.{_b64(claims)}".encode()
    key = serialization.load_pem_private_key(sa["private_key"].encode(), password=None)
    sig = key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    jwt = signing_input.decode() + "." + base64.urlsafe_b64encode(sig).rstrip(b"=").decode()
    r = requests.post(
        "https://oauth2.googleapis.com/token",
        data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
              "assertion": jwt},
        timeout=30,
    )
    r.raise_for_status()
    return r.json()["access_token"]


def upload_to_storage(path, name, bucket="r3fire.appspot.com", keyfile="r3fire.json"):
    """Đẩy file mp4 lên Firebase Storage, trả URL phát được công khai.

    Firebase Storage mặc định không cho đọc ẩn danh; object đọc được công khai
    qua URL ?alt=media&token=<firebaseStorageDownloadTokens>. Token đó set bằng
    metadata sau khi upload (predefinedAcl publicRead hay bị uniform access chặn).
    """
    import urllib.parse
    import uuid
    import requests

    tok = _sa_access_token(keyfile)
    obj = name.lstrip("/")
    with open(path, "rb") as f:
        r = requests.post(
            f"https://storage.googleapis.com/upload/storage/v1/b/{bucket}/o",
            params={"uploadType": "media", "name": obj},
            headers={"Authorization": f"Bearer {tok}", "Content-Type": "video/mp4"},
            data=f, timeout=900,
        )
    r.raise_for_status()
    dl = str(uuid.uuid4())
    r = requests.patch(
        f"https://storage.googleapis.com/storage/v1/b/{bucket}/o/"
        + urllib.parse.quote(obj, safe=""),
        headers={"Authorization": f"Bearer {tok}"},
        json={"metadata": {"firebaseStorageDownloadTokens": dl}}, timeout=60,
    )
    r.raise_for_status()
    return (f"https://firebasestorage.googleapis.com/v0/b/{bucket}/o/"
            + urllib.parse.quote(obj, safe="") + f"?alt=media&token={dl}")


def _ep_already_in_firebase(anime_id, ep):
    """Tập này đã có node anime/<id>/<ep> trong Firebase chưa (node crawl_hls ghi).

    Dùng cho chạy hằng ngày: có rồi thì bỏ qua, khỏi tải lại cùng một tập."""
    from fire import db

    key = fb_key(ep)
    node = db.reference(f"anime/{anime_id}/{key}").get()
    return bool(node)


async def download_hls(anime_id, num_eps=DEFAULT_NUM_EPS, out_dir="downloads",
                       upload=False, force=False, probe_keys=False):
    """Tải các tập mới nhất thành file mp4 (dùng khi payload đã bị mã hoá).

    Tập đã có node trong Firebase thì bỏ qua (trừ khi force=True) — nhờ vậy
    chạy hằng ngày không tải lại tập cũ, và ngày không có gì mới thì im lặng."""
    anime_id = str(anime_id)
    row = read_sheet_row(anime_id)
    if not row or "animevietsub" not in (row.get("url") or ""):
        print("Không có URL animevietsub cho id", anime_id)
        return
    name = row.get("name") or anime_id
    browser = await start_browser(DEBUG_PORT)
    try:
        tab = await crawl_tab(browser, DEBUG_PORT)
        await tab.get(row["url"])
        if not await wait_cf(tab):
            raise RuntimeError("Không qua CF animevietsub")
        await ensure_episode_list(tab, anime_id)
        eps = await list_episodes(tab)
        eps.sort(key=ep_sort_key, reverse=True)
        if num_eps:
            eps = eps[:int(num_eps)]
        ok = fail = skipped = 0
        for x in eps:
            ep = x["ep"]
            if not force:
                try:
                    if _ep_already_in_firebase(anime_id, ep):
                        skipped += 1
                        continue
                except Exception as e:
                    print(f"  [!] không kiểm tra được Firebase ({e}) — cứ tải",
                          flush=True)
            fname = f"{anime_id}-{ep:02d}.mp4" if isinstance(ep, int) else f"{anime_id}-{ep}.mp4"
            try:
                await tab.get(x["href"])
                if not await wait_cf(tab):
                    raise RuntimeError("không qua CF trang tập")
                frame = await open_player_frame(tab)
                if frame is None:
                    raise RuntimeError("không thấy iframe player")
                if not await wait_cf(frame) or not await wait_jwplayer(frame):
                    raise RuntimeError("không qua CF/jwplayer trang player")
                path, info = await download_episode_file(
                    frame, out_dir, fname, probe_keys=probe_keys)
                ok += 1
                print(f"  [OK]   tập {ep}: {path} ({info['bytes']} byte, "
                      f"{info['meta']['duration']:.0f}s, "
                      f"{info['meta']['w']}x{info['meta']['h']})", flush=True)
                if upload:
                    try:
                        url = upload_to_storage(path, f"anime/{anime_id}/{fname}")
                        print(f"         -> {url}", flush=True)
                        # Trỏ node của tập vào file mp4 vừa đẩy: player của site
                        # thấy file chứa ".mp4" là phát thẳng bằng <video>, nên
                        # không cần sửa gì ở frontend.
                        try:
                            from fire import db

                            db.reference(f"anime/{anime_id}/{fb_key(ep)}").update({
                                "id": ep,
                                "title": ep_title(name, ep),
                                "file": url,
                                "type": "mp4",
                            })
                            print("         -> đã trỏ node Firebase vào mp4", flush=True)
                        except Exception as e:
                            print(f"  [!] đẩy file xong nhưng không ghi được node: {e}",
                                  flush=True)
                    except Exception as e:
                        fail += 1
                        print(f"  [UPLOAD LỖI] tập {ep}: {e}", flush=True)
            except Exception as e:
                fail += 1
                print(f"  [MISS] tập {ep}: {e}", flush=True)
        if ok or fail or not skipped:
            print(f"\nTổng: {len(eps)} tập | OK {ok} | miss {fail}"
                  + (f" | bỏ qua {skipped}" if skipped else ""), flush=True)
    finally:
        stop_browser(browser, DEBUG_PORT)


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "probe"
    if cmd == "probe":
        uc.loop().run_until_complete(probe(sys.argv[2]))
    elif cmd == "crawl":
        num = sys.argv[3] if len(sys.argv) > 3 else DEFAULT_NUM_EPS
        uc.loop().run_until_complete(crawl_hls(sys.argv[2], num))
    elif cmd == "file":
        rest = [a for a in sys.argv[3:] if not a.startswith("--")]
        num = rest[0] if rest else DEFAULT_NUM_EPS
        out = rest[1] if len(rest) > 1 else "downloads"
        up = "--upload" in sys.argv
        force = "--force" in sys.argv
        probe_keys_flag = "--probe-keys" in sys.argv
        uc.loop().run_until_complete(
            download_hls(sys.argv[2], num, out, upload=up, force=force,
                         probe_keys=probe_keys_flag))
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
