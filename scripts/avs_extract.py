import os
import re
import sys
import json
import time
import atexit
import signal
import subprocess

from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import TimeoutException, WebDriverException

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/149.0.0.0 Safari/537.36"
)

# Domain animevietsub xoay tên miền liên tục -> domain hiện hành được hỏi qua
# bit.ly/animevietsub.tv (chủ site cập nhật link này, 301 về domain mới nhất).
# norm_host() tự viết lại mọi url .pl/.lol/.work... về domain vừa resolve được.
BITLY_URL = "https://bit.ly/animevietsub.tv"
SITE_FALLBACK = "animevietsub.work"
_SITE_CACHE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".avs_site.json")
_SITE_TTL = 6 * 3600
_site_memo = {"site": None, "ts": 0.0}


def resolve_site(refresh=False):
    """Domain animevietsub hiện hành, hỏi qua BITLY_URL (redirect 301).

    Cache 6h (memo + file .avs_site.json) để không hỏi bit.ly mỗi lần. bit.ly
    hỏng/lỗi mạng thì dùng cache cũ, cùng chết thì fallback SITE_FALLBACK.
    """
    now = time.time()
    if not refresh and _site_memo["site"] and now - _site_memo["ts"] < _SITE_TTL:
        return _site_memo["site"]

    def _read_cache():
        try:
            with open(_SITE_CACHE) as f:
                return json.load(f).get("site")
        except Exception:
            return None

    def _write_cache(host):
        _site_memo["site"], _site_memo["ts"] = host, time.time()
        try:
            with open(_SITE_CACHE, "w") as f:
                json.dump({"site": host, "ts": time.time()}, f)
        except Exception:
            pass

    try:
        import urllib.parse

        import requests

        # Follow cả chuỗi redirect (bit.ly -> ... -> domain cuối), site có khi
        # redirect thêm vài tầng nữa nên đừng chỉ đọc Location của bit.ly.
        r = requests.head(
            BITLY_URL, allow_redirects=True, timeout=15, headers={"User-Agent": UA}
        )

        def _pick(u):
            host = urllib.parse.urlparse(u).netloc
            return host if re.fullmatch(r"animevietsub\.[a-z]+", host) else None

        # Ưu tiên host cuối; chuỗi giữa có host lạ thì thử ngược từ cuối lên.
        for u in [r.url] + [h.url for h in reversed(r.history)]:
            host = _pick(u)
            if host:
                _write_cache(host)
                return host
    except Exception:
        pass

    stale = _read_cache()
    if stale:
        _site_memo.update(site=stale, ts=now)
        return stale
    return SITE_FALLBACK


def base():
    """Base URL animevietsub hiện hành."""
    return f"https://{resolve_site()}"


def norm_host(url):
    """Viết lại host animevietsub.<tld> bất kỳ trong url về domain hiện hành."""
    if not url:
        return url
    return re.sub(r"animevietsub\.[a-z]+", resolve_site(), url)


# Profile riêng của crawler (KHÔNG phải Chrome cá nhân) -> dọn được thoải mái.
PROFILE_DIR = "/tmp/cf-chrome-profile"

_owned_drivers = []


def _profile_pids():
    """PID các tiến trình Chrome đang dùng profile crawler."""
    r = subprocess.run(
        ["pgrep", "-f", f"user-data-dir={PROFILE_DIR}"],
        capture_output=True,
        text=True,
    )
    return [int(x) for x in r.stdout.split() if x.strip().isdigit()]


def kill_orphan_chrome():
    """Dọn Chrome mồ côi còn giữ profile crawler; trả về số tiến trình đã dọn.

    Khi tiến trình crawl bị kill cứng (SIGKILL / timeout), chromedriver chết
    nhưng Chrome nó mở vẫn sống và giữ SingletonLock của profile, nên mọi lần
    chạy sau chết với 'SessionNotCreatedException: Chrome instance exited'.
    Profile này chỉ dùng cho crawler nên kill an toàn.
    (Lock trỏ tới PID đã chết thì Chrome tự xử lý được, không cần xoá tay.)
    """
    pids = _profile_pids()
    if not pids:
        return 0
    print(f"[CHROME] dọn {len(pids)} tiến trình Chrome mồ côi đang giữ {PROFILE_DIR}")
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for pid in _profile_pids():
            try:
                os.kill(pid, sig)
            except (ProcessLookupError, PermissionError):
                pass
        for _ in range(20):  # chờ tối đa ~5s cho chúng chết hẳn
            if not _profile_pids():
                return len(pids)
            time.sleep(0.25)
    return len(pids)


def _quit_owned():
    """Quit các driver do mình mở (không đụng Chrome attach qua AVS_DEBUG_PORT)."""
    while _owned_drivers:
        d = _owned_drivers.pop()
        try:
            d.quit()
        except Exception:
            pass


def _on_signal(signum, frame):
    _quit_owned()
    sys.exit(128 + signum)


def _register_cleanup(driver):
    """Đảm bảo Chrome được đóng khi script thoát hoặc bị SIGTERM.

    SIGINT đã chạy finally sẵn qua KeyboardInterrupt; SIGKILL thì không chặn
    được -> lần chạy sau dựa vào kill_orphan_chrome() để tự hồi phục.
    """
    _owned_drivers.append(driver)
    if len(_owned_drivers) == 1:
        atexit.register(_quit_owned)
        for sig in (signal.SIGTERM, signal.SIGHUP):
            try:
                signal.signal(sig, _on_signal)
            except (ValueError, OSError):  # không ở main thread
                pass


def _hide_webdriver(driver, owned):
    """Ẩn navigator.webdriver; lỗi thì đóng Chrome mình vừa mở để khỏi mồ côi."""
    try:
        driver.execute_cdp_cmd(
            "Page.addScriptToEvaluateOnNewDocument",
            {"source": "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"},
        )
    except Exception:
        if owned:
            try:
                driver.quit()
            except Exception:
                pass
        raise
    return driver


def _resolve_via_public_dns(host, timeout=5):
    """Phân giải HOST qua DNS công cộng (8.8.8.8), né resolver hệ thống -
    từng thấy resolver hệ thống trả NXDOMAIN cho animevietsub.<tld> dù domain
    vẫn sống (8.8.8.8 vẫn ra IP bình thường). Trả None nếu không có `dig`/lỗi
    mạng, lúc đó Chrome tự dùng resolver hệ thống như cũ."""
    try:
        r = subprocess.run(
            ["dig", "@8.8.8.8", "+short", "+time=3", host, "A"],
            capture_output=True, text=True, timeout=timeout,
        )
        for line in r.stdout.splitlines():
            line = line.strip()
            if re.fullmatch(r"\d+\.\d+\.\d+\.\d+", line):
                return line
    except Exception:
        pass
    return None


def make_driver():
    """Attach vào Chrome thật nếu có AVS_DEBUG_PORT, ngược lại mở Chrome mới."""
    opts = Options()
    port = os.environ.get("AVS_DEBUG_PORT")
    if port:
        opts.add_experimental_option("debuggerAddress", f"127.0.0.1:{port}")
        # Browser ngoài (Chrome debug, Sword) có thể lệch version Chrome cục
        # bộ -> Selenium Manager chọn nhầm chromedriver (vd Sword Electron 44
        # = Chromium 152 trong khi Chrome máy là 153). Ghi đè qua AVS_CHROMEDRIVER.
        svc = (
            Service(executable_path=os.environ["AVS_CHROMEDRIVER"])
            if os.environ.get("AVS_CHROMEDRIVER")
            else None
        )
        return _hide_webdriver(webdriver.Chrome(options=opts, service=svc), owned=False)

    for a in [
        "--disable-gpu",
        "--no-sandbox",
        "--window-size=1280,900",
        "--autoplay-policy=no-user-gesture-required",
        f"--user-data-dir={PROFILE_DIR}",
    ]:
        opts.add_argument(a)
    site = resolve_site()
    ip = _resolve_via_public_dns(site)
    if ip:
        opts.add_argument(f"--host-resolver-rules=MAP {site} {ip}")
    opts.add_experimental_option("excludeSwitches", ["enable-automation"])
    opts.add_argument(f"user-agent={UA}")

    kill_orphan_chrome()
    try:
        driver = webdriver.Chrome(options=opts)
    except WebDriverException:
        # Lần mở hỏng cũng có thể bỏ lại Chrome sống -> dọn rồi thử lại 1 lần.
        kill_orphan_chrome()
        driver = webdriver.Chrome(options=opts)
    _register_cleanup(driver)
    return _hide_webdriver(driver, owned=True)


def wait_cloudflare(driver, timeout=45):
    for _ in range(timeout):
        t = (driver.title or "").lower()
        if t and "moment" not in t and "attention" not in t and "verif" not in t:
            return True
        time.sleep(1)
    return False


def active_episode(driver):
    return driver.execute_script(
        "var el=document.querySelector('a.episode-link.active')"
        "||document.querySelector('a[data-hash]');"
        "return el?Object.assign({},el.dataset):null;"
    )


def ajax_player(driver, ep, play):
    """Gọi /ajax/player từ context trang (dùng cookie Cloudflare của trang)."""
    raw = driver.execute_async_script(
        r"""
        const ep=arguments[0], play=arguments[1], cb=arguments[arguments.length-1];
        fetch('/ajax/player?v=2019a',{method:'POST',
          headers:{'Content-Type':'application/x-www-form-urlencoded; charset=UTF-8','X-Requested-With':'XMLHttpRequest'},
          body:new URLSearchParams({link:ep.hash,id:ep.id,play:play,backuplinks:'1'}).toString(),
          credentials:'include'}).then(r=>r.text()).then(cb).catch(e=>cb('ERR:'+e));
        """,
        ep,
        play,
    )
    try:
        return json.loads(raw)
    except Exception:
        return {"_raw": raw}


def get_drive_link(driver, watch_url):
    """Trả về (drive_url, drive_id, title, ep, player_url)."""
    driver.get(norm_host(watch_url))
    if not wait_cloudflare(driver):
        raise RuntimeError("Không qua được Cloudflare của animevietsub (title=%r)" % driver.title)
    title = driver.title
    ep = active_episode(driver)
    if not ep:
        raise RuntimeError("Không tìm thấy episode (data-hash) trên trang")

    embed = ajax_player(driver, ep, "embed")
    api = ajax_player(driver, ep, "api")

    drive_url = embed.get("link", "") if isinstance(embed, dict) else ""
    m = re.search(r"/d/([A-Za-z0-9_-]+)", drive_url) or re.search(r"[?&]id=([A-Za-z0-9_-]+)", drive_url)
    drive_id = m.group(1) if m else None
    player_url = api.get("link", "") if isinstance(api, dict) else ""

    return {
        "title": title,
        "ep": ep,
        "drive_url": drive_url,
        "drive_id": drive_id,
        "player_url": player_url,
    }


# ───────────────────────── Batch: sheet → drive links → Firebase ──────────────
# Đọc 1 dòng Google Sheet theo id → URL series animevietsub → crawl link Drive
# của tất cả các tập → push lên Firebase /anime/{id}/{ep}/drive_id.
# Chỉ cần SITE (không đụng googleapiscdn) nên make_driver() mặc định
# là đủ, không cần attach Chrome thật.

SHEET_KEY = "12q04f4hwtVQjfVSUayDsgXLGGbqrl9urm8gp556nPQA"
WORKSHEET_ID = 1193967919


def read_sheet_row(sheet_id):
    """Tìm dòng có id (hoặc playlist) khớp sheet_id; trả {url, name} hoặc None."""
    import gspread
    from oauth2client.service_account import ServiceAccountCredentials

    scope = [
        "https://spreadsheets.google.com/feeds",
        "https://www.googleapis.com/auth/drive",
    ]
    # Dùng keys.json nếu có; nếu không, dùng chung service account r3fire.json
    # (sheet phải được share cho r3fire@appspot.gserviceaccount.com).
    keyfile = "keys.json" if os.path.exists("keys.json") else "r3fire.json"
    creds = ServiceAccountCredentials.from_json_keyfile_name(keyfile, scope)
    client = gspread.authorize(creds)
    sheet = client.open_by_key(SHEET_KEY).get_worksheet_by_id(WORKSHEET_ID)

    sheet_id = str(sheet_id)
    for row in sheet.get_all_records():
        if str(row.get("id")) == sheet_id or str(row.get("playlist")) == sheet_id:
            if not row.get("url"):
                return None
            return {"url": norm_host(row["url"]), "name": row.get("name")}
    return None


def read_all_sheet_rows():
    """Đọc toàn bộ dòng của worksheet (1 lần auth)."""
    import gspread

    scope = [
        "https://spreadsheets.google.com/feeds",
        "https://www.googleapis.com/auth/drive",
    ]
    keyfile = "keys.json" if os.path.exists("keys.json") else "r3fire.json"

    # Ưu tiên oauth2client (đúng pattern repo); nếu môi trường lỗi pyOpenSSL thì
    # fallback sang google-auth.
    try:
        from oauth2client.service_account import ServiceAccountCredentials

        creds = ServiceAccountCredentials.from_json_keyfile_name(keyfile, scope)
    except Exception:
        from google.oauth2.service_account import Credentials

        creds = Credentials.from_service_account_file(keyfile, scopes=scope)

    client = gspread.authorize(creds)
    return client.open_by_key(SHEET_KEY).get_worksheet_by_id(WORKSHEET_ID).get_all_records()


def update_sheet_url(sheet_id, url):
    """Ghi đè ô url của dòng có id (hoặc playlist) == sheet_id.

    Crawler dùng khi url Sheet cũ sai slug / đổi domain: sau khi vào được
    trang xem THẬT của bộ (tìm qua link tập trên trang) thì ghi lại url đó
    để những lần sau mở thẳng đúng trang."""
    import gspread
    from oauth2client.service_account import ServiceAccountCredentials

    scope = [
        "https://spreadsheets.google.com/feeds",
        "https://www.googleapis.com/auth/drive",
    ]
    keyfile = "keys.json" if os.path.exists("keys.json") else "r3fire.json"
    creds = ServiceAccountCredentials.from_json_keyfile_name(keyfile, scope)
    client = gspread.authorize(creds)
    sheet = client.open_by_key(SHEET_KEY).get_worksheet_by_id(WORKSHEET_ID)

    cols = list(sheet.row_values(1))
    col = cols.index("url") + 1
    sheet_id = str(sheet_id)
    for i, row in enumerate(sheet.get_all_records()):
        if str(row.get("id")) == sheet_id or str(row.get("playlist")) == sheet_id:
            sheet.update_cell(i + 2, col, str(url))
            return True
    return False


def norm_ep(text):
    """Số tập lấy từ TEXT của nút ep (đáng tin hơn href, vì href bị bóp số cho ep
    dạng '1150.5'). '001'->1 (int), '1150.5'->'1150.5', 'Special 6'->'Special 6'.
    Phim lẻ: nút 'Xem Full' = cả bộ phim -> tập 1 (key/id '1', title '<tên> - 1')."""
    t = (text or "").strip()
    if not t:
        return None
    if t.lower() in ("xem full", "full"):
        return 1
    return int(t) if t.isdigit() else t


def fb_key(ep):
    """Key hợp lệ cho Firebase Realtime DB (không cho . $ # [ ] /)."""
    k = str(ep)
    for c in ".$#[]/":
        k = k.replace(c, "_")
    return k


def ep_title(name, ep):
    """Tiêu đề tập '<tên bộ> - <số tập>'. AVS đánh dấu tập cuối dạng '<n>_END'
    (vd '12_END') — key/id Firebase vẫn giữ nguyên '<n>_END' để ?e= khớp tập;
    title chỉ hiển thị số ('<tên> - 12'), không kèm nhãn END."""
    label = str(ep).replace("_END", "")
    return f"{name} - {label}" if name else f"Tập {label}"


def ensure_episode_list(driver, timeout=8):
    """Đảm bảo trang hiện tại có danh sách tập (li.episode).

    URL trang GIỚI THIỆU (`/phim/<slug>-aXXXX/`) KHÔNG có li.episode — chỉ trang
    XEM (`.../tap-NN-<id>.html`) mới có. Nếu đang ở trang giới thiệu, tự điều hướng
    sang link /tap- mới nhất tìm được để lấy sidebar đủ tập.

    Chỉ nhận link /tap- NẰM TRONG đúng bộ đang mở (cùng host + cùng path series).
    Trang giới thiệu còn có sidebar "bình luận mới" trỏ sang phim khác — lấy bừa
    link /tap- đầu trang sẽ crawl nhầm cả bộ khác vào key Firebase của bộ này.
    """
    try:
        WebDriverWait(driver, timeout).until(
            EC.presence_of_element_located((By.CSS_SELECTOR, "li.episode"))
        )
        return  # đã có danh sách tập
    except Exception:
        pass
    link = driver.execute_script(
        r"""
        var p = location.pathname.replace(/\/+$/, '');
        var cut = p.indexOf('/tap-');
        var base = cut > -1 ? p.slice(0, cut) : p;   // /phim/<slug>-aXXXX
        var as = document.querySelectorAll('a[href*="/tap-"]');
        for (var i = 0; i < as.length; i++) {
            // Site hay nhảy domain giữa chừng (zip redirect sang li...) nên
            // hostname của link có thể khác hostname trang — guard đúng bộ là
            // pathname prefix, đừng so hostname.
            if (as[i].pathname.indexOf(base + '/tap-') === 0) return as[i].href;
        }
        return null;
        """
    )
    if link:
        print(f"  (trang giới thiệu -> chuyển sang trang xem: {link})")
        # Link tập trên trang có host khác host đang mở (site xoay domain
        # giữa chừng, 2026-11-29: trang .zone nhãn link sang www.animevietsub.bid
        # chưa sống DNS) -> rewrite về domain hiện hành trước khi điều hướng.
        driver.get(norm_host(link))
        wait_cloudflare(driver)
    else:
        print("  (không thấy link tập nào của bộ này trên trang giới thiệu)")


def list_episodes(driver):
    """Trên trang series: trả list {ep, hash, id} cho từng tập (ep lấy từ text nút)."""
    WebDriverWait(driver, 20).until(
        EC.presence_of_all_elements_located((By.CSS_SELECTOR, "li.episode"))
    )
    raw = driver.execute_script(
        r"""
        return [...document.querySelectorAll('li.episode a[data-hash]')].map(a => ({
            hash: a.dataset.hash,
            id: a.dataset.id,
            text: (a.textContent || '').trim()
        }));
        """
    )
    eps, seen = [], set()
    for x in raw:
        if not x.get("hash"):
            continue
        ep = norm_ep(x.get("text"))
        if ep is None or ep in seen:
            continue
        seen.add(ep)
        eps.append({"ep": ep, "hash": x["hash"], "id": x["id"]})
    return eps


def drive_id_from_link(link):
    if not link:
        return None
    m = re.search(r"/d/([A-Za-z0-9_-]+)", link) or re.search(r"[?&]id=([A-Za-z0-9_-]+)", link)
    return m.group(1) if m else None


def existing_drive_eps(db, anime_id):
    """Trả về set các ep (dạng str) đã có drive_id trên Firebase anime/{anime_id}."""
    data = db.reference(f"anime/{anime_id}").get() or {}
    if isinstance(data, list):
        data = {i: v for i, v in enumerate(data)}
    done = set()
    for k, v in (data.items() if isinstance(data, dict) else []):
        if isinstance(v, dict) and v.get("drive_id"):
            done.add(str(k))
    return done


def ep_sort_key(x):
    """Sort key cho 'tập mới nhất trước': số tập lớn nhất trước (gồm cả '1150.5'),
    special/không-phải-số để cuối."""
    try:
        return (1, float(x["ep"]))
    except (ValueError, TypeError):
        return (0, 0)


DEFAULT_NUM_EPS = 100  # số tập MỚI NHẤT crawl mặc định (0 = tất cả)


def crawl_drive(anime_id, num_eps=DEFAULT_NUM_EPS):
    """Crawl link Drive cho 1 anime -> Firebase anime/{anime_id}/{ep}/{drive_id,title}.

    anime_id : id Google Sheet (cũng là key Firebase).
    num_eps  : chỉ crawl num_eps tập MỚI NHẤT (mặc định 100). 0/None = tất cả.
    Tự đọc Firebase, bỏ qua tập đã có drive_id, crawl theo thứ tự TẬP MỚI NHẤT
    TRƯỚC, push ngay sau mỗi tập (an toàn nếu gián đoạn).

    Trả dict {crawled, ok, fail, existing, available} khi chạy xong (available =
    existing + ok = số tập đã có drive_id trên Firebase), hoặc None nếu không
    crawl được (thiếu url / url không phải animevietsub / không liệt kê được tập).
    """
    from fire import db

    anime_id = str(anime_id)
    num_eps = int(num_eps) if num_eps else 0

    row = read_sheet_row(anime_id)
    if not row:
        print(f"Không tìm thấy dòng có url cho id={anime_id} trong sheet.")
        return
    if "animevietsub" not in (row["url"] or ""):
        print(f"URL không phải animevietsub: {row['url']}")
        return

    name = row.get("name")
    done = existing_drive_eps(db, anime_id)
    print("Anime id   :", anime_id)
    print("Name       :", name)
    print("Đã có sẵn  :", len(done), "tập có drive_id")

    driver = make_driver()
    try:
        driver.get(row["url"])
        if not wait_cloudflare(driver):
            raise RuntimeError("Không qua được Cloudflare (title=%r)" % driver.title)
        # Domain cũ có khi chỉ redirect về domain mới (site xoay tên miền liên
        # tục) -> dùng URL thật sau redirect thay vì giả định url trong Sheet.
        live_url = driver.current_url
        if live_url.rstrip("/") != row["url"].rstrip("/"):
            print(f"  redirect: {row['url']} -> {live_url}")
            row["url"] = live_url
        ensure_episode_list(driver)  # trang giới thiệu -> trang xem nếu cần
        try:
            eps = list_episodes(driver)
        except TimeoutException:
            eps = []  # bộ chưa có tập nào trên site
        if not eps:
            print("Không liệt kê được tập trên trang.")
            return

        eps.sort(key=ep_sort_key, reverse=True)  # tập mới nhất trước
        if num_eps:
            eps = eps[:num_eps]  # chỉ xét num_eps tập mới nhất
        todo = [x for x in eps if fb_key(x["ep"]) not in done]
        print(f"\n{len(eps)} tập mới nhất xét | đã có {len(done)} | "
              f"crawl {len(todo)} tập (mới nhất trước)...\n")

        ok = fail = 0
        for x in todo:
            res = ajax_player(driver, {"hash": x["hash"], "id": x["id"]}, "embed")
            link = res.get("link", "") if isinstance(res, dict) else ""
            drive_id = drive_id_from_link(link)
            if drive_id:
                key = fb_key(x["ep"])
                update = {f"anime/{anime_id}/{key}/drive_id": drive_id}
                if name:
                    title = ep_title(name, x['ep'])
                    update[f"anime/{anime_id}/{key}/title"] = title
                db.reference().update(update)  # push ngay từng tập
                ok += 1
                print(f"  [OK]   tập {x['ep']}: {drive_id}" + (f"  | {title}" if name else ""))
            else:
                fail += 1
                tech = res.get("playTech") if isinstance(res, dict) else None
                print(f"  [MISS] tập {x['ep']}: không ra Drive (playTech={tech})")

        print(f"\nTổng kết: crawl {len(todo)} | OK {ok} | miss {fail} | đã có trước {len(done)}")
        return {"crawled": len(todo), "ok": ok, "fail": fail,
                "existing": len(done), "available": len(done) + ok}
    finally:
        if not os.environ.get("AVS_DEBUG_PORT"):
            driver.quit()


if __name__ == "__main__":
    # avs_extract.py <animeId> [numEps]   (numEps mặc định 100, 0 = tất cả)
    crawl_drive(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else DEFAULT_NUM_EPS)
